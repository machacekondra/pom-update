"""Single place where this package shells out."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .config import command_timeout

#: How much of a failed command's output goes into the exception message.
#: That message becomes `lastError` on an attempt record and is serialised
#: into the harness's results JSON, so an unbounded Maven or Docker failure
#: used to put megabytes of build log in there, per attempt.
MAX_ERROR_OUTPUT_CHARS = 4_000


def output_tail(output: str, label: str = "") -> str:
    """The end of a stream -- where a failure explains itself.

    Public because `run` is not the only place that puts a child's output in
    an exception: the LLM subprocess, the Spoon helper and the container
    builder each raise their own, and those messages travel the same route
    into `lastError` and the harness's results JSON.
    """
    if not output:
        return ""
    trimmed = output[-MAX_ERROR_OUTPUT_CHARS:]
    elided = len(output) - len(trimmed)
    prefix = f"[{elided} earlier characters omitted]\n" if elided else ""
    heading = f"{label}:\n" if label else ""
    return f"{heading}{prefix}{trimmed}\n"


def run(command: list[str], *, cwd: str | Path | None = None,
         check: bool = True, input_text: str | None = None,
         env: dict[str, str] | None = None,
         timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(
        command,
        cwd=cwd,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        check=False,
        timeout=command_timeout() if timeout is None else timeout,
    )
    if check and process.returncode != 0:
        raise RuntimeError(
            f"Command failed ({process.returncode}): {' '.join(command)}\n"
            f"{output_tail(process.stdout, 'stdout')}"
            f"{output_tail(process.stderr, 'stderr')}".rstrip()
        )
    return process
