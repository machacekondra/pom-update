"""Patch-folder bookkeeping for one case."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any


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
        destination = error_dir / f"{Path(file_path).name}.txt"
        existing: set[str] = set()
        for error in file_errors:
            message = re.sub(r"\[ERROR\] .*?:\[\d+,\d+\] ", "", error.get("errorMessage", ""))
            message += str(error.get("additionalInfo") or "").replace("\n", " ")
            entry = f"{error.get('clientLinePosition', '')}:{message}\n"
            if entry not in existing:
                with destination.open("a", encoding="utf-8") as output:
                    output.write(entry)
                existing.add(entry)
