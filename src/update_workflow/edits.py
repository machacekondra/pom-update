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
from typing import Callable

SEARCH_MARKER = "<<<<<<< SEARCH"
DIVIDER_MARKER = "======="
REPLACE_MARKER = ">>>>>>> REPLACE"

#: A block, with the file it applies to on a line above it. The path is
#: optional so a single-file reply still parses; everything between the path
#: and the marker (a fence, a blank line) is skipped.
BLOCK = re.compile(
    r"(?:^(?P<path>[^\s<>=`][^\n<>=]*?(?:\.java|\.xml))[ \t]*\n(?:[^\n]*\n)??)?"
    r"^<{5,9} SEARCH[^\n]*\n(?P<search>.*?)"
    r"^={5,9}[^\n]*\n(?P<replace>.*?)"
    r"^>{5,9} REPLACE[^\n]*$",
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
    #: The file the model said this belongs to, as it wrote it. None when the
    #: reply carried no path, which is the single-file case.
    path: str | None = None


@dataclass(frozen=True)
class Rejected:
    """One edit that could not be applied, and why -- in words for the model."""

    edit: Edit
    reason: str


def parse_edits(response: str) -> list[Edit]:
    """Every search/replace block in the reply, in order.

    A block carries the path written above it. Once a path has been seen,
    later blocks without one are taken to continue the same file, which is
    how models tend to write a run of edits to one class.
    """
    edits: list[Edit] = []
    current: str | None = None
    for match in BLOCK.finditer(response):
        if match.group("path"):
            current = match.group("path").strip()
        edits.append(Edit(
            search=match.group("search"),
            replace=match.group("replace"),
            path=current,
        ))
    return edits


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


def apply_to_files(sources: dict[str, str], edits: list[Edit],
                   resolve: Callable[[str], str | None]) -> tuple[dict[str, str], list[Rejected]]:
    """Apply edits across several files at once.

    `sources` maps a key -- whatever the caller uses to identify a file -- to
    its current text. `resolve` turns the path the model wrote into one of
    those keys, or None if it names nothing we offered it. Returns only the
    files that actually changed.

    A breaking dependency update does not respect file boundaries: renaming
    the method an interface declares means editing the implementors too. The
    repair used to run one independent model call per failing file, so the
    call fixing a signature could not see the call fixing its callers, and
    the two were free to contradict each other.
    """
    only = next(iter(sources)) if len(sources) == 1 else None
    grouped: dict[str, list[Edit]] = {}
    rejected: list[Rejected] = []
    for edit in edits:
        # With a single file in play an unlabelled block is unambiguous.
        key = only if edit.path is None else resolve(edit.path)
        if key is None:
            rejected.append(Rejected(
                edit,
                f"{edit.path!r} is not one of the files you were given"
                if edit.path else
                "the edit did not say which file it applies to",
            ))
            continue
        grouped.setdefault(key, []).append(edit)

    changed: dict[str, str] = {}
    for key, file_edits in grouped.items():
        updated, failures = apply_edits(sources[key], file_edits)
        rejected.extend(failures)
        if updated != sources[key]:
            changed[key] = updated
    return changed, rejected


def rejection_reasons(rejected: list[Rejected]) -> str:
    """Summarize rejected edits for the attempt report."""
    return "\n".join(
        f"The edit to {failure.edit.path or 'the source file'} could not apply because {failure.reason}."
        for failure in rejected
    )


def describe(rejected: list[Rejected]) -> str:
    """The rejections, phrased for the model that produced them."""
    parts = []
    for failure in rejected:
        parts.append(
            f"This edit to {failure.edit.path or 'the file'} was not applied "
            f"because {failure.reason}:\n"
            f"{SEARCH_MARKER}\n{failure.edit.search.strip(chr(10))}\n"
            f"{DIVIDER_MARKER}\n{failure.edit.replace.strip(chr(10))}\n"
            f"{REPLACE_MARKER}"
        )
    return "\n\n".join(parts)
