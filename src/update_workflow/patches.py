"""Patch-folder bookkeeping for one case."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

#: Keep artifact names clear of the 255-byte limit most filesystems impose,
#: with room for the longest suffix we append (`_model_response.txt`).
MAX_STEM_LENGTH = 180


def artifact_stem(file_path: str | Path) -> str:
    """A filesystem-safe name that is unique per *source path*.

    Everything in a patch folder used to be keyed on the base name, so two
    classes called `Client.java` in different packages overwrote each other's
    prompt, diff and stored errors -- and the prefix/postfix error counts the
    benchmark reports were computed from whichever one happened to be written
    last. Keying on the whole path fixes the collision.

        /project/src/main/java/demo/Client.java
          -> project_src_main_java_demo_Client.java
    """
    parts = Path(str(file_path).replace("\\", "/").lstrip("/")).parts
    stem = "_".join(parts) or "unnamed"
    if len(stem) <= MAX_STEM_LENGTH:
        return stem
    # Keep the tail, which is the part a human reads, and make the truncation
    # injective again with a digest of the full path.
    digest = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:12]
    return f"{digest}_{stem[-(MAX_STEM_LENGTH - len(digest) - 1):]}"


def initialize_patch_folder(state: dict[str, Any]) -> str:
    pipeline = state["pipeline"]
    breaking_update = state["breakingUpdate"]
    output_root = Path(pipeline["outPutPatchFolder"])
    commit = breaking_update["breakingCommit"]
    patches = output_root / commit / "patches"
    patches.mkdir(parents=True, exist_ok=True)
    existing_numbers = [
        int(match.group(1))
        for child in patches.iterdir()
        if child.is_dir() and (match := re.fullmatch(r"patch(\d+)", child.name))
    ]
    patch_path = patches / f"patch{max(existing_numbers, default=0) + 1}"
    patch_path.mkdir()
    return str(patch_path)


def store_errors(patch_folder: Path, stage: str,
                  errors: dict[str, list[dict[str, Any]]]) -> None:
    files_dir = patch_folder / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    (files_dir / f"{stage}_Files.txt").write_text(
        "\n".join(sorted(errors)) + ("\n" if errors else ""), encoding="utf-8"
    )
    error_dir = patch_folder / "errors" / stage
    error_dir.mkdir(parents=True, exist_ok=True)
    for file_path, file_errors in errors.items():
        entries: dict[str, None] = {}
        for error in file_errors:
            message = re.sub(r"\[ERROR\] .*?:\[\d+,\d+\] ", "", error.get("errorMessage", ""))
            message += str(error.get("additionalInfo") or "").replace("\n", " ")
            entries.setdefault(f"{error.get('clientLinePosition', '')}:{message}\n", None)
        # One truncating write. Appending per error line reopened the file
        # once per error and, on a second snapshot of the same stage, left
        # the previous run's entries in place for the metrics to count twice.
        (error_dir / f"{artifact_stem(file_path)}.txt").write_text(
            "".join(entries), encoding="utf-8")
