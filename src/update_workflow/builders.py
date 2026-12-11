"""How a project gets built and where its Maven log comes from.

The benchmark runs each case inside a prebuilt Docker image, so a build means
"copy the patched sources into the image, commit it, run a container". A
developer running the CLI already has a working Maven and the repository on
disk, so a build is just `mvn test`.

Both are the same step as far as the repair logic is concerned: apply the
patch, build, hand back a log. This is that seam.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any, Protocol

from .config import command_timeout
from .docker import commit_project_to_image, ensure_image, reproduce
from .jvm_locale import jvm_locale_options
from .maven import maven_settings_args
from .process import run

LOG = logging.getLogger(__name__)
MAVEN_BUILD_ARGS = ["test", "-Dcheckstyle.skip=true", "-Dpmd.skip=true", "-B"]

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


def builder_for(state: dict[str, Any]) -> Builder:
    """Pick a builder from the (JSON-serialisable) state.

    The builder itself is never stored in the state, so checkpointing stays
    unaffected -- only the mode and the image name are.
    """
    if state.get("buildMode", "docker") == "local":
        return LocalBuilder(
            maven=state.get("mavenExecutable", "mvn"),
            settings=state.get("mavenSettings"),
            test_locale=state.get("mavenTestLocale"),
        )
    return DockerBuilder(image=state["dockerImage"], test_locale=state.get("mavenTestLocale"))
