"""Building the repair prompt from a context.

There is one prompt. The builder used to take an `api_diff` flag plus an
`api_result` that could be None independently of it; the pair could disagree,
and when it did the prompt told the model "The new library version includes
these changes:" and then stopped. `PromptContext.api_changes` makes having
the data and using it the same fact.
"""

from __future__ import annotations

from update_workflow.prompts import (
    PromptContext, SourceFile, api_change_lines, build_prompt,
)

SOURCE = "public class Client { void run() { Helper.removedMethod(); } }"

ERRORS = [{
    "errorMessage": "[ERROR] Client.java:[1,40] cannot find symbol",
    "additionalInfo": "  symbol: method removedMethod()",
    "clientLinePosition": "1",
}]

API_HEADER = "The new library version includes these changes:"


CALLER = "public class Caller { void go() { new Client().run(); } }"

CALLER_ERRORS = [{
    "errorMessage": "[ERROR] Caller.java:[1,40] cannot find symbol",
    "additionalInfo": "  symbol: method run()",
    "clientLinePosition": "1",
}]


def one_file() -> SourceFile:
    return SourceFile(
        path="src/main/java/com/example/Client.java", source=SOURCE, errors=ERRORS)


def context(**overrides) -> PromptContext:
    return PromptContext(**({"files": [one_file()]} | overrides))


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


class TestTheWholeFailingSet:
    """The prompt carries every failing file, not one.

    A breaking dependency update does not respect file boundaries: the method
    an interface declares and every implementor of it move together. Repairing
    each file in its own call meant neither call could see the other's work.
    """

    def several(self, **overrides) -> PromptContext:
        return PromptContext(**({"files": [
            one_file(),
            SourceFile(path="src/main/java/com/example/Caller.java",
                       source=CALLER, errors=CALLER_ERRORS),
        ]} | overrides))

    def test_every_file_appears_with_its_path_source_and_errors(self):
        prompt = build_prompt(self.several())

        for path, source, error in (
            ("src/main/java/com/example/Client.java", SOURCE, "method removedMethod()"),
            ("src/main/java/com/example/Caller.java", CALLER, "method run()"),
        ):
            assert f"File: {path}" in prompt
            assert source in prompt
            assert error in prompt

    def test_the_errors_are_attributed_to_the_file_they_came_from(self):
        """Otherwise one pool of errors leaves the model to guess the owner."""
        prompt = build_prompt(self.several())

        client = prompt.index("src/main/java/com/example/Client.java")
        caller = prompt.index("File: src/main/java/com/example/Caller.java")
        assert client < prompt.index("method removedMethod()") < caller

    def test_the_files_are_said_to_belong_together(self):
        prompt = build_prompt(self.several())

        assert "must end up consistent with each other" in prompt
        assert "update every caller shown above to match" in prompt

    def test_a_single_file_is_not_described_as_a_set(self):
        prompt = build_prompt(context())

        assert "must end up consistent with each other" not in prompt
        assert "Change only the provided client class." in prompt

    def test_the_edit_format_asks_for_a_path_per_block(self):
        prompt = build_prompt(self.several())

        assert "starts with the path of the file it" in prompt
        assert "repeat the path" in prompt
