"""Usage accounting: concurrency safety and LiteLLM-reported cost."""

import fcntl
import json
import subprocess
import sys
import types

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
    """Several runs sharing a working directory write the same cost file."""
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


def test_a_corrupt_cost_file_does_not_stop_the_run(tmp_path):
    """A half-written file from a killed worker must not fail the next call."""
    from update_workflow.llm.client import COST_FIELDS, LLMResolver, update_costs

    costs = tmp_path / "costs.json"
    costs.write_text('{"m": {"total_tok', encoding="utf-8")

    update_costs(LLMResolver(file_path=str(costs)), "m", {f: 1 for f in COST_FIELDS})

    assert json.loads(costs.read_text(encoding="utf-8"))["m"]["total_tokens"] == 1
    # The damaged text is parked, not thrown away.
    assert (tmp_path / "costs.json.corrupt").read_text(encoding="utf-8") == '{"m": {"total_tok'


def test_a_paid_reply_survives_an_unwritable_cost_file(tmp_path, monkeypatch):
    """_record runs after the provider has answered and billed."""
    from update_workflow.llm import client

    monkeypatch.setattr(client, "load_config", lambda *a, **k: None)
    monkeypatch.setenv("LLM", "openai/gpt-6-luna")

    def exploding_update(*_args, **_kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(client, "update_costs", exploding_update)

    fake = types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="the repair"))],
        usage={"prompt_tokens": 10, "completion_tokens": 2},
    )
    monkeypatch.setitem(sys.modules, "litellm", types.SimpleNamespace(
        completion=lambda **_kwargs: fake, suppress_debug_info=False))

    assert client.get_llm_response("prompt", "f.txt") == "the repair"
