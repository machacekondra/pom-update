"""-Werror repair: relax the compiler settings, then rebuild."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from ..docker import ensure_image, reproduce
from ..git import commit_changes, new_branch
from ..maven import classify_log
from ._common import DOCKER_BUILD_RETRIES, prepare


def _replace_werror_java_version(project: Path) -> None:
    pom = project / "pom.xml"
    if not pom.is_file():
        return
    import xml.etree.ElementTree as ET

    backup = pom.with_name("pom_backup.xml")
    shutil.copyfile(pom, backup)
    tree = ET.parse(pom)
    root = tree.getroot()
    wanted = {
        "maven.compiler.source": "17",
        "maven.compiler.target": "17",
        "maven.compiler.failOnWarning": "false",
        "failOnWarning": "false",
    }
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag in wanted:
            element.text = wanted.pop(tag)
    tree.write(pom, encoding="utf-8", xml_declaration=True)


def repair_werror(state: dict[str, Any]) -> dict[str, Any]:
    """Relax -Werror / -source settings in the POM, then rebuild."""
    prepare(state)
    project = Path(state["pipeline"]["clientFolder"])
    log_path = Path(state["logFilePath"])
    previous = state.get("previousFailureCategory")
    if previous != "WERROR_FAILURE":
        new_branch(project, "repair_werror")
    ensure_image(state["dockerImage"])
    log_content = log_path.read_text(encoding="utf-8", errors="replace")
    if "system modules path not set in conjunction with -source 11" in log_content:
        _replace_werror_java_version(project)
    new_log_path = log_path.parent / "output.log"
    reproduce(state["dockerImage"], project, new_log_path, DOCKER_BUILD_RETRIES)
    commit_changes(project, "Werror incompatibility repair")
    return {
        "failureCategory": classify_log(new_log_path),
        "previousFailureCategory": "WERROR_FAILURE",
        "logFilePath": str(new_log_path),
    }
