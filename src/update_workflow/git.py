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


def new_branch(project: Path, name: str) -> None:
    exists = run_git(project, "branch", "--list", name).stdout.strip()
    if exists:
        return
    run_git(project, "add", "--all")
    run_git(project, "commit", "--allow-empty", "-m", f"Committing changes to create branch {name}")
    run_git(project, "checkout", "-b", name)


def commit_changes(project: Path, message: str) -> None:
    run_git(project, "add", "--all")
    run_git(project, "commit", "--allow-empty", "-m", message)
