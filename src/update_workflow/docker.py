"""Docker image and build-container handling."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .process import run

JAVA_BASE_IMAGE = "ghcr.io/chains-project/breaking-updates:base-image"
JAVA_17_IMAGE = f"{JAVA_BASE_IMAGE}-java-17"


def docker_command(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(["docker", *command], check=check)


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
        return docker_command(["commit", container]).stdout.strip()
    finally:
        docker_command(["rm", "-f", container], check=False)


def create_java_version_image(project: Path, java_version: str) -> str:
    project_name = project.resolve().name
    # Scope the tag to the case, not just the project. BUMP carries many
    # breaking commits per upstream project, so a project-only tag let
    # concurrent batch workers overwrite each other's images.
    case_id = project.resolve().parent.name
    base_image = JAVA_17_IMAGE if java_version == "Java 17" else JAVA_BASE_IMAGE
    tag_suffix = "breaking-update-java-17" if java_version == "Java 17" else "base"
    image_tag = f"{case_id}-{project_name}".lower() + f":{tag_suffix}"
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
        docker_command(["commit", "--change", f"WORKDIR /{project_name}", container, image_tag])
        return image_tag
    finally:
        docker_command(["rm", "-f", container], check=False)


def reproduce(image: str, project: Path, log_path: Path, max_attempts: int) -> None:
    ensure_image(image)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    project_name = project.resolve().name
    command = "set -o pipefail && mvn test -Dcheckstyle.skip=true -Dpmd.skip=true -B | tee mavenLog.log"
    attempts = max(1, max_attempts)
    for attempt in range(1, attempts + 1):
        # Retries exist to absorb transient Docker failures only. A build that
        # ran and produced a log is done, whatever Maven's verdict was -- the
        # caller classifies the log. Looping unconditionally would rebuild the
        # same sources `attempts` times and keep only the last log.
        try:
            container = docker_command([
                "create", "--workdir", f"/{project_name}", image,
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
