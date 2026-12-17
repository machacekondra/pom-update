"""Docker image and build-container handling."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

from .jvm_locale import jvm_locale_options
from .process import run

LOG = logging.getLogger(__name__)


def java_base_image(java_version: str) -> str:
    """Base image to rebuild on when the JDK is too old for the dependency.

    There is no default. This used to be hardcoded to the BUMP benchmark's
    `ghcr.io/chains-project/breaking-updates` images, which meant a developer
    repairing their own project had a research group's container pulled onto
    their machine. Point `JAVA_BASE_IMAGE` at an image with a JDK new enough
    for the dependency; `JAVA_BASE_IMAGE_JAVA_17` overrides it for the
    specific case of needing exactly Java 17.
    """
    if java_version == "Java 17":
        specific = os.getenv("JAVA_BASE_IMAGE_JAVA_17")
        if specific:
            return specific
    image = os.getenv("JAVA_BASE_IMAGE")
    if not image:
        raise RuntimeError(
            "This build needs a newer JDK than the image it ran in "
            f"({java_version}). Set JAVA_BASE_IMAGE to a base image carrying "
            "a suitable JDK, or rebuild the project yourself on one."
        )
    return image


#: Marks every image this workflow commits, so a run can find its own
#: leftovers. Each rebuild in Docker mode commits a new image on top of the
#: last; nothing used to remove any of them, and because each is a child
#: layer of the one before, even the reproduction image the batch runner
#: *does* try to delete failed with "image has dependent child images". A
#: long benchmark leaked the whole chain.
CASE_LABEL = "io.github.update-workflow.case"


def case_label(case: str) -> str:
    """The `--change` instruction tagging an image with its case.

    Quoted: `--change` takes a Dockerfile line, so an unquoted value with a
    space in it would parse as a second label rather than part of the first.
    """
    return f'LABEL "{CASE_LABEL}"="{case}"'


def case_id(project: Path) -> str:
    """The case an image belongs to: the directory holding the checkout.

    BUMP keeps one directory per breaking commit, so this separates
    concurrent workers from each other's images.
    """
    return project.resolve().parent.name


def docker_command(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["docker", *command], check=check)


def remove_case_images(case: str) -> None:
    """Delete the images this workflow committed for one case.

    Newest first, which is the order `docker images` already reports and
    the only order that works: a committed image is a child of the one it
    was built from, and Docker refuses to remove a parent before its child.
    """
    if not case:
        return
    listed = docker_command(
        ["images", "--filter", f"label={CASE_LABEL}={case}", "--quiet", "--no-trunc"],
        check=False,
    )
    if listed.returncode != 0:
        return
    images = list(dict.fromkeys(listed.stdout.split()))
    if not images:
        return
    removed = docker_command(["image", "rm", "--force", *images], check=False)
    if removed.returncode != 0:
        LOG.warning("Could not remove %d intermediate image(s) for case %s: %s",
                    len(images), case, removed.stderr.strip())
    else:
        LOG.info("Removed %d intermediate image(s) for case %s", len(images), case)


def ensure_image(image: str) -> None:
    if docker_command(["image", "inspect", image], check=False).returncode != 0:
        docker_command(["pull", image])


def commit_project_to_image(image: str, project: Path) -> str:
    container = docker_command(["create", image, "sh", "-c", "sleep infinity"]).stdout.strip()
    if not container:
        raise RuntimeError(f"Could not create a container from image {image}")
    try:
        docker_command(["start", container])
        # The build containers run with --workdir /<project name> and read the
        # Maven log from /<project name>/mavenLog.log, so the patched sources
        # have to land there too. Copying to "/" would leave the original,
        # unpatched checkout in place and silently rebuild that instead.
        project_name = project.resolve().name
        docker_command(["cp", f"{project.resolve()}/.", f"{container}:/{project_name}/"])
        # Labelled so remove_case_images can find it again: this image is
        # scratch, replaced by the next rebuild and useless after the case.
        return docker_command([
            "commit", "--change", case_label(case_id(project)), container,
        ]).stdout.strip()
    finally:
        docker_command(["rm", "-f", container], check=False)


def create_java_version_image(project: Path, java_version: str) -> str:
    project_name = project.resolve().name
    # Scope the tag to the enclosing directory, not just the project. A batch
    # of cases can hold many checkouts of one upstream project, and a
    # project-only tag let concurrent workers overwrite each other's images.
    case = case_id(project)
    base_image = java_base_image(java_version)
    tag_suffix = "java-17" if java_version == "Java 17" else "base"
    image_tag = f"{case}-{project_name}".lower() + f":{tag_suffix}"
    ensure_image(base_image)
    container = docker_command([
        "create", "--workdir", f"/{project_name}", base_image,
        "sh", "-c", "sleep infinity",
    ]).stdout.strip()
    if not container:
        raise RuntimeError(f"Could not create a container from image {base_image}")
    try:
        docker_command(["start", container])
        docker_command(["cp", f"{project.resolve()}/.", f"{container}:/{project_name}/"])
        m2_folder = project.parent / "m2" / ".m2"
        if m2_folder.exists():
            docker_command(["cp", f"{m2_folder.resolve()}/.", f"{container}:/root/"])
        docker_command([
            "commit", "--change", f"WORKDIR /{project_name}",
            "--change", case_label(case), container, image_tag,
        ])
        return image_tag
    finally:
        docker_command(["rm", "-f", container], check=False)


def reproduce(image: str, project: Path, log_path: Path, max_attempts: int, *,
              test_locale: str | None = None) -> None:
    ensure_image(image)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    project_name = project.resolve().name
    env_args = []
    maven_env = ""
    if test_locale:
        env_args = ["--env", f"UPDATE_WORKFLOW_LOCALE_OPTIONS={jvm_locale_options(test_locale)}"]
        # Keep the image's JVM options and add the locale only to the Maven process.
        maven_env = 'JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }$UPDATE_WORKFLOW_LOCALE_OPTIONS" '
    command = (
        f"set -o pipefail && {maven_env}"
        "mvn test -Dcheckstyle.skip=true -Dpmd.skip=true -B | tee mavenLog.log"
    )
    attempts = max(1, max_attempts)
    for attempt in range(1, attempts + 1):
        # Retries exist to absorb transient Docker failures only. A build that
        # ran and produced a log is done, whatever Maven's verdict was -- the
        # caller classifies the log. Looping unconditionally would rebuild the
        # same sources `attempts` times and keep only the last log.
        try:
            container = docker_command([
                "create", "--workdir", f"/{project_name}", *env_args, image,
                "sh", "-c", command,
            ]).stdout.strip()
            if not container:
                raise RuntimeError(f"Could not create a build container from image {image}")
            try:
                docker_command(["start", container])
                docker_command(["wait", container])
                copied = docker_command(["cp", f"{container}:/{project_name}/mavenLog.log", str(log_path)], check=False)
                if copied.returncode != 0:
                    raise RuntimeError(f"Could not copy the Maven log from container {container}: {copied.stderr}")
            finally:
                docker_command(["rm", "-f", container], check=False)
            return
        except (RuntimeError, subprocess.TimeoutExpired):
            if attempt == attempts:
                raise
