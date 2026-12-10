"""Building a prompt from a context rather than from flags plus loose data.

`make_prompt` took an `api_diff` flag and an `api_result` that could be None
independently of it. The pair could disagree, and when it did the prompt told
the model "The new library version includes these changes:" and then stopped.
`PromptContext.api_changes` makes having the data and using it the same fact.
"""

from __future__ import annotations

from update_workflow.config import PipelineFlags
from update_workflow.prompts import (
    PromptContext, api_change_lines, build_prompt,
)

SOURCE = "public class Client { void run() { Helper.removedMethod(); } }"

ERRORS = [{
    "errorMessage": "[ERROR] Client.java:[1,40] cannot find symbol",
    "additionalInfo": "  symbol: method removedMethod()",
    "clientLinePosition": "1",
}]

API_HEADER = "The new library version includes these changes:"


def context(**overrides) -> PromptContext:
    base = {"source": SOURCE, "errors": ERRORS, "file_name": "Client.java",
            "library": "com.example", "base_version": "1.0", "new_version": "2.0"}
    return PromptContext(**(base | overrides))


def test_no_api_information_means_no_api_section():
    prompt = build_prompt(PipelineFlags.parse("BASELINE"), context())

    assert API_HEADER not in prompt


def test_an_empty_api_result_does_not_promise_a_list():
    """The bug: the header was emitted on the flag, the list on the data."""
    prompt = build_prompt(PipelineFlags.parse("BASELINE_API_DIFF"),
                          context(api_changes=()))

    assert API_HEADER not in prompt
    assert not prompt.rstrip().endswith(":")


def test_api_changes_are_listed_when_there_are_some():
    prompt = build_prompt(
        PipelineFlags.parse("BASELINE_API_DIFF"),
        context(api_changes=("Method removedMethod has been REMOVED in the new version of the dependency.",)),
    )

    assert API_HEADER in prompt
    assert "Method removedMethod has been REMOVED" in prompt


def test_chain_of_thought_asks_for_a_plan():
    prompt = build_prompt(PipelineFlags.parse("BASELINE_COT"), context())

    assert "<repair_strategy>" in prompt


def test_buggy_line_quotes_the_failing_line():
    prompt = build_prompt(PipelineFlags.parse("BASELINE_BUGGY"), context())

    assert "The error is triggered in these specific lines:" in prompt
    assert "Helper.removedMethod()" in prompt


def test_fix_you_uses_its_own_prompt_and_the_version_range():
    prompt = build_prompt(PipelineFlags.parse("FIX_YOU"), context())

    assert "Due to an update of Library com.example from version 1.0 to version 2.0" in prompt
    assert "Client.java" in prompt
    # Not the APR framing.
    assert "Act as an Automatic Program Repair" not in prompt


def test_api_change_lines_dedupes_and_names_the_construct():
    errors = [{
        "constructType": "Method",
        "apiChanges": [
            {"element": "removedMethod", "action": "REMOVED"},
            {"element": "removedMethod", "action": "REMOVED"},
            {"element": "other", "action": "REMOVED", "categoryTypes": ["FIELD_REMOVED"]},
        ],
    }]

    lines = api_change_lines(errors)

    assert lines == (
        "Method removedMethod has been REMOVED in the new version of the dependency.",
        "Field other has been REMOVED in the new version of the dependency.",
    )


def test_api_change_lines_is_empty_when_the_helper_found_nothing():
    assert api_change_lines([{"errorMessage": "x"}]) == ()
