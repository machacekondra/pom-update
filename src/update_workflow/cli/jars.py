"""Locate both versions of the bumped dependency as local jar files.

The API-diff prompt needs the old and the new jar side by side. The benchmark
pulls them out of its reproduction images; locally they are either already in
~/.m2 or one `mvn dependency:get` away.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..builders import ContainerBuilder
from ..maven import maven_settings_args
from ..process import run
from .detect import DependencyBump

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class JarPair:
    previous: Path
    new: Path


def _local_repository(settings: str | Path | None = None) -> Path:
    """Honour settings.xml rather than assuming ~/.m2/repository."""
    completed = run(
        ["mvn", *maven_settings_args(settings),
         "-q", "help:evaluate", "-Dexpression=settings.localRepository",
         "-DforceStdout", "-B"],
        check=False,
    )
    if completed.returncode == 0:
        candidate = Path(completed.stdout.strip().splitlines()[-1].strip())
        if candidate.is_dir():
            return candidate
    return Path.home() / ".m2" / "repository"


def _jar_path(repository: Path, bump: DependencyBump, version: str) -> Path:
    return repository.joinpath(
        *bump.group_id.split("."),
        bump.artifact_id,
        version,
        f"{bump.artifact_id}-{version}.jar",
    )


def resolve_jars(bump: DependencyBump, destination: Path,
                 settings: str | Path | None = None, *,
                 container: ContainerBuilder | None = None,
                 project: Path | None = None) -> JarPair | None:
    """Return both jars, fetching anything missing. None if either is absent.

    A missing jar is not fatal: the caller falls back to a prompt without API
    diff information rather than failing the repair outright.
    """
    repository = container.repository(project) if container and project else _local_repository(settings)
    resolved: dict[str, Path] = {}
    for version in (bump.previous_version, bump.new_version):
        jar = _jar_path(repository, bump, version)
        if not jar.is_file():
            arguments = ["-q", "-B", "dependency:get",
                         f"-Dartifact={bump.group_id}:{bump.artifact_id}:{version}:jar"]
            if container and project:
                try:
                    container.run_maven(project, arguments)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    LOG.debug("Could not resolve %s in the Maven container", jar.name, exc_info=True)
                    return None
            else:
                run(["mvn", *maven_settings_args(settings), *arguments], check=False)
        if not jar.is_file():
            return None
        resolved[version] = jar

    # The Spoon helper expects both jars beside the project, named
    # <artifactId>-<version>.jar.
    destination.mkdir(parents=True, exist_ok=True)
    staged: dict[str, Path] = {}
    for version, jar in resolved.items():
        target = destination / f"{bump.artifact_id}-{version}.jar"
        if not target.exists():
            target.write_bytes(jar.read_bytes())
        staged[version] = target

    return JarPair(
        previous=staged[bump.previous_version],
        new=staged[bump.new_version],
    )
