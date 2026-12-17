"""Git operations on the client checkout."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .process import run


def run_git(project: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    git_env = os.environ.copy()
    git_env.setdefault("GIT_AUTHOR_NAME", "Update Workflow")
    git_env.setdefault("GIT_AUTHOR_EMAIL", "update-workflow@localhost")
    git_env.setdefault("GIT_COMMITTER_NAME", git_env["GIT_AUTHOR_NAME"])
    git_env.setdefault("GIT_COMMITTER_EMAIL", git_env["GIT_AUTHOR_EMAIL"])
    return run(["git", "-C", str(project), *args], check=check, env=git_env)


def ensure_repository(project: Path, *, start_from_original: bool = True) -> None:
    if run_git(project, "rev-parse", "--git-dir", check=False).returncode != 0:
        run_git(project, "init")
    head = run_git(project, "rev-parse", "--verify", "HEAD", check=False)
    if head.returncode != 0:
        run_git(project, "add", "--all")
        run_git(project, "commit", "--allow-empty", "-m", "Initial commit for breaking dependency update")
    branch = run_git(project, "branch", "--list", "original_status").stdout.strip()
    if branch:
        if start_from_original:
            run_git(project, "checkout", "original_status")
    else:
        run_git(project, "add", "--all")
        run_git(project, "commit", "--allow-empty", "-m", "Committing changes to create branch original_status")
        run_git(project, "checkout", "-b", "original_status")


def branch_exists(project: Path, name: str) -> bool:
    return run_git(project, "rev-parse", "--verify", "--quiet",
                   f"refs/heads/{name}", check=False).returncode == 0


def new_branch(project: Path, name: str) -> str:
    """Commit what is on disk and switch to a fresh branch. Returns its name.

    A name already taken gets a numeric suffix rather than being skipped.
    Returning early on a name collision left the repair running on whatever
    branch the previous one happened to leave checked out -- `repair_werror`
    is a fixed name, so a werror -> compilation -> werror sequence quietly
    committed the second werror fix onto the compilation branch.
    """
    unique, suffix = name, 2
    while branch_exists(project, unique):
        unique = f"{name}_{suffix}"
        suffix += 1
    run_git(project, "add", "--all")
    run_git(project, "commit", "--allow-empty", "-m", f"Committing changes to create branch {unique}")
    run_git(project, "checkout", "-b", unique)
    return unique


def commit_changes(project: Path, message: str) -> None:
    run_git(project, "add", "--all")
    run_git(project, "commit", "--allow-empty", "-m", message)


def revert_to_parent(project: Path) -> None:
    """Drop the last commit and reset the working tree to its parent.

    Used when a repair's rebuild came back worse than what it started from,
    so the tree the next step sees is the one that was merely broken rather
    than the one the repair broke further.

    This discards the commit rather than recording an undo on top of it:
    `ensure_repository` commits with no `.gitignore`, so Maven's `target/`
    is tracked and a rebuild leaves the tree dirty -- which `git revert`
    refuses to work on and `reset --hard` simply clears. The patch itself is
    still readable afterwards in the attempt's patch folder, under
    `original/`, `updated/` and `diffs/`.
    """
    run_git(project, "reset", "--hard", "HEAD~1")
