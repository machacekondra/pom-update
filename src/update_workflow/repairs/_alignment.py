"""Resolve Maven-confirmed companion conflicts before asking for edits."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any
from xml.dom import Node, minidom
from xml.parsers import expat

from ..builders import ContainerBuilder, builder_for
from ..git import commit_changes, new_branch
from ..maven import classify_log, maven_companion_conflicts
from ._pom_xml import child as _child, children as _children, element_ranges

LOG = logging.getLogger(__name__)
LITERAL_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


def _text(node: minidom.Element | None) -> str:
    if node is None or len(node.childNodes) != 1 or node.firstChild.nodeType != Node.TEXT_NODE:
        return ""
    return node.firstChild.data.strip()


def _element(parent: minidom.Element, name: str, value: str | None = None) -> minidom.Element:
    qualified = f"{parent.prefix}:{name}" if parent.prefix else name
    document = parent.ownerDocument
    child = document.createElementNS(parent.namespaceURI, qualified)
    if value is not None:
        child.appendChild(document.createTextNode(value))
    return child


def _append(parent: minidom.Element, child: minidom.Element, indent: str, depth: int) -> None:
    document = parent.ownerDocument
    closing_space = parent.lastChild
    leading_space = document.createTextNode("\n" + indent * (depth + 1))
    if (closing_space is not None and closing_space.nodeType == Node.TEXT_NODE
            and not closing_space.data.strip()):
        parent.insertBefore(leading_space, closing_space)
        parent.insertBefore(child, closing_space)
    else:
        parent.appendChild(leading_space)
        parent.appendChild(child)
        parent.appendChild(document.createTextNode("\n" + indent * depth))


def _dependency_nodes(container: minidom.Element | None) -> dict[tuple[str, str], list[minidom.Element]]:
    nodes: dict[tuple[str, str], list[minidom.Element]] = {}
    for dep in _children(container, "dependency"):
        key = _text(_child(dep, "groupId")), _text(_child(dep, "artifactId"))
        nodes.setdefault(key, []).append(dep)
    return nodes


def align_pom(text: str, upgraded: tuple[str, str],
              conflicts: dict[tuple[str, str], tuple[str, str]]) -> tuple[str, list[str]]:
    """Align exact versions from Maven's tree, preserving the rest of the POM."""
    try:
        document = minidom.parseString(text)
    except expat.ExpatError:
        return text, []
    root = document.documentElement
    if document.doctype is not None or root.localName != "project":
        return text, []
    source = text.encode("utf-8")
    ranges = element_ranges(source, document)
    match = re.search(r"\n([ \t]+)<(?:\w+:)?(?:modelVersion|parent|groupId)\b", text)
    indent = match[1] if match else "    "
    direct = _child(root, "dependencies")
    management = _child(root, "dependencyManagement")
    original_management = management
    managed = _child(management, "dependencies")
    direct_nodes = _dependency_nodes(direct)
    managed_nodes = _dependency_nodes(managed)
    changes: list[str] = []
    edits: list[tuple[int, int, str]] = []
    management_changed = False

    for key, (selected, required) in conflicts.items():
        if key == upgraded or not LITERAL_VERSION.fullmatch(required):
            continue
        declarations = direct_nodes.get(key) or managed_nodes.get(key)
        if declarations:
            if len(declarations) != 1:
                continue
            version = _child(declarations[0], "version")
            if (version is None or _text(version) != selected
                    or _text(_child(declarations[0], "scope")) == "import"):
                continue
            version.firstChild.data = version.firstChild.data.replace(selected, required, 1)
            if key in direct_nodes:
                begin, end = ranges[version]
                edits.append((begin, end, version.toxml()))
            else:
                management_changed = True
        else:
            # Managing a transitive artifact automatically is limited to
            # libraries in the same group as the requested upgrade.
            if key[0] != upgraded[0]:
                continue
            if management is None:
                management = _element(root, "dependencyManagement")
            if managed is None:
                managed = _element(management, "dependencies")
                _append(management, managed, indent, 1)
            dep = _element(managed, "dependency")
            for name, value in zip(("groupId", "artifactId", "version"), (*key, required)):
                _append(dep, _element(dep, name, value), indent, 3)
            _append(managed, dep, indent, 2)
            management_changed = True
        changes.append(f"{key[0]}:{key[1]} {selected} -> {required}")

    if management_changed and management is not None:
        if original_management is not None:
            begin, end = ranges[original_management]
            edits.append((begin, end, management.toxml()))
        elif direct is not None:
            begin, _ = ranges[direct]
            edits.append((begin, begin, management.toxml() + "\n\n" + indent))
        else:
            begin, end = ranges[root]
            closing = source.rfind(f"</{root.tagName}".encode(), begin, end)
            if closing < 0:
                return text, []
            edits.append((closing, closing, "\n" + indent + management.toxml() + "\n"))
    for begin, end, replacement in sorted(edits, reverse=True):
        source = source[:begin] + replacement.encode("utf-8") + source[end:]
    return source.decode("utf-8"), changes


def repair_local_alignment(state: dict[str, Any]) -> dict[str, Any] | None:
    """Apply the Maven-backed alignment as one repair attempt, when available."""
    if state.get("buildMode") not in {"local", "container"}:
        return None
    dependency = state.get("breakingUpdate", {}).get("updatedDependency", {})
    group = dependency.get("dependencyGroupID")
    artifact = dependency.get("dependencyArtifactID")
    version = dependency.get("newVersion")
    if not all((group, artifact, version)):
        return None
    project = Path(state["pipeline"]["clientFolder"])
    pom = project / "pom.xml"
    if not pom.is_file() or pom.is_symlink():
        return None
    try:
        original = pom.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        LOG.debug("Could not read %s for dependency alignment", pom, exc_info=True)
        return None

    LOG.info("Checking Maven's dependency tree for companion version conflicts")
    builder = builder_for(state)
    conflicts = maven_companion_conflicts(
        project, (group, artifact, version),
        maven=state.get("mavenExecutable", "mvn"),
        settings=state.get("mavenSettings"),
        run_maven=builder.run_maven if isinstance(builder, ContainerBuilder) else None,
    )
    if not conflicts:
        return None
    updated, changes = align_pom(original, (group, artifact), conflicts)
    if not changes:
        LOG.info("No confirmed companion versions can be aligned in the root POM")
        return None

    patch_folder = Path(state["patchFolder"])
    new_branch(project, f"repair_dependency_alignment_{patch_folder.name}")
    for change in changes:
        LOG.info("Aligning Maven companion dependency %s", change)
    pom.write_text(updated, encoding="utf-8")
    commit_changes(project, "Align Maven companion dependencies")
    built = builder.build(project, patch_folder / "output.log")
    delta: dict[str, Any] = {
        "failureCategory": classify_log(built.log_path),
        "logFilePath": str(built.log_path),
        # Let the next source repair create its own branch from the alignment.
        "previousFailureCategory": None,
    }
    if state.get("captureAttemptDetails"):
        delta["repairNotes"] = [
            f"Maven selected incompatible companion versions for {group}:{artifact} {version}. "
            f"The POM requests the versions required by the updated dependency ({', '.join(changes)})."
        ]
    return delta
