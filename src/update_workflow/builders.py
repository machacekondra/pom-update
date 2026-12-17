"""How a project gets built and where its Maven log comes from.

The benchmark runs each case inside a prebuilt Docker image, so a build means
"copy the patched sources into the image, commit it, run a container". A
developer running the CLI can use host Maven or mount the sandbox into a
Maven image with Podman or Docker.

Both are the same step as far as the repair logic is concerned: apply the
patch, build, hand back a log. This is that seam.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any, Protocol
from uuid import uuid4

from .config import command_timeout
from .docker import commit_project_to_image, ensure_image, reproduce
from .jvm_locale import jvm_locale_options
from .maven import maven_settings_args
from .process import output_tail, run

LOG = logging.getLogger(__name__)
MAVEN_BUILD_ARGS = ["test", "-Dcheckstyle.skip=true", "-Dpmd.skip=true", "-B"]
CONTAINER_PROJECT = "/project"
CONTAINER_CACHE = "/maven-cache"
CONTAINER_SETTINGS = "/tmp/update-workflow-settings.xml"

# Retries for the build container, not repair attempts. These are two
# different things; passing MAX_ATTEMPT here used to conflate them.
DOCKER_BUILD_RETRIES = 2


@dataclass(frozen=True)
class BuildResult:
    """Where the log landed, and the image to carry forward if there is one."""

    log_path: Path
    docker_image: str | None = None


class Builder(Protocol):
    def build(self, project: Path, log_path: Path) -> BuildResult: ...


@dataclass(frozen=True)
class DockerBuilder:
    """Build inside the benchmark's reproduction image."""

    image: str
    test_locale: str | None = None

    def build(self, project: Path, log_path: Path) -> BuildResult:
        LOG.info("Preparing Docker image for Maven rebuild")
        ensure_image(self.image)
        updated = commit_project_to_image(self.image, project) or self.image
        LOG.info("Running Maven tests in Docker")
        started = monotonic()
        reproduce(updated, project, log_path, DOCKER_BUILD_RETRIES, test_locale=self.test_locale)
        LOG.info("Maven rebuild finished in %.1fs", monotonic() - started)
        LOG.debug("Saved Maven log to %s", log_path)
        return BuildResult(log_path=log_path, docker_image=updated)


@dataclass(frozen=True)
class LocalBuilder:
    """Build in place with the developer's own Maven.

    No image juggling: the sources on disk are already what we want compiled.
    """

    maven: str = "mvn"
    #: `mvn --settings` file, for a mirror, proxy or private repository.
    settings: str | None = None
    test_locale: str | None = None

    def build(self, project: Path, log_path: Path) -> BuildResult:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = None
        if self.test_locale:
            env = os.environ.copy()
            existing = env.get("JAVA_TOOL_OPTIONS", "")
            options = jvm_locale_options(self.test_locale)
            env["JAVA_TOOL_OPTIONS"] = f"{existing} {options}".strip()
        completed = run(
            [self.maven, *maven_settings_args(self.settings), *MAVEN_BUILD_ARGS],
            cwd=project,
            env=env,
            check=False,
            timeout=command_timeout(),
        )
        # Maven reports failures through the log, not just the exit code, and
        # the classifier reads the log either way.
        log_path.write_text(completed.stdout + completed.stderr, encoding="utf-8")
        return BuildResult(log_path=log_path)


@dataclass(frozen=True)
class ContainerBuilder:
    """Run Maven from an explicit image against the CLI sandbox."""

    engine: str
    image: str
    settings: str | None = None
    test_locale: str | None = None

    def repository(self, project: Path) -> Path:
        return project.parent / "maven-cache" / "repository"

    def command(self, project: Path, arguments: list[str], *,
                cache: Path | None = None, name: str | None = None) -> list[str]:
        command = [self.engine, "run", "--rm"]
        if name:
            command.extend(["--name", name])
        if sys.platform.startswith("linux") and os.getuid() != 0:
            if self.engine == "podman":
                command.append("--userns=keep-id")
            else:
                command.extend(["--user", f"{os.getuid()}:{os.getgid()}"])

        label = ":Z" if Path("/sys/fs/selinux/enforce").exists() else ""
        command.extend([
            "--volume", f"{project.resolve()}:{CONTAINER_PROJECT}{label}",
            "--workdir", CONTAINER_PROJECT,
            "--env", f"MAVEN_CONFIG={CONTAINER_CACHE}",
        ])
        if cache is None:
            command.extend(["--tmpfs", f"{CONTAINER_CACHE}:mode=1777"])
        else:
            command.extend(["--volume", f"{cache.resolve()}:{CONTAINER_CACHE}{label}"])
        if self.settings:
            command.extend(["--volume", f"{self.settings}:{CONTAINER_SETTINGS}:ro"])
        maven = [
            "mvn",
            *maven_settings_args(CONTAINER_SETTINGS if self.settings else None),
            f"-Dmaven.repo.local={CONTAINER_CACHE}/repository",
            *arguments,
        ]
        if self.test_locale:
            # Append to JVM options supplied by the image.
            command.extend(["--env", f"UPDATE_WORKFLOW_LOCALE_OPTIONS={jvm_locale_options(self.test_locale)}"])
            maven = [
                "sh", "-c",
                'export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }$UPDATE_WORKFLOW_LOCALE_OPTIONS"; exec "$@"',
                "maven", *maven,
            ]
        return [*command, "--", self.image, *maven]

    def run_maven(self, project: Path, arguments: list[str], *,
                  timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        cache = self.repository(project).parent
        cache.mkdir(parents=True, exist_ok=True)
        name = f"update-workflow-{uuid4().hex}"
        try:
            completed = run(self.command(project, arguments, cache=cache, name=name),
                            check=False, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                run([self.engine, "rm", "--force", name], check=False, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                LOG.debug("Could not clean up build container %s", name, exc_info=True)
            raise
        if completed.returncode in {125, 126, 127}:
            detail = output_tail((completed.stderr or completed.stdout).strip()).strip()
            raise RuntimeError(f"{self.engine} could not run Maven from {self.image}: {detail}")
        return completed

    def build(self, project: Path, log_path: Path) -> BuildResult:
        LOG.info("Running Maven tests with %s using %s", self.engine, self.image)
        completed = self.run_maven(project, MAVEN_BUILD_ARGS)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(completed.stdout + completed.stderr, encoding="utf-8")
        return BuildResult(log_path=log_path)


def builder_for(state: dict[str, Any]) -> Builder:
    """Pick a builder from the (JSON-serialisable) state.

    The builder itself is never stored in the state, so checkpointing stays
    unaffected -- only the mode and the image name are.
    """
    mode = state.get("buildMode", "docker")
    if mode == "container":
        return ContainerBuilder(
            engine=state["containerEngine"],
            image=state["mavenImage"],
            settings=state.get("mavenSettings"),
            test_locale=state.get("mavenTestLocale"),
        )
    if mode == "local":
        return LocalBuilder(
            maven=state.get("mavenExecutable", "mvn"),
            settings=state.get("mavenSettings"),
            test_locale=state.get("mavenTestLocale"),
        )
    return DockerBuilder(image=state["dockerImage"], test_locale=state.get("mavenTestLocale"))
