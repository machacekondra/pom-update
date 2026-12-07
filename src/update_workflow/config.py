"""Environment and run-wide configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]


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


def load_config() -> None:
    load_dotenv(ROOT / ".env", override=False)
    os.environ.setdefault("UPDATE_WORKFLOW_JAVA_CLASSPATH", "target/SpoonJapicmpHelper.jar")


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
    checkout as well as from `pip install -e .`.
    """
    env = os.environ.copy()
    source_root = str(ROOT / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{source_root}{os.pathsep}{existing}" if existing else source_root
    return env
