"""Applying a model's edits to a source file.

The repair used to ask for the whole class back and write whatever came out
over the source. That is the most expensive thing a model can return, and it
fails in a particular way: asked for a 2,000-line class, a model elides the
middle as `// ... rest of the class unchanged`, the file is overwritten with
the truncation, the build fails, and the case is scored as a model that could
not repair it. The prompt's "do not omit unchanged code" was the only thing
standing in the way.

So edits arrive as search/replace blocks instead -- the format aider uses,
and the reason it uses it:

    <<<<<<< SEARCH
    lines copied exactly from the file
    =======
    what they should become
    >>>>>>> REPLACE

A block that does not match anything in the file is a *detectable* failure
rather than a silent corruption, which is what makes the retry in
`repairs/compilation.py` possible.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SEARCH_MARKER = "<<<<<<< SEARCH"
DIVIDER_MARKER = "======="
REPLACE_MARKER = ">>>>>>> REPLACE"

#: The markers, tolerating a stray fence or a path line between blocks.
BLOCK = re.compile(
    r"^<{5,9} SEARCH[^\n]*\n(.*?)^={5,9}[^\n]*\n(.*?)^>{5,9} REPLACE[^\n]*$",
    re.DOTALL | re.MULTILINE,
)

#: Placeholders a model writes when it decides not to repeat your code.
ELISION = re.compile(
    r"//\s*\.\.\.|/\*\s*\.\.\.|\.\.\.\s*(?:rest|remaining|unchanged|other)\b"
    r"|(?:rest|remainder) of the (?:class|file|code|method)s?\s+(?:remains?\s+)?unchanged"
    r"|unchanged\s+code\s+(?:here|omitted)|code\s+omitted",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Edit:
    search: str
    replace: str


@dataclass(frozen=True)
class Rejected:
    """One edit that could not be applied, and why -- in words for the model."""

    edit: Edit
    reason: str


def parse_edits(response: str) -> list[Edit]:
    """Every search/replace block in the reply, in order."""
    return [
        Edit(search=match.group(1), replace=match.group(2))
        for match in BLOCK.finditer(response)
    ]


def looks_elided(text: str) -> bool:
    """Whether a whole-file reply has had its middle cut out."""
    return bool(ELISION.search(text))


def _relaxed(content: str, search: str) -> str | None:
    """Match ignoring trailing whitespace and the indentation of each line.

    A model reproducing a block by eye gets the content right far more often
    than it gets the exact indentation right, and refusing those would send
    us round the retry loop for nothing.
    """
    if not search.strip():
        return None
    wanted = [line.strip() for line in search.strip("\n").split("\n")]
    lines = content.split("\n")
    for start in range(len(lines) - len(wanted) + 1):
        window = lines[start:start + len(wanted)]
        if [line.strip() for line in window] == wanted:
            return "\n".join(window)
    return None


def apply_edits(content: str, edits: list[Edit]) -> tuple[str, list[Rejected]]:
    """Apply what can be applied; report what cannot.

    Each SEARCH is matched against the content as it stands after the earlier
    edits, so two blocks may touch the same region in sequence.
    """
    rejected: list[Rejected] = []
    for edit in edits:
        search = edit.search.strip("\n")
        if not search.strip():
            rejected.append(Rejected(edit, "the SEARCH section was empty"))
            continue

        occurrences = content.count(search)
        if occurrences == 1:
            content = content.replace(search, edit.replace.strip("\n"), 1)
            continue
        if occurrences > 1:
            rejected.append(Rejected(
                edit,
                f"the SEARCH section appears {occurrences} times in the file; "
                "include more surrounding lines so it matches exactly one place",
            ))
            continue

        found = _relaxed(content, search)
        if found is not None:
            content = content.replace(found, edit.replace.strip("\n"), 1)
            continue
        rejected.append(Rejected(
            edit, "the SEARCH section does not appear in the file"))
    return content, rejected


def describe(rejected: list[Rejected]) -> str:
    """The rejections, phrased for the model that produced them."""
    parts = []
    for failure in rejected:
        parts.append(
            f"This edit was not applied because {failure.reason}:\n"
            f"{SEARCH_MARKER}\n{failure.edit.search.strip(chr(10))}\n"
            f"{DIVIDER_MARKER}\n{failure.edit.replace.strip(chr(10))}\n"
            f"{REPLACE_MARKER}"
        )
    return "\n\n".join(parts)
