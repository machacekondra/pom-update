"""Java-version incompatibility repair: rebuild on a matching JDK."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..builders import DOCKER_BUILD_RETRIES
from ..docker import create_java_version_image, reproduce
from ..git import commit_changes, new_branch
from ..maven import JAVA_CLASS_VERSIONS, JAVA_VERSION_RE, classify_log
from ._common import prepare


def repair_java_version(state: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the case on a JDK that matches the class-file version."""
    prepare(state)
    mode = state.get("buildMode", "docker")
    if mode == "local":
        raise RuntimeError(
            "The build needs a newer JDK. Use a newer host JDK or rerun "
            "update-workflow fix with --maven-image pointing to a Maven image with that JDK."
        )
    project = Path(state["pipeline"]["clientFolder"])
    log_path = Path(state["logFilePath"])
    previous = state.get("previousFailureCategory")
    if mode == "docker":
        new_branch(project, "repair_java_version_incompatibility")
    match = JAVA_VERSION_RE.search(log_path.read_text(encoding="utf-8", errors="replace"))
    if not match:
        return {"failureCategory": "UNKNOWN_FAILURE", "previousFailureCategory": previous}
    mapped_java = JAVA_CLASS_VERSIONS.get(match.group(1), "Unknown version")
    if mode == "container":
        required = JAVA_CLASS_VERSIONS.get(match.group(1), f"class-file version {match.group(1)}")
        raise RuntimeError(
            f"The dependency requires {required}. Rerun with --maven-image "
            f"pointing to a Maven image with that JDK or later (current image: {state['mavenImage']})."
        )
    # Patch before building the image, so the workflow changes are part of the
    # snapshot that gets rebuilt and graded. Applying them afterwards measured
    # the unpatched project and then recorded the patch as if it had been used.
    _update_workflow_java_versions(project, 17)
    image = create_java_version_image(project, mapped_java)
    new_log_path = project.parent / "output.log"
    reproduce(image, project, new_log_path, DOCKER_BUILD_RETRIES,
              test_locale=state.get("mavenTestLocale"))
    commit_changes(project, "Java version incompatibility repair")
    return {
        "failureCategory": classify_log(new_log_path),
        "previousFailureCategory": "JAVA_VERSION_FAILURE",
        "dockerImage": image,
        "logFilePath": str(new_log_path),
    }


def _update_workflow_java_versions(project: Path, new_version: int) -> None:
    patterns = [
        re.compile(r"(java:\s*\[)([^\]]*)(\])"),
        re.compile(r"(java_version:\s*\[)([^\]]*)(\])"),
        re.compile(r"(java-version:\s*\[)([^\]]*)(\])"),
        re.compile(r"(java-version:\s*)(['\"]?)(\d+)(['\"]?)"),
    ]
    for file_path in project.rglob("*"):
        if not file_path.is_file() or not file_path.name.endswith((".yml", ".yaml")):
            continue
        try:
            content = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        updated = content
        for pattern in patterns[:3]:
            def replace_list(match: re.Match[str]) -> str:
                values = [int(value) for value in re.findall(r"\d+", match.group(2))]
                kept = [value for value in values if value >= new_version]
                if not kept:
                    return match.group(0)
                quote = "'" if "'" in match.group(2) else ""
                joined = ", ".join(f"{quote}{value}{quote}" for value in kept)
                return f"{match.group(1)}{joined}{match.group(3)}"
            updated = pattern.sub(replace_list, updated)
        updated = patterns[3].sub(lambda match: f"{match.group(1)}{match.group(2)}{max(new_version, int(match.group(3)))}{match.group(4)}", updated)
        if updated != content:
            file_path.write_text(updated, encoding="utf-8")
