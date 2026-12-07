"""Work out which dependency was bumped, from the repository itself.

A developer hits this after a bump broke their build, so the information is
already in the working tree or the last commit -- no benchmark record needed.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from pathlib import Path

from ..process import run

POM_NAMESPACE = "http://maven.apache.org/POM/4.0.0"
# "-<version>1.2</version>" / "+<version>2.0</version>" in a unified diff.
VERSION_LINE = re.compile(r"^([+-])\s*<version>([^<]+)</version>", re.M)


@dataclass(frozen=True)
class DependencyBump:
    group_id: str
    artifact_id: str
    previous_version: str
    new_version: str

    @property
    def coordinate(self) -> str:
        return f"{self.group_id}:{self.artifact_id}"

    def __str__(self) -> str:
        return f"{self.coordinate} {self.previous_version} -> {self.new_version}"


def _pom_dependencies(pom_text: str) -> dict[str, tuple[str, str]]:
    """Map artifactId -> (groupId, version) for every declared dependency."""
    try:
        root = ElementTree.fromstring(pom_text)
    except ElementTree.ParseError:
        return {}

    def tag(element: ElementTree.Element) -> str:
        return element.tag.rsplit("}", 1)[-1]

    found: dict[str, tuple[str, str]] = {}
    for element in root.iter():
        if tag(element) != "dependency":
            continue
        fields = {tag(child): (child.text or "").strip() for child in element}
        artifact = fields.get("artifactId")
        version = fields.get("version")
        if artifact and version:
            found[artifact] = (fields.get("groupId", ""), version)
    return found


def detect_bump(project: Path, base_ref: str = "HEAD") -> DependencyBump | None:
    """Compare the working-tree pom.xml against `base_ref`.

    Returns None when the POM is unchanged or no single version moved, which
    is the caller's cue to ask for explicit coordinates.
    """
    pom = project / "pom.xml"
    if not pom.is_file():
        return None

    previous = run(
        ["git", "-C", str(project), "show", f"{base_ref}:pom.xml"], check=False
    )
    if previous.returncode != 0:
        return None

    before = _pom_dependencies(previous.stdout)
    after = _pom_dependencies(pom.read_text(encoding="utf-8", errors="replace"))

    changed = [
        DependencyBump(
            group_id=after[artifact][0] or before[artifact][0],
            artifact_id=artifact,
            previous_version=before[artifact][1],
            new_version=after[artifact][1],
        )
        for artifact in after
        if artifact in before and before[artifact][1] != after[artifact][1]
    ]
    # Exactly one moved is the common Dependabot/Renovate shape. With several,
    # the caller should ask rather than guess which one broke the build.
    return changed[0] if len(changed) == 1 else None
