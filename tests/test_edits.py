"""Search/replace edits, the format borrowed from aider.

The repair used to ask for the whole class back and write whatever came out
over the source file. A model that elides the middle of a long file then
truncates it, the build fails, and the case is scored as a model that could
not repair it. A SEARCH section that matches nothing is a failure we can see.
"""

from __future__ import annotations

import pytest

from update_workflow.edits import (
    Edit, apply_edits, apply_to_files, describe, looks_elided, parse_edits,
)

SOURCE = """\
package com.example;

public class Client {
    public void run() {
        Helper.removedMethod();
    }

    public void other() {
        Helper.removedMethod();
    }
}
"""


def block(search: str, replace: str) -> str:
    return f"<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE"


class TestParsing:
    def test_a_single_block(self):
        edits = parse_edits(block("old();", "new();"))

        assert edits == [Edit(search="old();\n", replace="new();\n")]

    def test_several_blocks_keep_their_order(self):
        reply = block("a();", "b();") + "\n\n" + block("c();", "d();")

        assert [edit.search.strip() for edit in parse_edits(reply)] == ["a();", "c();"]

    def test_prose_and_fences_around_the_blocks_are_ignored(self):
        reply = (
            "Here is the fix:\n\n```java\n"
            + block("old();", "new();")
            + "\n```\nHope that helps."
        )

        assert len(parse_edits(reply)) == 1

    def test_a_reply_with_no_blocks(self):
        assert parse_edits("I would change removedMethod to renamedMethod.") == []


class TestApplying:
    def test_an_exact_match_is_replaced(self):
        edits = parse_edits(block(
            "    public void run() {\n        Helper.removedMethod();",
            "    public void run() {\n        Helper.renamedMethod();"))

        updated, rejected = apply_edits(SOURCE, edits)

        assert rejected == []
        assert "renamedMethod" in updated
        # The other call site is untouched: this is a targeted edit.
        assert updated.count("removedMethod") == 1

    def test_indentation_differences_are_tolerated(self):
        """Models reproduce content more reliably than leading whitespace."""
        edits = parse_edits(block("public void run() {", "public void execute() {"))

        updated, rejected = apply_edits(SOURCE, edits)

        assert rejected == []
        assert "    public void execute() {" in updated

    def test_an_ambiguous_match_is_rejected_not_guessed(self):
        edits = parse_edits(block("Helper.removedMethod();", "Helper.renamedMethod();"))

        updated, rejected = apply_edits(SOURCE, edits)

        assert updated == SOURCE
        assert len(rejected) == 1
        assert "appears 2 times" in rejected[0].reason

    def test_a_search_that_is_not_there_is_rejected(self):
        edits = parse_edits(block("Helper.neverExisted();", "x();"))

        updated, rejected = apply_edits(SOURCE, edits)

        assert updated == SOURCE
        assert "does not appear" in rejected[0].reason

    def test_an_empty_search_is_rejected(self):
        updated, rejected = apply_edits(SOURCE, [Edit(search="\n", replace="x();")])

        assert updated == SOURCE
        assert "empty" in rejected[0].reason

    def test_good_edits_still_apply_when_another_fails(self):
        edits = parse_edits(
            block("    public void run() {", "    public void start() {")
            + "\n\n" + block("Helper.neverExisted();", "x();"))

        updated, rejected = apply_edits(SOURCE, edits)

        assert "public void start()" in updated
        assert len(rejected) == 1

    def test_later_edits_see_earlier_ones(self):
        edits = parse_edits(
            block("public class Client {", "public class Renamed {")
            + "\n\n" + block("public class Renamed {", "public final class Renamed {"))

        updated, rejected = apply_edits(SOURCE, edits)

        assert rejected == []
        assert "public final class Renamed {" in updated


class TestElisionDetection:
    @pytest.mark.parametrize("text", [
        "public class C {\n    // ... rest of the class unchanged\n}",
        "public class C {\n    /* ... */\n}",
        "public class C {\n    // remainder of the file remains unchanged\n}",
        "public class C {\n    // unchanged code omitted\n}",
    ])
    def test_placeholders_are_spotted(self, text):
        assert looks_elided(text)

    def test_real_code_is_not_a_false_positive(self):
        assert not looks_elided(SOURCE)

    def test_an_ellipsis_in_a_string_literal_is_not_elision(self):
        assert not looks_elided('String message = "Loading...";')


def test_rejections_are_described_back_to_the_model():
    edits = parse_edits(block("Helper.neverExisted();", "x();"))
    _, rejected = apply_edits(SOURCE, edits)

    text = describe(rejected)

    assert "does not appear in the file" in text
    assert "Helper.neverExisted();" in text
    assert "<<<<<<< SEARCH" in text


CALLER = """\
package com.example;

public class Caller {
    public void go() {
        new Client().run();
    }
}
"""


class TestWhichFileABlockBelongsTo:
    def test_a_path_above_the_block_is_picked_up(self):
        reply = "src/main/java/com/example/Client.java\n" + block("a();", "b();")

        assert parse_edits(reply)[0].path == "src/main/java/com/example/Client.java"

    def test_a_fence_between_the_path_and_the_block_is_skipped(self):
        reply = "src/main/java/Client.java\n```java\n" + block("a();", "b();") + "\n```"

        assert parse_edits(reply)[0].path == "src/main/java/Client.java"

    def test_later_blocks_inherit_the_last_path(self):
        """Models write a run of edits to one class without repeating it."""
        reply = ("A.java\n" + block("a();", "b();") + "\n\n" + block("c();", "d();"))

        assert [edit.path for edit in parse_edits(reply)] == ["A.java", "A.java"]

    def test_a_new_path_switches_files(self):
        reply = ("A.java\n" + block("a();", "b();")
                 + "\n\nB.java\n" + block("c();", "d();"))

        assert [edit.path for edit in parse_edits(reply)] == ["A.java", "B.java"]

    def test_no_path_at_all_stays_none(self):
        assert parse_edits(block("a();", "b();"))[0].path is None


class TestApplyingAcrossFiles:
    SOURCES = {"client": SOURCE, "caller": CALLER}

    def resolve(self, written):
        return {"Client.java": "client", "Caller.java": "caller"}.get(written)

    def test_each_edit_goes_to_the_file_it_names(self):
        edits = parse_edits(
            "Client.java\n" + block("    public void run() {", "    public void start() {")
            + "\n\nCaller.java\n" + block("new Client().run();", "new Client().start();"))

        changed, rejected = apply_to_files(self.SOURCES, edits, self.resolve)

        assert rejected == []
        assert "public void start()" in changed["client"]
        assert "new Client().start();" in changed["caller"]

    def test_only_the_files_that_changed_come_back(self):
        edits = parse_edits("Client.java\n" + block("public void run() {", "public void start() {"))

        changed, _ = apply_to_files(self.SOURCES, edits, self.resolve)

        assert set(changed) == {"client"}

    def test_a_file_we_did_not_offer_is_rejected(self):
        edits = parse_edits("Other.java\n" + block("a();", "b();"))

        changed, rejected = apply_to_files(self.SOURCES, edits, self.resolve)

        assert changed == {}
        assert "not one of the files you were given" in rejected[0].reason

    def test_a_failure_in_one_file_does_not_stop_another(self):
        edits = parse_edits(
            "Client.java\n" + block("Helper.neverExisted();", "x();")
            + "\n\nCaller.java\n" + block("new Client().run();", "new Client().start();"))

        changed, rejected = apply_to_files(self.SOURCES, edits, self.resolve)

        assert set(changed) == {"caller"}
        assert len(rejected) == 1

    def test_an_unlabelled_edit_is_unambiguous_with_one_file(self):
        edits = parse_edits(block("public void run() {", "public void start() {"))

        changed, rejected = apply_to_files({"client": SOURCE}, edits, self.resolve)

        assert rejected == []
        assert "public void start()" in changed["client"]

    def test_an_unlabelled_edit_is_rejected_with_several(self):
        edits = parse_edits(block("public void run() {", "public void start() {"))

        changed, rejected = apply_to_files(self.SOURCES, edits, self.resolve)

        assert changed == {}
        assert "did not say which file" in rejected[0].reason

    def test_the_rejection_names_the_file(self):
        edits = parse_edits("Client.java\n" + block("Helper.neverExisted();", "x();"))
        _, rejected = apply_to_files(self.SOURCES, edits, self.resolve)

        assert "This edit to Client.java was not applied" in describe(rejected)
