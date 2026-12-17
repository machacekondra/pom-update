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
    # The release comes from the class file Maven rejected, not a constant:
    # pinning the CI files to 17 while the image was built for the mapped
    # version left the graded snapshot disagreeing with itself.
    _update_workflow_java_versions(project, required_feature_release(mapped_java))
    image = create_java_version_image(project, mapped_java)
    new_log_path = Path(state["patchFolder"]) / "output.log"
    reproduce(image, project, new_log_path, DOCKER_BUILD_RETRIES,
              test_locale=state.get("mavenTestLocale"))
    commit_changes(project, "Java version incompatibility repair")
    return {
        "failureCategory": classify_log(new_log_path),
        "previousFailureCategory": "JAVA_VERSION_FAILURE",
        "dockerImage": image,
        "logFilePath": str(new_log_path),
    }


#: The feature release named by a `JAVA_CLASS_VERSIONS` value, e.g. "Java 21".
#: "Java 1.4" and friends are pre-feature-release names and never clear the
#: floor, so reading only the trailing number is enough.
_MAPPED_RELEASE = re.compile(r"Java (?:1\.)?(\d+)")

#: No project this repair touches is being moved below 17.
MINIMUM_FEATURE_RELEASE = 17


def required_feature_release(mapped_java: str, minimum: int = MINIMUM_FEATURE_RELEASE) -> int:
    """The JDK feature release to put in the project's CI files."""
    match = _MAPPED_RELEASE.fullmatch(mapped_java.strip())
    return max(minimum, int(match[1])) if match else minimum


def _update_workflow_java_versions(project: Path, new_version: int) -> None:
    patterns = [
        re.compile(r"(java:\s*\[)([^\]]*)(\])"),
        re.compile(r"(java_version:\s*\[)([^\]]*)(\])"),
        re.compile(r"(java-version:\s*\[)([^\]]*)(\])"),
        # The whole version, not just its leading digits, and the same quote
        # on both sides. Matching `\d+` alone rewrote `java-version: 11.0.2`
        # to `17.0.2` -- a release that does not exist -- and the
        # independent quote groups could emit `'17` from malformed input.
        re.compile(r"(java-version:\s*)(['\"]?)(\d+)(?:\.\d+)*(\2)"),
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
                # One number per entry. Splitting on `\d+` read
                # `[11.0.2, 17]` as four releases, 0 and 2 among them.
                values = [int(value) for value in
                          re.findall(r"(\d+)(?:\.\d+)*", match.group(2))]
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
