"""Building the repair prompt from a context.

There is one prompt. The builder used to take an `api_diff` flag plus an
`api_result` that could be None independently of it; the pair could disagree,
and when it did the prompt told the model "The new library version includes
these changes:" and then stopped. `PromptContext.api_changes` makes having
the data and using it the same fact.
"""

from __future__ import annotations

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
    return PromptContext(**({"source": SOURCE, "errors": ERRORS} | overrides))


def test_no_api_information_means_no_api_section():
    prompt = build_prompt(context())

    assert API_HEADER not in prompt


def test_an_empty_api_result_does_not_promise_a_list():
    """The bug: the header was emitted on the flag, the list on the data."""
    prompt = build_prompt(context(api_changes=()))

    assert API_HEADER not in prompt
    assert not prompt.rstrip().endswith(":")


def test_api_changes_are_listed_when_there_are_some():
    prompt = build_prompt(context(
        api_changes=("Method removedMethod has been REMOVED in the new version of the dependency.",)
    ))

    assert API_HEADER in prompt
    assert "Method removedMethod has been REMOVED" in prompt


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
