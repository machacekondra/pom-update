"""End-to-end runs of the compiled graph with the repair nodes stubbed.

The real nodes need Docker and an LLM; these replace them to exercise the
graph's own behaviour -- looping, error capture and the attempt limit.

Resuming a case from a checkpoint belongs to the batch harness rather than
the package, so it is covered in evaluation/tests/test_case_runner.py.
"""

from update_workflow import graph as graph_module


def _state(tmp_path, max_attempts=3):
    return {
        "pipeline": {
            "clientFolder": str(tmp_path / "project"),
            "outPutPatchFolder": str(tmp_path / "out"),
            "dockerImage": "example:image",
            "logFilePath": str(tmp_path / "maven.log"),
        },
        "breakingUpdate": {"breakingCommit": "abc123"},
        "maxAttempts": max_attempts,
        "dockerImage": "example:image",
        "logFilePath": str(tmp_path / "maven.log"),
        "attemptNumber": 1,
        "attempts": [],
    }


def _invoke(tmp_path, max_attempts=3):
    return graph_module.build_graph().invoke(
        _state(tmp_path, max_attempts),
        config={"recursion_limit": max(25, 2 * max_attempts + 10)},
    )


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

    final = _invoke(tmp_path)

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

    final = _invoke(tmp_path)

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

    final = _invoke(tmp_path, max_attempts=3)

    assert calls["count"] == 3
    assert len(final["attempts"]) == 3


def test_unimplemented_category_records_one_attempt(monkeypatch, tmp_path):
    """Regression: unsupported failures used to spin MAX_ATTEMPT times through a
    no-op node and log that many phantom failures."""
    _stub_scaffolding(monkeypatch, tmp_path, category="ENFORCER_FAILURE")

    final = _invoke(tmp_path, max_attempts=3)

    assert len(final["attempts"]) == 1
    assert final["attempts"][0]["failureCategory"] == "ENFORCER_FAILURE"
    assert final["attempts"][0]["successful"] is False


def test_a_rejected_reply_is_retried_through_the_whole_graph(monkeypatch, tmp_path):
    """Routing is only half of it: the node has to see the real category again.

    A rejection used to end the case on the spot with the attempt budget
    still unspent.
    """
    seen: list[str] = []

    def picky_repair(state):
        seen.append(state["failureCategory"])
        if len(seen) < 3:
            return {"failureCategory": "ERROR_MODEL_RESPONSE",
                    "lastError": "Model reply rejected: no usable edits."}
        return {"failureCategory": "BUILD_SUCCESS"}

    _stub_scaffolding(monkeypatch, tmp_path)
    monkeypatch.setattr(graph_module, "repair_compilation", picky_repair)

    result = _invoke(tmp_path, max_attempts=3)

    # The repair is re-entered looking at the build failure, not the rejection.
    assert seen == ["COMPILATION_FAILURE"] * 3
    categories = [attempt["failureCategory"] for attempt in result["attempts"]]
    assert categories == ["ERROR_MODEL_RESPONSE", "ERROR_MODEL_RESPONSE", "BUILD_SUCCESS"]
    assert result["attempts"][0]["error"] == "Model reply rejected: no usable edits."


def test_rejections_cannot_outlive_the_attempt_budget(monkeypatch, tmp_path):
    def always_rejects(_state):
        return {"failureCategory": "ERROR_MODEL_RESPONSE", "lastError": "nope"}

    _stub_scaffolding(monkeypatch, tmp_path)
    monkeypatch.setattr(graph_module, "repair_compilation", always_rejects)

    result = _invoke(tmp_path, max_attempts=2)

    assert len(result["attempts"]) == 2
