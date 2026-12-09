"""What the batch runner is willing to write into the results file.

A completed case is never re-run, so anything recorded there is permanent.
That makes the distinction between "the model could not repair this" and
"we never got an answer" the difference between a publishable results file
and a quietly wrong one.
"""

import json

import pytest

from update_workflow.benchmark import batch

COMMIT = "0" * 40

UPDATE = {
    "breakingCommit": COMMIT,
    "project": "demo",
    "breakingUpdateReproductionCommand": "docker run example/image:breaking",
    "preCommitReproductionCommand": "docker run example/image:pre",
    "updatedDependency": {
        "dependencyGroupID": "com.example",
        "dependencyArtifactID": "helper",
        "previousVersion": "1.0",
        "newVersion": "2.0",
    },
}


@pytest.fixture
def runner(tmp_path, monkeypatch):
    """_process_case with Docker and the case graph stubbed out."""
    monkeypatch.setattr(batch, "_delete_image", lambda image: None)
    monkeypatch.setattr(
        batch, "_case_request",
        lambda update, projects, output, attempts: ({}, tmp_path),
    )

    state = {
        "results": {}, "incomplete": {},
        "results_path": tmp_path / "results.json",
        "incomplete_path": tmp_path / "incomplete.json",
    }

    def run(attempts, category="COMPILATION_FAILURE"):
        monkeypatch.setattr(
            batch, "_run_graph",
            lambda *args, **kwargs: {
                "result": {"originalFailureCategory": category, "attempts": attempts}
            },
        )
        return batch._process_case(
            UPDATE,
            projects_path=tmp_path, output_path=tmp_path,
            results_path=state["results_path"],
            incomplete_path=state["incomplete_path"],
            max_attempts=3, graph_module="x", python_executable="python",
            results=state["results"], incomplete=state["incomplete"],
        )

    state["run"] = run
    return state


def _attempt(index, category, **extra):
    return {"index": index, "failureCategory": category, "outputFolder": "",
            "successful": category == "BUILD_SUCCESS", **extra}


def test_a_real_verdict_is_recorded(runner):
    assert runner["run"]([_attempt(1, "BUILD_SUCCESS")]) is True

    assert COMMIT in runner["results"]
    assert runner["incomplete"] == {}
    assert COMMIT in json.loads(runner["results_path"].read_text(encoding="utf-8"))


def test_an_honest_failure_is_also_a_verdict(runner):
    """NOT_REPAIRED means the model tried and failed. That is data."""
    assert runner["run"]([_attempt(1, "NOT_REPAIRED")]) is True

    assert COMMIT in runner["results"]
    assert runner["incomplete"] == {}


def test_an_infrastructure_failure_is_not_recorded_as_a_result(runner):
    """A rate limit must not become 'the model could not fix this'."""
    errored = _attempt(1, "REPAIR_ERROR", error="repair_compilation: RuntimeError: 429")

    assert runner["run"]([errored]) is False

    assert COMMIT not in runner["results"]
    assert not runner["results_path"].exists() or \
        COMMIT not in json.loads(runner["results_path"].read_text(encoding="utf-8"))
    # It is still visible to the operator, just not to case selection.
    assert COMMIT in runner["incomplete"]
    assert COMMIT in json.loads(runner["incomplete_path"].read_text(encoding="utf-8"))


def test_a_late_error_discards_the_whole_case(runner):
    """Attempt 2 dying on infrastructure makes attempt 1 inconclusive too.

    The attempt budget was never honestly spent, so the case has not been
    answered and must be retried rather than scored.
    """
    assert runner["run"]([
        _attempt(1, "COMPILATION_FAILURE"),
        _attempt(2, "REPAIR_ERROR", error="boom"),
    ]) is False

    assert COMMIT not in runner["results"]
    assert COMMIT in runner["incomplete"]


def test_a_retry_that_succeeds_clears_the_incomplete_entry(runner):
    runner["run"]([_attempt(1, "REPAIR_ERROR", error="boom")])
    assert COMMIT in runner["incomplete"]

    assert runner["run"]([_attempt(1, "BUILD_SUCCESS")]) is True

    assert COMMIT in runner["results"]
    assert COMMIT not in runner["incomplete"]
    assert json.loads(runner["incomplete_path"].read_text(encoding="utf-8")) == {}


def _records(*commits):
    return [{"breakingCommit": commit} for commit in commits]


def _select(commits, **overrides):
    options = {"completed": set(), "excluded": set(),
               "api_diff_commits": set(commits), "requested": set()}
    options.update(overrides)
    chosen = batch.select_cases(_records(*commits), **options)
    return [record["breakingCommit"] for record in chosen]


def test_incomplete_cases_are_offered_again(tmp_path):
    """The whole point of the split: only the results file blocks re-running.

    If an inconclusive case lived in the results file instead, no later run
    would ever revisit it.
    """
    assert _select(["aaa", "bbb"], completed={"aaa"}) == ["bbb"]


def test_selection_rules(tmp_path):
    assert _select(["aaa", "bbb"]) == ["aaa", "bbb"]
    assert _select(["aaa", "bbb"], excluded={"aaa"}) == ["bbb"]
    assert _select(["aaa", "bbb"], requested={"bbb"}) == ["bbb"]
    # SPECIFIC_FILE wins outright: the API-diff list is not consulted.
    assert _select(["aaa"], api_diff_commits=set(), requested={"aaa"}) == ["aaa"]


def test_two_empty_lists_select_nothing(tmp_path):
    """Leaving SPECIFIC_FILE and APIDIFF_FILE unset is a silent no-op."""
    assert _select(["aaa", "bbb"], api_diff_commits=set()) == []


def test_a_duplicated_commit_is_processed_once(tmp_path):
    chosen = batch.select_cases(
        _records("aaa", "aaa", "bbb"),
        completed=set(), excluded=set(),
        api_diff_commits={"aaa", "bbb"}, requested=set(),
    )
    assert [record["breakingCommit"] for record in chosen] == ["aaa", "bbb"]
