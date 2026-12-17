"""Work out which dependency was bumped, from the repository itself.

A developer hits this after a bump broke their build, so the information is
already in the working tree or the last commit -- no benchmark record needed.

Versions are rarely written literally. Real POMs keep them in `<properties>`,
inherit them from a parent, or let a BOM manage them, so reading `<version>`
off the raw XML finds nothing at all for most projects: a Dependabot commit
that moves `<jackson.version>` looks like no change whatsoever, and a
dependency managed by `spring-boot-dependencies` has no `<version>` element
to read in the first place.

This resolves what Maven would resolve, short of invoking it: a module's own
properties, the local parent chain, `<dependencyManagement>`, and every
module of a multi-module build. What it deliberately does not do is fetch
remote artifacts -- so when the versions live in a remote parent or an
imported BOM, the bump is reported as the move of that parent or BOM, which
is both honest and the thing the model needs to know anyway.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Protocol

from ..process import run

ROOT_POM = "pom.xml"
PROPERTY_PATTERN = re.compile(r"\$\{([^}]+)\}")
#: Properties can reference properties. Stop rather than spin on a cycle.
MAX_PROPERTY_DEPTH = 10


@dataclass(frozen=True)
class DependencyBump:
    group_id: str
    artifact_id: str
    previous_version: str
    new_version: str
    #: What moved: a plain `dependency`, an imported `bom`, or the `parent`.
    #: The latter two carry the versions of everything they manage, so they
    #: are the bump even though no `<dependency>` element changed.
    kind: str = "dependency"
    #: Sibling coordinates that moved by the same amount, which is what one
    #: property or one BOM bump looks like from the outside.
    also: tuple[str, ...] = ()

    @property
    def coordinate(self) -> str:
        return f"{self.group_id}:{self.artifact_id}"

    def __str__(self) -> str:
        text = f"{self.coordinate} {self.previous_version} -> {self.new_version}"
        if self.kind != "dependency":
            text += f" ({self.kind})"
        if self.also:
            text += f" (+{len(self.also)} more moved with it)"
        return text


class PomSource(Protocol):
    """Somewhere POM files can be read from, by project-relative path."""

    def read(self, relative: str) -> str | None: ...


@dataclass(frozen=True)
class WorkingTree:
    project: Path

    def read(self, relative: str) -> str | None:
        path = self.project / relative
        try:
            return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
        except OSError:
            return None


@dataclass(frozen=True)
class GitRef:
    project: Path
    ref: str

    def read(self, relative: str) -> str | None:
        shown = run(
            ["git", "-C", str(self.project), "show", f"{self.ref}:{relative}"],
            check=False,
        )
        return shown.stdout if shown.returncode == 0 else None


@dataclass(frozen=True)
class Declared:
    group_id: str
    artifact_id: str
    version: str | None
    scope: str
    type: str


@dataclass(frozen=True)
class Pom:
    group_id: str
    artifact_id: str
    version: str
    parent: tuple[str, str, str] | None
    parent_path: str
    properties: dict[str, str]
    dependencies: tuple[Declared, ...]
    managed: tuple[Declared, ...]
    modules: tuple[str, ...]
    compiler: dict[str, str]


@dataclass(frozen=True)
class ResolvedProject:
    """Every version this project pins, by where the pin lives."""

    dependencies: dict[tuple[str, str], str]
    boms: dict[tuple[str, str], str]
    parents: dict[tuple[str, str], str]


def _tag(element: ElementTree.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _find(parent: ElementTree.Element | None, name: str) -> ElementTree.Element | None:
    return next((child for child in parent if _tag(child) == name), None) if parent is not None else None


def _find_all(parent: ElementTree.Element | None, name: str) -> list[ElementTree.Element]:
    return [child for child in parent if _tag(child) == name] if parent is not None else []


def _text(parent: ElementTree.Element | None, name: str) -> str:
    child = _find(parent, name)
    return (child.text or "").strip() if child is not None else ""


def _declared(container: ElementTree.Element | None) -> list[Declared]:
    found = []
    for dependency in _find_all(container, "dependency"):
        artifact = _text(dependency, "artifactId")
        if not artifact:
            continue
        found.append(Declared(
            group_id=_text(dependency, "groupId"),
            artifact_id=artifact,
            version=_text(dependency, "version") or None,
            scope=_text(dependency, "scope"),
            type=_text(dependency, "type"),
        ))
    return found


def _compiler_settings(root: ElementTree.Element) -> dict[str, str]:
    build = _find(root, "build")
    compiler: dict[str, str] = {}
    for owner in (_find(build, "pluginManagement"), build):
        for plugin in _find_all(_find(owner, "plugins"), "plugin"):
            if _text(plugin, "artifactId") == "maven-compiler-plugin":
                configuration = _find(plugin, "configuration")
                for name in ("release", "target", "source"):
                    if value := _text(configuration, name):
                        compiler[name] = value
    return compiler


def parse_pom(text: str) -> Pom | None:
    """Structural parse of one POM. None when it is not usable XML.

    Structural rather than a walk over every `<dependency>` in the document:
    the old version picked up `<dependencyManagement>` entries and plugin
    dependencies as if they were project dependencies.
    """
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return None

    parent = None
    parent_path = "../pom.xml"
    parent_element = _find(root, "parent")
    if parent_element is not None:
        parent = (
            _text(parent_element, "groupId"),
            _text(parent_element, "artifactId"),
            _text(parent_element, "version"),
        )
        parent_path = _text(parent_element, "relativePath") or "../pom.xml"

    # An Element is falsy when it has no children, so this needs an explicit
    # None check rather than `or []`.
    property_element = _find(root, "properties")
    properties = {
        _tag(child): (child.text or "").strip()
        for child in (property_element if property_element is not None else [])
    }

    dependencies = _declared(_find(root, "dependencies"))
    management = _find(root, "dependencyManagement")
    managed = _declared(_find(management, "dependencies") if management is not None else None)

    # Profile dependencies count. A bump inside a profile is still a bump, and
    # being over-inclusive degrades to "several moved, ask me explicitly",
    # which is a better failure than silently seeing nothing.
    for profile in _find_all(_find(root, "profiles"), "profile"):
        dependencies += _declared(_find(profile, "dependencies"))
        profile_managed = _find(profile, "dependencyManagement")
        if profile_managed is not None:
            managed += _declared(_find(profile_managed, "dependencies"))

    return Pom(
        group_id=_text(root, "groupId") or (parent[0] if parent else ""),
        artifact_id=_text(root, "artifactId"),
        version=_text(root, "version") or (parent[2] if parent else ""),
        parent=parent,
        parent_path=parent_path,
        properties=properties,
        dependencies=tuple(dependencies),
        managed=tuple(managed),
        compiler=_compiler_settings(root),
        modules=tuple(
            module for module in
            ((element.text or "").strip() for element in _find_all(_find(root, "modules"), "module"))
            if module
        ),
    )


def _normalise(relative: str) -> str:
    return PurePosixPath(os.path.normpath(relative.replace("\\", "/"))).as_posix()


def _pom_at(relative: str) -> str:
    """`relativePath` may name either the file or the directory holding it."""
    return relative if relative.endswith(".xml") else _normalise(f"{relative}/{ROOT_POM}")


def _resolve(value: str | None, properties: dict[str, str], depth: int = 0) -> str | None:
    """Substitute `${...}` until it stops changing, or we give up."""
    if value is None or "${" not in value or depth >= MAX_PROPERTY_DEPTH:
        return value
    replaced = PROPERTY_PATTERN.sub(
        lambda match: properties.get(match.group(1), match.group(0)), value
    )
    return value if replaced == value else _resolve(replaced, properties, depth + 1)


def _ancestry(source: PomSource, relative: str) -> tuple[list[Pom], tuple[str, str, str] | None]:
    """The POM and its in-project ancestors, plus any parent we cannot read.

    A parent outside the project -- `spring-boot-starter-parent`, a corporate
    BOM parent -- is where the versions actually live, so it is reported
    rather than ignored.
    """
    chain: list[Pom] = []
    external: tuple[str, str, str] | None = None
    seen: set[str] = set()
    current: str | None = relative

    while current and current not in seen:
        seen.add(current)
        text = source.read(current)
        if text is None:
            break
        pom = parse_pom(text)
        if pom is None:
            break
        chain.append(pom)
        if pom.parent is None:
            break
        candidate = _pom_at(_normalise(str(PurePosixPath(current).parent / pom.parent_path)))
        if candidate.startswith("..") or source.read(candidate) is None:
            external = pom.parent
            break
        current = candidate
    return chain, external


def _module_poms(source: PomSource) -> list[str]:
    """Every module POM, breadth first from the root."""
    found: list[str] = []
    seen: set[str] = set()
    queue = [ROOT_POM]
    while queue:
        relative = queue.pop(0)
        if relative in seen or relative.startswith(".."):
            continue
        seen.add(relative)
        text = source.read(relative)
        if text is None:
            continue
        pom = parse_pom(text)
        if pom is None:
            continue
        found.append(relative)
        base = PurePosixPath(relative).parent
        queue.extend(_pom_at(_normalise(str(base / module))) for module in pom.modules)
    return found


def _effective_properties(chain: list[Pom]) -> dict[str, str]:
    properties: dict[str, str] = {}
    for ancestor in reversed(chain):  # furthest ancestor first; the child wins
        properties.update(ancestor.properties)
    pom = chain[0]
    properties |= {
        "project.version": pom.version, "pom.version": pom.version, "version": pom.version,
        "project.groupId": pom.group_id, "pom.groupId": pom.group_id,
        "project.artifactId": pom.artifact_id, "pom.artifactId": pom.artifact_id,
    }
    return properties


def resolve_project(source: PomSource) -> ResolvedProject | None:
    """Every pinned version in the project, or None if there is no POM."""
    poms = _module_poms(source)
    if not poms:
        return None

    dependencies: dict[tuple[str, str], str] = {}
    boms: dict[tuple[str, str], str] = {}
    parents: dict[tuple[str, str], str] = {}

    for relative in poms:
        chain, external = _ancestry(source, relative)
        if not chain:
            continue
        properties = _effective_properties(chain)

        def key(declared: Declared) -> tuple[str, str]:
            return (
                _resolve(declared.group_id, properties) or "",
                _resolve(declared.artifact_id, properties) or "",
            )

        managed: dict[tuple[str, str], Declared] = {}
        for ancestor in reversed(chain):
            for entry in ancestor.managed:
                managed[key(entry)] = entry
                version = _resolve(entry.version, properties)
                if entry.scope == "import" and entry.type == "pom" and version and "${" not in version:
                    boms[key(entry)] = version

        for ancestor in chain:
            for entry in ancestor.dependencies:
                coordinate = key(entry)
                version = _resolve(entry.version, properties)
                if version is None:
                    inherited = managed.get(coordinate)
                    version = _resolve(inherited.version, properties) if inherited else None
                # An unresolved ${...} comes from a remote parent we did not
                # fetch. Comparing it to itself would only ever say "no
                # change", so leave it out and let the parent carry the signal.
                if version and "${" not in version:
                    dependencies[coordinate] = version

        if external:
            version = _resolve(external[2], properties)
            if version and "${" not in version:
                parents[(external[0], external[1])] = version

    return ResolvedProject(dependencies=dependencies, boms=boms, parents=parents)


def _changes(before: dict[tuple[str, str], str], after: dict[tuple[str, str], str],
             kind: str) -> list[DependencyBump]:
    return [
        DependencyBump(
            group_id=coordinate[0],
            artifact_id=coordinate[1],
            previous_version=before[coordinate],
            new_version=version,
            kind=kind,
        )
        for coordinate, version in after.items()
        if coordinate in before and before[coordinate] != version
    ]


def _single(changes: list[DependencyBump]) -> DependencyBump | None:
    """One bump, or None when the change is genuinely ambiguous.

    Several artifacts moving by the *same* amount is one property or one BOM
    being bumped, not several independent updates, so it is reported as a
    single bump with the others named alongside.
    """
    if not changes:
        return None
    if len(changes) == 1:
        return changes[0]
    if len({(change.previous_version, change.new_version) for change in changes}) != 1:
        return None
    ordered = sorted(changes, key=lambda change: (change.group_id, change.artifact_id))
    return replace(ordered[0], also=tuple(change.coordinate for change in ordered[1:]))


def detect_bump(project: Path, base_ref: str = "HEAD") -> DependencyBump | None:
    """Compare the working tree against `base_ref`.

    Returns None when nothing moved or several unrelated things did, which is
    the caller's cue to ask for explicit coordinates.
    """
    if not (project / ROOT_POM).is_file():
        return None

    before = resolve_project(GitRef(project, base_ref))
    after = resolve_project(WorkingTree(project))
    if before is None or after is None:
        return None

    # Most specific wins. A changed dependency says exactly what moved; a BOM
    # or parent only says where to look, so they are the fallback.
    for kind, old, new in (
        ("dependency", before.dependencies, after.dependencies),
        ("bom", before.boms, after.boms),
        ("parent", before.parents, after.parents),
    ):
        bump = _single(_changes(old, new, kind))
        if bump is not None:
            return bump
    return None
