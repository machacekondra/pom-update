"""Environment and run-wide configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


@dataclass(frozen=True)
class PipelineFlags:
    """What a PIPELINE name actually switches on.

    The name used to be decoded by substring checks (`"COT" in name`,
    `"API_DIFF" in name`) scattered across prompt building, repair and batch
    code. Nothing validated it, so a typo like BASLINE_API_DIFF silently ran
    as plain baseline and produced quietly wrong results. Parse it once,
    reject anything unrecognised.
    """

    name: str
    api_diff: bool = False
    chain_of_thought: bool = False
    buggy_line: bool = False
    fix_you: bool = False

    #: Every pipeline the prompt code knows how to build.
    KNOWN = {
        "BASELINE": {},
        "BASELINE_BUGGY": {"buggy_line": True},
        "BASELINE_COT": {"chain_of_thought": True},
        "BASELINE_COT_BUGGY": {"chain_of_thought": True, "buggy_line": True},
        "BASELINE_API_DIFF": {"api_diff": True},
        "BASELINE_API_DIFF_BUGGY": {"api_diff": True, "buggy_line": True},
        "BASELINE_COT_API_DIFF": {"api_diff": True, "chain_of_thought": True},
        "BASELINE_COT_API_DIFF_BUGGY": {
            "api_diff": True, "chain_of_thought": True, "buggy_line": True,
        },
        "FIX_YOU": {"fix_you": True},
    }

    @classmethod
    def parse(cls, name: str) -> PipelineFlags:
        key = (name or "").strip().upper()
        if key not in cls.KNOWN:
            raise ValueError(
                f"Unknown PIPELINE {name!r}. Expected one of: "
                + ", ".join(sorted(cls.KNOWN))
            )
        return cls(name=key, **cls.KNOWN[key])

    @classmethod
    def from_env(cls) -> PipelineFlags:
        return cls.parse(os.getenv("PIPELINE", "BASELINE"))

    #: The flags each name switches on, as a set, for the reverse lookup.
    @classmethod
    def _named(cls, enabled: frozenset[str]) -> str | None:
        return {frozenset(settings): name
                for name, settings in cls.KNOWN.items()}.get(enabled)

    def without_api_diff(self) -> PipelineFlags:
        """The same strategy with the API diff dropped.

        For when the diff was asked for but cannot be produced: a parent or
        BOM bump has no jar whose API could have changed, and a dependency
        bump whose jars will not resolve has nothing to compare. The CLI used
        to print "continuing without API diff" and continue *with* it,
        because the flag was re-read from the environment further down and
        nothing it printed could change that.
        """
        if not self.api_diff:
            return self
        enabled = frozenset(
            flag for flag in ("chain_of_thought", "buggy_line", "fix_you")
            if getattr(self, flag)
        )
        name = self._named(enabled)
        return PipelineFlags(
            name=name or f"{self.name}_WITHOUT_API_DIFF",
            api_diff=False,
            chain_of_thought=self.chain_of_thought,
            buggy_line=self.buggy_line,
            fix_you=self.fix_you,
        )


def flags_for(state: dict[str, Any]) -> PipelineFlags:
    """The pipeline this run resolved to, not whatever the environment says.

    Resolved once, by whoever starts the case, and carried in the state. It
    used to be re-derived with `from_env()` at three separate points -- the
    repair, the CLI and the Spoon bridge -- so a decision made at one of them
    was invisible to the other two, and a runtime downgrade had nowhere to
    live.
    """
    name = state.get("pipelineName")
    return PipelineFlags.parse(name) if name else PipelineFlags.from_env()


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
