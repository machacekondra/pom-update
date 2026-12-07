"""End-to-end runs of the compiled graph with the repair nodes stubbed.

The real nodes need Docker and an LLM; these replace them to exercise the
graph's own behaviour -- looping, error capture and checkpoint reuse.
"""

from langgraph.checkpoint.sqlite import SqliteSaver

from update_workflow import graph as graph_module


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


def test_crash_is_recorded_and_earlier_attempts_survive(monkeypatch, tmp_path):
    """A node that raises must not take the whole case down with it.

    Results are only written once the graph returns, so an unguarded
    exception discarded every attempt the case had already completed.
    """
    calls = {"count": 0}

    def flaky_repair(_state):
        calls["count"] += 1
        if calls["count"] == 1:
            return {"failureCategory": "COMPILATION_FAILURE"}
        raise RuntimeError("docker exploded")

    _stub_scaffolding(monkeypatch, tmp_path)
    monkeypatch.setattr(graph_module, "repair_compilation", flaky_repair)

    final = graph_module._run(_request(tmp_path), None)

    categories = [attempt["failureCategory"] for attempt in final["attempts"]]
    assert categories == ["COMPILATION_FAILURE", "REPAIR_ERROR"]
    assert "docker exploded" in final["attempts"][1]["error"]


def test_successful_repair_stops_immediately(monkeypatch, tmp_path):
    calls = {"count": 0}

    def repair(_state):
        calls["count"] += 1
        return {"failureCategory": "BUILD_SUCCESS"}

    _stub_scaffolding(monkeypatch, tmp_path)
    monkeypatch.setattr(graph_module, "repair_compilation", repair)

    final = graph_module._run(_request(tmp_path), None)

    assert calls["count"] == 1
    assert len(final["attempts"]) == 1
    assert final["attempts"][0]["successful"] is True


def test_unrepaired_case_stops_at_max_attempts(monkeypatch, tmp_path):
    calls = {"count": 0}

    def repair(_state):
        calls["count"] += 1
        return {"failureCategory": "COMPILATION_FAILURE"}

    _stub_scaffolding(monkeypatch, tmp_path)
    monkeypatch.setattr(graph_module, "repair_compilation", repair)

    final = graph_module._run(_request(tmp_path, max_attempts=3), None)

    assert calls["count"] == 3
    assert len(final["attempts"]) == 3


def test_unimplemented_category_records_one_attempt(monkeypatch, tmp_path):
    """Regression: TEST_FAILURE used to spin MAX_ATTEMPT times through a
    no-op node and log that many phantom failures."""
    _stub_scaffolding(monkeypatch, tmp_path, category="TEST_FAILURE")

    final = graph_module._run(_request(tmp_path, max_attempts=3), None)

    assert len(final["attempts"]) == 1
    assert final["attempts"][0]["failureCategory"] == "TEST_FAILURE"
    assert final["attempts"][0]["successful"] is False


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
        first = graph_module._run(request, saver)
        second = graph_module._run(request, saver)

    assert calls["count"] == 1, "second run re-executed the repair"
    assert first["attempts"] == second["attempts"]
    assert database.exists()
