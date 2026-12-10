"""Environment and run-wide configuration."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv


def _checkout_root() -> Path | None:
    """The repository root, when this package is running from a checkout.

    `parents[2]` is the repo root for `src/update_workflow/config.py`. For an
    installed package it is whatever happens to be two levels above
    site-packages -- a meaningless directory. Everything that used to be
    anchored on it (the `.env` file, the child-process working directory, the
    helper jar) silently pointed into the virtualenv's internals, so a
    pip-installed `update-workflow fix` could not read the user's `.env` at
    all. Detect the checkout instead of assuming it.
    """
    candidate = Path(__file__).resolve().parents[2]
    return candidate if (candidate / "pyproject.toml").is_file() else None


#: Repository root when running from a source checkout, else None.
CHECKOUT_ROOT = _checkout_root()


def working_directory() -> Path:
    """Where this package's child processes should run.

    In a checkout that is the repository root, which is where the evaluation
    harness expects the LLM cost files and where the helper jar is built. For
    an installed package it is wherever the user invoked the tool.
    """
    return CHECKOUT_ROOT or Path.cwd()


def env_file(start: str | Path | None = None) -> Path | None:
    """The `.env` that applies here: nearest ancestor of `start`, else the
    checkout's own.

    Searching upwards is what every other tool with a dotenv does, and it is
    the only thing that works for an installed package: the user's file sits
    in the project they are repairing, not next to the wheel.
    """
    origin = Path(start).resolve() if start else Path.cwd().resolve()
    for directory in (origin, *origin.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    if CHECKOUT_ROOT is not None and (CHECKOUT_ROOT / ".env").is_file():
        return CHECKOUT_ROOT / ".env"
    return None


def load_config(start: str | Path | None = None) -> None:
    """Load `.env` and set defaults that depend on where we are running.

    `start` is the directory to search from; the project being repaired, when
    the caller knows it. Values already in the environment always win.
    """
    found = env_file(start)
    if found is not None:
        load_dotenv(found, override=False)
    # Only point at the helper jar if it is actually there. A relative default
    # that resolves to nothing turns "the jar is not built" into an opaque
    # "could not load main class" from the JVM, instead of the explanation
    # spoon.py raises when the variable is unset.
    default_jar = working_directory() / "target" / "SpoonJapicmpHelper.jar"
    if default_jar.is_file():
        os.environ.setdefault("UPDATE_WORKFLOW_JAVA_CLASSPATH", str(default_jar))


def command_timeout() -> int:
    """Wall-clock ceiling for any child process, in seconds.

    Without one, a wedged Maven build, Docker pull, or LLM call blocks its
    batch worker indefinitely.
    """
    return int(os.getenv("COMMAND_TIMEOUT", "3600"))


def subprocess_env() -> dict[str, str]:
    """Environment that can import update_workflow without installing it.

    Child processes run as `python -m update_workflow....`, which needs the
    package on the path. Prepending src/ makes that work from a plain
    checkout; an installed package is already importable, and prepending a
    src/ that does not exist would only be noise.
    """
    env = os.environ.copy()
    if CHECKOUT_ROOT is None:
        return env
    source_root = str(CHECKOUT_ROOT / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{source_root}{os.pathsep}{existing}" if existing else source_root
    return env
