"""Cost accounting: concurrency safety and price-table lookups."""

import json
import subprocess
import sys
from pathlib import Path

from update_workflow.llm.client import COST_FIELDS, LLMResolver, update_costs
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
