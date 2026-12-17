"""Bridge to the Java Spoon/japicmp helper.

The helper is a separate process: a JSON request on stdin, a single
prefixed result line on stdout.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from .config import working_directory
from .maven import parse_maven_errors
from .process import output_tail, run

LOG = logging.getLogger(__name__)


def extract_spoon_japicmp(state: dict[str, Any]) -> dict[str, Any]:
    classpath = os.environ.get("UPDATE_WORKFLOW_JAVA_CLASSPATH")
    if not classpath:
        raise RuntimeError(
            "API-diff repair needs UPDATE_WORKFLOW_JAVA_CLASSPATH for the Spoon/japicmp helper. "
            "Run through the Java launcher or set the helper classpath."
        )
    update = state["breakingUpdate"]
    dependency = update["updatedDependency"]
    project = Path(state["pipeline"]["clientFolder"])
    parent = project.parent
    log_file_path = state["logFilePath"]
    request = {
        "clientFolder": str(project),
        "logFilePath": log_file_path,
        "oldJarPath": str(parent / f"{dependency['dependencyArtifactID']}-{dependency['previousVersion']}.jar"),
        "newJarPath": str(parent / f"{dependency['dependencyArtifactID']}-{dependency['newVersion']}.jar"),
        "errors": parse_maven_errors(Path(log_file_path)),
    }
    process = run(
        ["java", "-cp", classpath, "io.github.projectlightpath.SpoonJapicmpHelper"],
        cwd=working_directory(),
        input_text=json.dumps(request),
        check=False,
    )
    if process.returncode != 0:
        raise RuntimeError(
            f"Spoon/japicmp helper failed ({process.returncode}):\n"
            f"{output_tail(process.stdout, 'stdout')}"
            f"{output_tail(process.stderr, 'stderr')}".rstrip()
        )
    if LOG.isEnabledFor(logging.DEBUG):
        for stream, output in (("stderr", process.stderr), ("stdout", process.stdout)):
            for line in output.splitlines():
                LOG.debug("Spoon/japicmp %s | %s", stream, line)

    prefix = "UPDATE_WORKFLOW_SPOON_RESULT="
    for line in reversed(process.stdout.splitlines()):
        if line.startswith(prefix):
            return json.loads(line[len(prefix):])
    raise RuntimeError(
        "Spoon/japicmp helper returned no result:\n"
        f"{output_tail(process.stdout, 'stdout')}"
        f"{output_tail(process.stderr, 'stderr')}".rstrip()
    )
