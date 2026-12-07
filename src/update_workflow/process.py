"""Single place where this package shells out."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .config import command_timeout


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
            f"{process.stdout}\n{process.stderr}"
        )
    return process
