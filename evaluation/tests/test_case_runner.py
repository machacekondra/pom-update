"""Running one case as its own process: resume, and the result protocol."""

import json
import subprocess
import sys

from langgraph.checkpoint.sqlite import SqliteSaver
from update_workflow import graph as graph_module

from evaluation import case_runner


def _request(tmp_path, max_attempts=3):
    return {
        "pipeline": {
            "clientFolder": str(tmp_path / "project"),
            "outPutPatchFolder": str(tmp_path / "out"),
            "dockerImage": "example:image",
            "logFilePath": str(tmp_path / "maven.log"),
        },
        "breakingUpdate": {"breakingCommit": "abc123"},
        "maxAttempts": max_attempts,
    }


def _stub_scaffolding(monkeypatch, tmp_path, category="COMPILATION_FAILURE"):
    monkeypatch.setattr(graph_module, "classify_log", lambda _path: category)
    monkeypatch.setattr(
        graph_module, "initialize_patch_folder", lambda _state: str(tmp_path / "patch1")
    )


def test_completed_case_is_reused_from_its_checkpoint(monkeypatch, tmp_path):
    """An attempt costs an LLM call and a full Maven build; re-running a
    finished case should not repeat that work."""
    calls = {"count": 0}

    def repair(_state):
        calls["count"] += 1
        return {"failureCategory": "BUILD_SUCCESS"}

    _stub_scaffolding(monkeypatch, tmp_path)
    monkeypatch.setattr(graph_module, "repair_compilation", repair)

    request = _request(tmp_path)
    database = tmp_path / "checkpoint.sqlite"
    with SqliteSaver.from_conn_string(str(database)) as saver:
        first = case_runner.run(request, saver)
        second = case_runner.run(request, saver)

    assert calls["count"] == 1, "second run re-executed the repair"
    assert first["attempts"] == second["attempts"]
    assert database.exists()


def test_the_result_line_survives_noisy_logging(tmp_path):
    """The batch runner reads the last prefixed stdout line and nothing else.

    Anything the runner logs has to go to stderr, or it lands inside the JSON
    the parent is trying to parse.
    """
    request = tmp_path / "request.json"
    request.write_text(json.dumps({
        "pipeline": {
            "clientFolder": str(tmp_path), "outPutPatchFolder": str(tmp_path / "out"),
            "dockerImage": "x", "logFilePath": str(tmp_path / "maven.log"),
        },
        "breakingUpdate": {"breakingCommit": "abc123"},
        "maxAttempts": 0,
    }), encoding="utf-8")
    (tmp_path / "maven.log").write_text("[INFO] BUILD SUCCESS\n", encoding="utf-8")

    done = subprocess.run(
        [sys.executable, "-m", "evaluation.case_runner", str(request)],
        capture_output=True, text=True, env={**__import__("os").environ,
                                             "CHECKPOINT": "false", "LOG_LEVEL": "DEBUG"},
    )

    assert done.returncode == 0, done.stderr
    lines = [line for line in done.stdout.splitlines()
             if line.startswith(case_runner.GRAPH_RESULT_PREFIX)]
    assert len(lines) == 1, f"expected exactly one result line, got {done.stdout!r}"
    payload = json.loads(lines[0][len(case_runner.GRAPH_RESULT_PREFIX):])
    assert payload["result"]["originalFailureCategory"] == "BUILD_SUCCESS"
