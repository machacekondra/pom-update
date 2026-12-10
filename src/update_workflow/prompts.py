"""Prompt construction and response extraction."""

from __future__ import annotations

import re
from typing import Any

from .config import PipelineFlags


def _api_change_type(api_type: str) -> str:
    types = {
        "METHOD_ADDED_TO_INTERFACE": "Method", "METHOD_REMOVED": "Method",
        "METHOD_NOW_FINAL": "Method", "METHOD_NOW_ABSTRACT": "Method",
        "METHOD_RETURN_TYPE_CHANGED": "Method", "METHOD_ADDED_TO_PUBLIC_CLASS": "Method",
        "METHOD_DEFAULT_ADDED_IN_IMPLEMENTED_INTERFACE": "Method",
        "METHOD_ABSTRACT_ADDED_IN_IMPLEMENTED_INTERFACE": "Method",
        "METHOD_ABSTRACT_ADDED_IN_SUPERCLASS": "Method",
        "METHOD_NO_LONGER_THROWS_CHECKED_EXCEPTION": "Method",
        "METHOD_NOW_THROWS_CHECKED_EXCEPTION": "Method", "METHOD_REMOVED_IN_SUPERCLASS": "Method",
        "FIELD_REMOVED": "Field", "FIELD_NOW_FINAL": "Field", "FIELD_NO_LONGER_STATIC": "Field",
        "FIELD_NOW_STATIC": "Field", "FIELD_LESS_ACCESSIBLE": "Field",
        "ANNOTATION_DEPRECATED_ADDED": "Field", "FIELD_TYPE_CHANGED": "Field",
        "FIELD_STATIC_AND_OVERRIDES_STATIC": "Field", "FIELD_REMOVED_IN_SUPERCLASS": "Field",
        "FIELD_GENERICS_CHANGED": "Field", "CLASS_LESS_ACCESSIBLE": "Class",
        "CLASS_NOW_ABSTRACT": "Class", "CLASS_NOW_FINAL": "Class",
        "CLASS_NOW_CHECKED_EXCEPTION": "Class", "CLASS_REMOVED": "Class",
        "SUPERCLASS_ADDED": "Class", "SUPERCLASS_REMOVED": "Class", "CLASS_TYPE_CHANGED": "Class",
        "CLASS_GENERIC_TEMPLATE_CHANGED": "Class", "ANNOTATION_REMOVED": "Class",
        "ANNOTATION_ADDED": "Class", "TYPE_DEPENDENCY": "Class",
        "CLASS_GENERIC_TEMPLATE_GENERICS_CHANGED": "Class", "INTERFACE_REMOVED": "Interface",
        "INTERFACE_ADDED": "Interface", "METHOD_ABSTRACT_ADDED_TO_CLASS": "Interface",
        "METHOD_NEW_DEFAULT": "Interface", "CONSTRUCTOR_REMOVED": "Constructor",
    }
    return types.get(api_type, api_type)


def make_prompt(flags: PipelineFlags, source: str,
                errors: list[dict[str, Any]], api_result: dict[str, Any] | None) -> str:
    header = (
        "Act as an Automatic Program Repair (APR) tool, reply only with code, without explanation.\n"
        "You are specialized in breaking dependency updates, in which the failure is caused by an external dependency.\n"
        "To solve the failure you can only work on the client code."
    )
    source_block = f"the following client code fails:\n```java\n{source}\n```"
    if flags.buggy_line:
        lines = "\n".join(f"```java\n{error.get('lineInCode') or buggy_line_from_source(source, error)}\n```" for error in errors)
        source_block += f"\nThe error is triggered in these specific lines:\n{lines}"

    error_lines: list[str] = []
    seen_errors: set[str] = set()
    api_lines: list[str] = []
    seen_api: set[str] = set()
    for error in errors:
        message = str(error.get("errorMessage") or "")
        additional = str(error.get("additionalInfo") or "")
        if not flags.api_diff or message not in seen_errors:
            error_lines.append(f"{message}\n{additional}")
            seen_errors.add(message)
        if flags.api_diff and api_result:
            # constructType describes the error site (the Spoon code element),
            # so the helper writes it on the error rather than on each change.
            # Reading it off the change never matched and always yielded the
            # literal "Construct" -- and since categoryTypes is empty for every
            # ADD, that fallback was the common path, not the rare one.
            construct_type = error.get("constructType") or "Construct"
            for change in error.get("apiChanges", []):
                categories = change.get("categoryTypes") or []
                change_type = _api_change_type(categories[0]) if categories else construct_type
                line = f"{change_type} {change.get('element', '')} has been {change.get('action', '')} in the new version of the dependency."
                if line not in seen_api:
                    api_lines.append(line)
                    seen_api.add(line)
    error_block = "with the following error information:\n" + "\n".join(error_lines)
    if flags.api_diff:
        error_block += (
            "\nThe error is caused by a change in the API of the dependency. The new library version includes these changes:\n"
            + "\n".join(api_lines)
        )

    prompt = (
        f"{header}\n\n{source_block}\n\n{error_block}\n\n"
        "Propose a patch that fixes the issue. Return only a complete and compilable class in a fenced code block.\n"
        "Do not omit unchanged code or use placeholders such as // ... (rest of the class remains unchanged).\n"
        "Do not change method signatures. You may add variables if useful.\n"
        "Remove @Override only when the method no longer overrides a method in the updated dependency.\n"
        "Update imports when required by the newer dependency version, and avoid unrelated changes.\n"
        "Return only the fixed class."
    )
    if flags.chain_of_thought:
        prompt += (
            "\nBefore the patch, briefly plan the repair inside <repair_strategy> tags. "
            "Then return the complete fixed class in a fenced java code block."
        )
    return prompt


def make_fix_you_prompt(source: str, errors: list[dict[str, Any]],
                         pipeline: dict[str, Any], file_name: str) -> str:
    error_text = "\n".join(
        f"{error.get('errorMessage', '')}\n{error.get('additionalInfo', '')}"
        for error in errors
    )
    return (
        f"Due to an update of Library {pipeline.get('libraryName')} from version "
        f"{pipeline.get('baseVersion')} to version {pipeline.get('newVersion')}, "
        f"the code in file {file_name} below is causing errors.\n\n"
        f"Here is the error message:\n{error_text}\n\n"
        "Update the provided code to fix this error. Focus only on updates that do not "
        "change the code's functionality and are related to the library version update.\n\n"
        "Reply in this format:\n"
        "1. The full updated code in a fenced java code block. Keep unchanged code and "
        "do not use placeholders.\n"
        "2. An explanation of the changes.\n\n"
        f"Provided code:\n```java\n{source}\n```\n\nYour response:"
    )


def buggy_line_from_source(source: str, error: dict[str, Any]) -> str:
    try:
        return source.splitlines()[int(error["clientLinePosition"]) - 1].strip()
    except (IndexError, ValueError, KeyError):
        return ""


#: A block that declares a type is the class; a block that declares none is a
#: snippet the model quoted while explaining itself.
TYPE_DECLARATION = re.compile(r"\b(?:class|interface|enum|record)\s+\w+")

CODE_BLOCK = re.compile(r"```java(.*?)```", re.DOTALL)


def extract_class(response: str) -> str | None:
    """The complete class from a model reply, or None if there is not one.

    Chosen by what a block contains, not by where it sits or which pipeline
    asked for it. The old rule took the first block, except under
    `buggy_line and api_diff`, where it took the last -- a condition with no
    bearing on where the class actually landed. The chain-of-thought prompts
    ask for a plan *before* the patch, so a plan that quoted a line put that
    snippet first; three of the four CoT pipelines then wrote the snippet
    over the source file and scored the resulting compile error against the
    prompting strategy under test.
    """
    blocks = [block.strip() for block in CODE_BLOCK.findall(response)]
    if not blocks:
        return None
    declarations = [block for block in blocks if TYPE_DECLARATION.search(block)]
    # The last of them: a reply that shows "before" and then "after" means
    # the after. Falling back to the last block rather than None keeps a
    # false negative here from turning a working repair into a terminal
    # ERROR_MODEL_RESPONSE -- the failure mode this change exists to avoid.
    return (declarations or blocks)[-1]
