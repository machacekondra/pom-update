"""Cost accounting: concurrency safety and price-table lookups."""

import fcntl
import json
import subprocess
import sys

from update_workflow.llm import client
from update_workflow.llm.client import COST_FIELDS, LLMResolver, update_costs
from update_workflow.llm.pricing import rates_for, usage_for
from update_workflow.llm.providers.openrouter import OpenRouterModels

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
    monkeypatch.delenv("PIPELINE", raising=False)
    assert LLMResolver().file_path == "costs_unknown-model_unknown-pipeline.json"


def test_known_model_counts_completion_cost_once():
    usage = OpenRouterModels.token_cost(
        {"usage": {"prompt_tokens": 0, "completion_tokens": 1_000_000}},
        "deepseek/deepseek-chat",
    )
    assert usage["completion_cost"] == 0.28


def test_unknown_model_reports_tokens_without_raising():
    """Tokens are always known; an unlisted price must not kill the case."""
    usage = OpenRouterModels.token_cost(
        {"usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        "vendor/not-in-the-table",
    )
    assert usage["total_tokens"] == 15
    assert usage["total_cost"] == 0.0


def test_a_dated_release_picks_up_its_family_rate():
    """Providers append dates and versions; the table lists families."""
    assert rates_for("gpt-4o-mini-2024-07-18") == rates_for("gpt-4o-mini")
    assert rates_for("claude-3-5-sonnet-20241022") == rates_for("claude-3-5-sonnet")


def test_the_longest_matching_prefix_wins():
    """`gpt-4o` is a prefix of `gpt-4o-mini`; the mini rate must not lose."""
    assert rates_for("gpt-4o-mini")["prompt"] < rates_for("gpt-4o")["prompt"]


def test_an_environment_override_beats_the_table(monkeypatch):
    """The escape hatch for a stale price or an unlisted model."""
    monkeypatch.setenv("LLM_PRICE_PROMPT", "1.0")
    monkeypatch.setenv("LLM_PRICE_COMPLETION", "2.0")

    usage = usage_for("vendor/not-in-the-table", 1_000_000, 1_000_000)

    assert usage["prompt_cost"] == 1.0
    assert usage["completion_cost"] == 2.0


def test_a_malformed_override_falls_back_rather_than_raising(monkeypatch):
    monkeypatch.setenv("LLM_PRICE_PROMPT", "free, obviously")

    usage = usage_for("gpt-4o-mini", 1_000_000, 0)

    assert usage["prompt_cost"] == 0.15
