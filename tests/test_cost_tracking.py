"""Usage accounting: concurrency safety and LiteLLM-reported cost."""

import fcntl
import json
import subprocess
import sys

from update_workflow.llm import client
from update_workflow.llm.client import (
    COST_FIELDS,
    LLMResolver,
    update_costs,
    usage_from_litellm_response,
)

WRITER = """\
import sys
from update_workflow.llm.client import COST_FIELDS, LLMResolver, update_costs
update_costs(LLMResolver(file_path=sys.argv[1]), "m", {f: 1 for f in COST_FIELDS})
"""


def test_concurrent_writers_do_not_lose_updates(tmp_path):
    """A batch run starts BATCH_WORKERS copies of the client at once."""
    costs = tmp_path / "costs.json"
    writer = tmp_path / "writer.py"
    writer.write_text(WRITER, encoding="utf-8")

    workers = 24
    processes = [
        subprocess.Popen([sys.executable, str(writer), str(costs)],
                         cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for _ in range(workers)
    ]
    for process in processes:
        assert process.wait(timeout=120) == 0, process.stderr.read().decode()

    recorded = json.loads(costs.read_text(encoding="utf-8"))["m"]
    assert recorded["total_tokens"] == workers
    assert len(recorded["results"]) == workers


def test_the_write_lands_before_the_lock_is_released(tmp_path, monkeypatch):
    """Holding the lock is worthless if the write happens after you drop it.

    json.dump only fills Python's buffer. That buffer used to reach the disk
    when the `with` block closed the file, which is *after* the unlock -- so
    the next worker read a file this process had not written yet, rewrote it,
    and then this process's flush landed on top. The file is opened for
    append, so the late write went to the end and left two concatenated JSON
    objects behind, which the worker after that could not decode.

    The concurrency test above only catches this when the race happens to
    fire; it passed locally for a long time and failed on CI. This asserts
    the invariant directly.
    """
    costs = tmp_path / "costs.json"
    sizes = []
    real_flock = fcntl.flock

    def spy(descriptor, operation):
        if operation == fcntl.LOCK_UN:
            sizes.append(costs.stat().st_size)
        return real_flock(descriptor, operation)

    monkeypatch.setattr(client.fcntl, "flock", spy)
    update_costs(LLMResolver(file_path=str(costs)), "m", {f: 1 for f in COST_FIELDS})

    assert sizes, "the lock was never released"
    assert sizes[0] > 0, "nothing was on disk when the lock was released"
    assert sizes[0] == costs.stat().st_size, "bytes were written after the unlock"


def test_cost_file_name_survives_missing_env(monkeypatch):
    """Resolving this in the class body made importing the module crash."""
    monkeypatch.delenv("LLM", raising=False)
    assert LLMResolver().file_path == "costs_unknown-model.json"


def test_litellm_reported_cost_is_recorded():
    usage = usage_from_litellm_response(
        {"usage": {"prompt_tokens": 0, "completion_tokens": 1_000_000, "cost": 0.41}},
    )
    assert usage["total_cost"] == 0.41
    assert usage["cost_known"] is True


def test_missing_litellm_cost_keeps_token_counts_unpriced():
    """Tokens remain available when LiteLLM has no price for the model."""
    usage = usage_from_litellm_response(
        {
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "_hidden_params": {"response_cost": 0.0},
        },
    )
    assert usage["total_tokens"] == 15
    assert usage["total_cost"] == 0.0
    assert usage["cost_known"] is False
