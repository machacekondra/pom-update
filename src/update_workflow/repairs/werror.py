"""-Werror repair: relax the compiler settings, then rebuild."""

from __future__ import annotations

import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any

from ..builders import builder_for
from ..git import commit_changes, new_branch
from ..maven import classify_log
from ._common import prepare


#: POM settings this repair relaxes, and what it relaxes them to.
RELAXED_SETTINGS = {
    "maven.compiler.source": "17",
    "maven.compiler.target": "17",
    "maven.compiler.failOnWarning": "false",
    "failOnWarning": "false",
}

POM_NAMESPACE = "http://maven.apache.org/POM/4.0.0"


def _replace_werror_java_version(project: Path) -> list[str]:
    """Relax the compiler settings in the POM and return the changed settings.

    The original is recoverable from Git -- `new_branch` commits before any
    repair touches the tree -- so this leaves no `pom_backup.xml` behind for
    the next build to trip over or the next commit to pick up.
    """
    pom = project / "pom.xml"
    if not pom.is_file():
        return []

    # Keep comments, and keep the POM namespace unprefixed. The default
    # parser drops every comment and rewrites `<project>` as `<ns0:project>`,
    # which turns a four-value edit into a diff across the whole file.
    ElementTree.register_namespace("", POM_NAMESPACE)
    parser = ElementTree.XMLParser(
        target=ElementTree.TreeBuilder(insert_comments=True)
    )
    try:
        tree = ElementTree.parse(pom, parser)
    except ElementTree.ParseError:
        return []
    changed: set[str] = set()
    for element in tree.getroot().iter():
        if not isinstance(element.tag, str):
            continue  # a comment or processing instruction
        # Every occurrence, not just the first: a multi-module POM can set
        # the same property in a profile as well as at the top level.
        name = element.tag.rsplit("}", 1)[-1]
        value = RELAXED_SETTINGS.get(name)
        if value is not None and element.text != value:
            element.text = value
            changed.add(f"{name}={value}")
    tree.write(pom, encoding="utf-8", xml_declaration=True)
    return sorted(changed)


def repair_werror(state: dict[str, Any]) -> dict[str, Any]:
    """Relax -Werror / -source settings in the POM, then rebuild."""
    prepare(state)
    project = Path(state["pipeline"]["clientFolder"])
    log_path = Path(state["logFilePath"])
    previous = state.get("previousFailureCategory")
    if previous != "WERROR_FAILURE":
        new_branch(project, "repair_werror")
    log_content = log_path.read_text(encoding="utf-8", errors="replace")
    changed = []
    if "system modules path not set in conjunction with -source 11" in log_content:
        changed = _replace_werror_java_version(project)
    # Into this attempt's patch folder, like every other repair. Writing
    # `output.log` beside the *input* log meant a second consecutive werror
    # attempt resolved to the same path and overwrote the evidence of the
    # first, and left the folder the attempt report points at empty.
    new_log_path = Path(state["patchFolder"]) / "output.log"
    built = builder_for(state).build(project, new_log_path)
    commit_changes(project, "Werror incompatibility repair")
    delta: dict[str, Any] = {
        "failureCategory": classify_log(new_log_path),
        "previousFailureCategory": "WERROR_FAILURE",
        "logFilePath": str(new_log_path),
    }
    # Carry the rebuilt image forward, as the other repairs do. Discarding
    # it left the state pointing at the pre-repair image while the image
    # holding the relaxed POM was orphaned on the host.
    if built.docker_image:
        delta["dockerImage"] = built.docker_image
    if changed and state.get("captureAttemptDetails"):
        delta["repairNotes"] = [
            "Maven failed on a compiler warning about the Java 11 source level. "
            f"The POM adjusts these compiler settings ({', '.join(changed)})."
        ]
    return delta
