"""The results summary."""

import json

from update_workflow.benchmark.report import discover, format_report, summarise


def _case(original, attempts):
    return {"originalFailureCategory": original, "attempts": attempts}


def _attempt(index, category, successful=False, **metrics):
    return {"index": index, "failureCategory": category,
            "successful": successful, **metrics}


def test_counts_repaired_and_unrepaired():
    results = {
        "a": _case("COMPILATION_FAILURE", [_attempt(1, "BUILD_SUCCESS", True)]),
        "b": _case("COMPILATION_FAILURE", [
            _attempt(1, "COMPILATION_FAILURE"),
            _attempt(2, "BUILD_SUCCESS", True),
        ]),
        "c": _case("COMPILATION_FAILURE", [_attempt(1, "NOT_REPAIRED")]),
    }

    report = summarise(results, {}, [])

    assert report["cases"] == 3
    assert report["repaired"] == 2
    assert report["unrepaired"] == 1
    assert report["attemptsToFix"] == {1: 1, 2: 1}
    assert report["finalCategory"]["BUILD_SUCCESS"] == 2


def test_error_metrics_are_summed_across_attempts():
    results = {
        "a": _case("COMPILATION_FAILURE", [
            _attempt(1, "COMPILATION_FAILURE", prefixErrors=4, fixedErrors=1, newErrors=2),
            _attempt(2, "BUILD_SUCCESS", True, prefixErrors=3, fixedErrors=3, newErrors=0),
        ]),
    }

    report = summarise(results, {}, [])

    assert report["errors"]["prefixErrors"] == 7
    assert report["errors"]["fixedErrors"] == 4
    assert report["errors"]["newErrors"] == 2


def test_incomplete_cases_are_reported_separately():
    """They are not failures; counting them as such is the bug being fixed."""
    report = summarise({"a": _case("X", [_attempt(1, "NOT_REPAIRED")])},
                       {"b": {}, "c": {}}, [])

    assert report["cases"] == 1
    assert report["unrepaired"] == 1
    assert report["incomplete"] == 2
    assert "incomplete" in format_report({"m": report})


def test_an_unpriced_run_is_not_reported_as_free(tmp_path):
    costs = tmp_path / "costs_m_BASELINE.json"
    costs.write_text(json.dumps({"m": {"total_tokens": 500, "total_cost": 0.0}}),
                     encoding="utf-8")

    report = summarise({}, {}, [costs])

    assert report["tokens"] == 500
    assert report["costKnown"] is False
    assert "unpriced" in format_report({"m": report | {"cases": 1, "repaired": 0}})


def test_discovers_every_model_in_the_output_tree(tmp_path):
    for model, repaired in (("gpt-4o-mini", True), ("claude-3-5-haiku", False)):
        folder = tmp_path / model
        folder.mkdir()
        (folder / f"result_repair_{model}.json").write_text(
            json.dumps({"a": _case("COMPILATION_FAILURE",
                                   [_attempt(1, "BUILD_SUCCESS", repaired)])}),
            encoding="utf-8",
        )

    reports = discover(tmp_path)

    assert set(reports) == {"gpt-4o-mini", "claude-3-5-haiku"}
    assert reports["gpt-4o-mini"]["repaired"] == 1
    assert reports["claude-3-5-haiku"]["repaired"] == 0
    # More than one model gets a side-by-side block.
    assert "comparison" in format_report(reports)


def test_an_empty_tree_says_so(tmp_path):
    assert "No results found" in format_report(discover(tmp_path))
