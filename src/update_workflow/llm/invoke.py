"""Run the LLM client as a child process."""

from __future__ import annotations

import os
from pathlib import Path

from ..config import ROOT, load_config, subprocess_env
from ..process import run


def request_model(prompt_path: Path) -> str:
    load_config()
    python_executable = os.getenv("PYTHON_EXECUTABLE", "python3")
    module = os.getenv("LLM_CLIENT_MODULE", "update_workflow.llm.client")
    process = run(
        [python_executable, "-m", module, str(prompt_path)],
        cwd=ROOT,
        check=False,
        env=subprocess_env(),
    )
    if process.returncode != 0:
        raise RuntimeError(f"LLM call failed ({process.returncode}):\n{process.stdout}\n{process.stderr}")
    return process.stdout
