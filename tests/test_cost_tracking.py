"""Cost accounting: concurrency safety and price-table lookups."""

import json
import subprocess
import sys

from update_workflow.llm.client import LLMResolver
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
