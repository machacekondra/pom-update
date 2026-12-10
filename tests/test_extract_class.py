"""Picking the fixed class out of a model reply.

This used to choose by position -- the first fenced block, or the last one
under `buggy_line and api_diff` -- which says nothing about where the class
actually is. The chain-of-thought prompts ask for a plan before the patch, so
a plan that quoted a line put a snippet first and the snippet was written over
the source. The resulting compile error was then scored against the prompting
strategy, which is the one thing the benchmark must not get wrong.
"""

from __future__ import annotations

import pytest

from update_workflow.prompts import extract_class

CLASS = "public class Client { public void run() { Helper.renamedMethod(); } }"

PLAN_THEN_CLASS = f"""<repair_strategy>
The call was renamed, so the fix is:
```java
helper.renamedMethod();
```
</repair_strategy>
```java
{CLASS}
```"""


def test_a_plan_that_quotes_a_snippet_does_not_win():
    assert extract_class(PLAN_THEN_CLASS) == CLASS


def test_a_single_block_is_returned_whatever_it_holds():
    assert extract_class(f"```java\n{CLASS}\n```") == CLASS


def test_no_code_block_at_all_is_no_class():
    assert extract_class("I am afraid I cannot help with that.") is None


def test_a_before_and_after_reply_returns_the_after():
    before = "public class Client { public void run() { Helper.removedMethod(); } }"
    reply = f"Before:\n```java\n{before}\n```\nAfter:\n```java\n{CLASS}\n```"

    assert extract_class(reply) == CLASS


def test_a_reply_with_no_declaration_anywhere_falls_back_to_the_last_block():
    """A false negative must not become a terminal ERROR_MODEL_RESPONSE.

    Returning None here would convert a repair the old code would have
    applied into a dead case -- corrupting exactly the comparisons this
    change exists to protect.
    """
    reply = "```java\nint a = 1;\n```\nand then\n```java\nint b = 2;\n```"

    assert extract_class(reply) == "int b = 2;"


@pytest.mark.parametrize("declaration", [
    "public class Client {}",
    "public final class Client<T> implements Runnable {}",
    "interface Client {}",
    "public enum Client { A, B }",
    "public record Client(int a) {}",
    "public @interface Client {}",
])
def test_every_java_type_declaration_counts_as_a_class(declaration):
    reply = f"```java\nhelper.call();\n```\n```java\n{declaration}\n```"

    assert extract_class(reply) == declaration


def test_annotated_and_wrapped_declarations_are_still_found():
    declaration = (
        "@Service\n"
        "public final class Client<T extends Bar>\n"
        "        implements Baz {\n"
        "}"
    )
    reply = f"```java\nx.y();\n```\n```java\n{declaration}\n```"

    assert extract_class(reply) == declaration
