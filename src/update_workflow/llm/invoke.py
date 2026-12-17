"""Run the LLM client as a child process."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from time import monotonic

from . import RESULT_PREFIX
from ..config import load_config, subprocess_env, working_directory
from ..process import output_tail, run

LOG = logging.getLogger(__name__)


def request_model(prompt_path: Path) -> str:
    load_config()
    # Default to *this* interpreter: a bare "python3" may not have the
    # project's LiteLLM dependency installed.
    python_executable = os.getenv("PYTHON_EXECUTABLE") or sys.executable
    module = os.getenv("LLM_CLIENT_MODULE", "update_workflow.llm.client")
    LOG.info("Requesting model response from %s (%s)",
             os.getenv("LLM") or "configured model", prompt_path.name)
    started = monotonic()
    process = run(
        [python_executable, "-m", module, str(prompt_path)],
        # The client writes its cost file relative to the working directory:
        # the repository root in a checkout, the user's project otherwise.
        cwd=working_directory(),
        check=False,
        env=subprocess_env(),
    )
    if process.returncode != 0:
        raise RuntimeError(
            f"LLM call failed ({process.returncode}):\n"
            f"{output_tail(process.stdout, 'stdout')}"
            f"{output_tail(process.stderr, 'stderr')}".rstrip()
        )
    LOG.info("Received model response in %.1fs", monotonic() - started)
    for line in reversed(process.stdout.splitlines()):
        if line.startswith(RESULT_PREFIX):
            try:
                return json.loads(line[len(RESULT_PREFIX):])
            except json.JSONDecodeError as error:
                # A line cut short -- the client killed mid-print, say.
                raise RuntimeError(
                    f"The model client wrote an unreadable {RESULT_PREFIX} line: {error}"
                ) from error
    # A custom LLM_CLIENT_MODULE is free to just print the reply, so an
    # unframed stdout is not an error -- only our own client is expected to
    # frame it, and only our own client shares a process with libraries that
    # might print.
    LOG.debug("No %s line from %s; using its stdout as the reply", RESULT_PREFIX, module)
    return process.stdout
