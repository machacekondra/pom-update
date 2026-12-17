"""Prompt construction and response extraction.

One prompt. There used to be nine, switched by a `PIPELINE` environment
variable: three prompt-wording experiments (chain-of-thought, quoting the
failing line, and an alternative phrasing) crossed with whether to include
the API diff. The wording experiments were never measured -- no benchmark
data was ever produced -- and they belong to the question "which prompt is
best", not to the tool. The API diff was never a prompt variant at all: it is
a capability, used here whenever the analysis can be produced.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .edits import (
    DIVIDER_MARKER, REPLACE_MARKER, SEARCH_MARKER, Rejected, describe,
)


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


@dataclass(frozen=True)
class SourceFile:
    """One failing file: where it is, what it holds, what Maven said.

    `used_by` is the caller map: the members elsewhere in the project that
    reference the types this file declares, as signatures rather than source.
    Those files compile today, so they are not in the error log and the model
    never sees them -- which is how a repair that widens a parameter or drops
    an overload breaks twenty places the rebuild then blames on the repair.
    """

    path: str
    source: str
    errors: list[dict[str, Any]] = field(default_factory=list)
    used_by: tuple[str, ...] = ()


@dataclass(frozen=True)
class PromptContext:
    """Everything any prompt is built from.

    Data, not switches. `api_changes` carries the API information when the
    Spoon/japicmp analysis produced some, and is None otherwise -- so "do we
    have API information" and "does the prompt mention API information"
    cannot disagree. They used to: the builder took an `api_diff` flag and an
    `api_result` that could be None independently of it, and the combination
    emitted "The new library version includes these changes:" followed by
    nothing at all.

    `files` is the whole failing set, not one file. A breaking dependency
    update does not respect file boundaries -- the method an interface
    declares and every implementor of it move together -- and repairing each
    file in its own model call meant neither call could see the other's work.
    """

    files: list[SourceFile]
    api_changes: tuple[str, ...] | None = None
    #: Failing files left out because the prompt budget ran out. Named
    #: rather than dropped in silence: a model that cannot see them should
    #: at least know its repair has to keep compiling against them.
    omitted: tuple[str, ...] = ()


def api_change_lines(errors: list[dict[str, Any]]) -> tuple[str, ...]:
    """The API changes the Spoon/japicmp helper attached to these errors."""
    lines: list[str] = []
    seen: set[str] = set()
    for error in errors:
        # constructType describes the error site (the Spoon code element),
        # so the helper writes it on the error rather than on each change.
        # Reading it off the change never matched and always yielded the
        # literal "Construct" -- and since categoryTypes is empty for every
        # ADD, that fallback was the common path, not the rare one.
        construct_type = error.get("constructType") or "Construct"
        for change in error.get("apiChanges", []):
            categories = change.get("categoryTypes") or []
            change_type = _api_change_type(categories[0]) if categories else construct_type
            line = (f"{change_type} {change.get('element', '')} has been "
                    f"{change.get('action', '')} in the new version of the dependency.")
            if line not in seen:
                lines.append(line)
                seen.add(line)
    return tuple(lines)


def _error_lines(errors: list[dict[str, Any]], collapse: bool) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()
    for error in errors:
        message = str(error.get("errorMessage") or "")
        additional = str(error.get("additionalInfo") or "")
        # Repeated messages are collapsed only alongside an API diff, where
        # the same error is reported once per changed element. Kept as it
        # was: changing it would move every baseline number.
        if not collapse or message not in seen:
            lines.append(f"{message}\n{additional}")
            seen.add(message)
    return lines


def build_prompt(context: PromptContext, *, explain: bool = False) -> str:
    """The repair prompt, over the whole failing set."""
    api_changes = context.api_changes
    role = "Act as an Automatic Program Repair (APR) tool"
    output = "." if explain else ", reply only with code, without explanation."
    header = (
        f"{role}{output}\n"
        "You are specialized in breaking dependency updates, in which the failure is caused by an external dependency.\n"
        "To solve the failure you can only work on the client code."
    )

    several = len(context.files) > 1
    blocks: list[str] = []
    for item in context.files:
        errors = "\n".join(_error_lines(item.errors, collapse=api_changes is not None))
        used_by = ""
        if item.used_by:
            used_by = (
                f"\nElsewhere in the project, these still compile and use "
                f"{item.path}. They are not shown and you cannot edit them, "
                f"so your repair has to keep working for them:\n"
                + "\n".join(f"- {line}" for line in item.used_by)
            )
        blocks.append(
            f"File: {item.path}\n"
            f"```java\n{item.source}\n```\n"
            f"Errors reported in {item.path}:\n{errors}"
            f"{used_by}"
        )
    lead = ("The following client files fail to compile. They are part of one "
            "project and must end up consistent with each other.\n\n"
            if several else "The following client code fails:\n\n")
    source_block = lead + "\n\n".join(blocks)
    if context.omitted:
        source_block += (
            "\n\nThese files also fail to compile but are not shown, because "
            "the whole failing set did not fit in one request. You cannot "
            "edit them; they will be offered on a later attempt:\n"
            + "\n".join(f"- {path}" for path in context.omitted)
        )

    api_block = ""
    # Only when there is something to list. The header used to be emitted on
    # the flag alone, so an empty result promised the model a list of changes
    # and then gave it nothing.
    if api_changes:
        api_block = (
            "\n\nThe errors are caused by a change in the API of the dependency. "
            "The new library version includes these changes:\n"
            + "\n".join(api_changes)
        )

    goal = (
        "Repair these client files so they work with the updated dependency and "
        "resolve the reported build errors. They are compiled together: a change "
        "to one must be matched by its callers in the others."
        if several else
        "Repair this client class so it works with the updated dependency and "
        "resolves the reported build errors."
    )
    scope = (
        "- Change only the client files given above. You may edit any of them.\n"
        "- When you change a signature, update every caller shown above to match.\n"
        if several else
        "- Change only the provided client class.\n"
    )
    if any(item.used_by for item in context.files):
        scope += ("- Stay compatible with the uses listed under each file. Those "
                  "files are not shown to you and will not be repaired.\n")

    prompt = (
        f"{header}\n\n"
        "Goal:\n"
        f"{goal}\n\n"
        "Success criteria:\n"
        "- Resolve the reported errors against the updated dependency.\n"
        "- Use the listed API changes when available; do not rely on APIs removed from the updated dependency.\n"
        "- Preserve the code's intended behavior and avoid unrelated changes.\n\n"
        "Constraints:\n"
        f"{scope}"
        "- Keep public method signatures unchanged unless the dependency forces a change.\n"
        "- Remove @Override only when the method no longer overrides a method in the updated dependency.\n"
        "- Update imports when required.\n\n"
        "Verification:\n"
        "The repair workflow will rebuild the project after applying your edits. Do not claim the build passed; the rebuild result determines that.\n\n"
        f"{source_block}{api_block}\n\n"
        f"{edit_format(explain=explain)}"
    )
    return prompt


#: How edits come back. Search/replace rather than the whole class: a model
#: asked to reproduce a long file elides the middle, and the elision used to
#: be written straight over the source.
_EDIT_BLOCKS = f"""\
Reply with one or more edits. Each one starts with the path of the file it
applies to, exactly as given above, then:

src/main/java/com/example/Example.java
{SEARCH_MARKER}
lines copied exactly from that file
{DIVIDER_MARKER}
what those lines should become
{REPLACE_MARKER}

Rules:
- Copy the SEARCH section character for character from the file, including
  indentation, comments and blank lines.
- Include enough surrounding lines that the SEARCH section matches exactly
  one place in that file, and no more than that.
- Use a separate block for each place that changes, and repeat the path
  whenever you move to a different file.
- Edit as many of the given files as the repair needs.
"""

EDIT_FORMAT = _EDIT_BLOCKS + (
    "- Output only the paths and blocks. No explanation, no fences, and never a\n"
    "  whole class."
)


def edit_format(*, explain: bool = False) -> str:
    if not explain:
        return EDIT_FORMAT
    return _EDIT_BLOCKS + (
        "- Output paths and edit blocks without fences or whole classes.\n"
        "- Finish with one line starting with REPAIR_NOTE=. In one or two sentences, "
        "name the diagnostic your proposal addresses and describe the effect of the change. "
        "Leave the build result to the workflow."
    )


def repair_note(response: str) -> str | None:
    last = response.rstrip().rpartition("\n")[2].strip()
    if last.startswith("REPAIR_NOTE="):
        return last.removeprefix("REPAIR_NOTE=").strip()[:500] or None
    return None


def retry_prompt(previous: str, rejected: list[Rejected],
                 notes: Sequence[str] = ()) -> str:
    """Ask again for the edits that could not be applied.

    An unmatched SEARCH section is a detectable failure rather than a silent
    corruption, so it is worth one more round trip. Before this, a reply the
    repair could not use ended the case as ERROR_MODEL_RESPONSE.

    `notes` carries refusals that are not about a particular block -- a POM
    edit outside what the repair is allowed to change, a locale request that
    contradicts itself. The model cannot correct those from the blocks alone.
    """
    problems = [describe(rejected)] if rejected else []
    problems.extend(notes)
    return (
        f"{previous}\n\n"
        "--- Your previous reply ---\n\n"
        f"{chr(10).join(problems)}\n\n"
        "--- Try again ---\n\n"
        "Reply with corrected edits for the changes above, in the same format. "
        "Copy each SEARCH section character for character out of the file as "
        "it was shown to you, and include enough lines around it to be unique. "
        "Leave out any edit you no longer think is needed."
    )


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
