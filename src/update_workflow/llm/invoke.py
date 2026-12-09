"""Run the LLM client as a child process."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from ..config import load_config, subprocess_env, working_directory
from ..process import run


def request_model(prompt_path: Path) -> str:
    load_config()
    # Default to *this* interpreter: a bare "python3" is very likely a
    # different environment without the provider SDKs installed.
    python_executable = os.getenv("PYTHON_EXECUTABLE") or sys.executable
    module = os.getenv("LLM_CLIENT_MODULE", "update_workflow.llm.client")
    process = run(
        [python_executable, "-m", module, str(prompt_path)],
        # The client writes its cost file relative to the working directory:
        # the repository root in a checkout, the user's project otherwise.
        cwd=working_directory(),
        check=False,
        env=subprocess_env(),
    )
    if process.returncode != 0:
        raise RuntimeError(f"LLM call failed ({process.returncode}):\n{process.stdout}\n{process.stderr}")
    return process.stdout
