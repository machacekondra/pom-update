"""Talking to Maven: invocation flags, failure classification, error extraction."""

from __future__ import annotations

import logging
import re
from itertools import islice
from pathlib import Path
from typing import Any

LOG = logging.getLogger(__name__)
MAX_LOGGED_MAVEN_ERRORS = 10

JAVA_CLASS_VERSIONS = {
    "45.0": "Java 1.0", "45.3": "Java 1.1", "46.0": "Java 1.2",
    "47.0": "Java 1.3", "48.0": "Java 1.4", "49.0": "Java 5",
    "50.0": "Java 6", "51.0": "Java 7", "52.0": "Java 8",
    "53.0": "Java 9", "54.0": "Java 10", "55.0": "Java 11",
    "56.0": "Java 12", "57.0": "Java 13", "58.0": "Java 14",
    "59.0": "Java 15", "60.0": "Java 16", "61.0": "Java 17",
    "62.0": "Java 18", "63.0": "Java 19", "64.0": "Java 20",
    "65.0": "Java 21", "66.0": "Java 22", "67.0": "Java 23",
}

FAILURE_PATTERNS = [
    (re.compile(r"class file has wrong version (\d+\.\d+), should be (\d+\.\d+)", re.I), "JAVA_VERSION_FAILURE"),
    (re.compile(r"(\[ERROR\] Tests run:|There are test failures|There were test failures|Failed to execute goal org\.apache\.maven\.plugins:maven-surefire-plugin)", re.I), "TEST_FAILURE"),
    (re.compile(r"warnings found and -Werror specified", re.I), "WERROR_FAILURE"),
    (re.compile(r"(COMPILATION ERROR|Failed to execute goal io\.takari\.maven\.plugins:takari-lifecycle-plugin.*?:compile)|Exit code: COMPILATION_ERROR", re.I), "COMPILATION_FAILURE"),
    (re.compile(r"BUILD SUCCESS", re.I), "BUILD_SUCCESS"),
    (re.compile(r"(Failed to execute goal org\.apache\.maven\.plugins:maven-enforcer-plugin|Failed to execute goal org\.jenkins-ci\.tools:maven-hpi-plugin)", re.I), "ENFORCER_FAILURE"),
    (re.compile(r"(Could not resolve dependencies|\[ERROR\] Some problems were encountered while processing the POMs|\[ERROR\] .*?The following artifacts could not be resolved)", re.I), "DEPENDENCY_RESOLUTION_FAILURE"),
    (re.compile(r"Failed to execute goal se\.vandmo:dependency-lock-maven-plugin:.*?:check", re.I), "DEPENDENCY_LOCK_FAILURE"),
]

ERROR_LINE_RE = re.compile(r"\[ERROR\] .*?:\[(\d+),\d+\]")
ERROR_PATH_RE = re.compile(r"/[^:/]+(/[^\[\]:]+)")
JAVA_VERSION_RE = re.compile(r"class file has wrong version (\d+\.\d+), should be (\d+\.\d+)", re.I)


def maven_settings_args(settings: str | Path | None) -> list[str]:
    """`--settings` flags for a custom settings.xml, or nothing.

    Every local Maven call goes through this, so a mirror, proxy or private
    repository configured once on the command line applies to the build, the
    repository lookup and the jar downloads alike.
    """
    return ["--settings", str(settings)] if settings else []


def classify_log(log_path: str | Path) -> str:
    content = Path(log_path).read_text(encoding="utf-8", errors="replace")
    for pattern, category in FAILURE_PATTERNS:
        if pattern.search(content):
            return category
    return "UNKNOWN_FAILURE"


def log_compilation_errors(log_path: str | Path) -> None:
    """Show compiler messages and their indented details in the console."""
    if not LOG.isEnabledFor(logging.INFO):
        return

    diagnostics: dict[str, dict[str, None]] = {}
    maven_errors: dict[str, dict[str, None]] = {}
    details: dict[str, None] | None = None
    try:
        with Path(log_path).open(encoding="utf-8", errors="replace") as log:
            for line in log:
                _, marker, payload = line.partition("[ERROR] ")
                message = payload if marker else line
                if ERROR_LINE_RE.search(line):
                    # Maven often prints the same diagnostic again in its summary.
                    details = diagnostics.setdefault(message.strip(), {})
                elif details is not None and message.startswith((" ", "\t")):
                    if detail := message.strip():
                        details.setdefault(detail, None)
                else:
                    details = None
                    # Some compiler failures, such as an invalid target release,
                    # have no source location.
                    if marker and (error := message.strip()):
                        maven_errors.setdefault(error, {})
    except OSError as error:
        LOG.debug("Could not read Maven diagnostics from %s (%s)", log_path, error)
        return

    errors = diagnostics or maven_errors
    if not errors:
        LOG.info("No compiler diagnostics found. Full Maven log at %s", log_path)
        return

    LOG.info("Showing %d of %d Maven errors. Full log at %s",
             min(len(errors), MAX_LOGGED_MAVEN_ERRORS), len(errors), log_path)
    for message, details in islice(errors.items(), MAX_LOGGED_MAVEN_ERRORS):
        LOG.info("Maven error: %s", message)
        for detail in details:
            LOG.info("  %s", detail)


def parse_maven_errors(log_path: Path) -> dict[str, list[dict[str, Any]]]:
    lines = log_path.read_text(encoding="latin-1", errors="replace").splitlines()
    errors: dict[str, list[dict[str, Any]]] = {}
    current_path: str | None = None
    index = 0
    while index < len(lines):
        line = lines[index]
        match = ERROR_LINE_RE.search(line)
        if match:
            path_match = ERROR_PATH_RE.search(line)
            if path_match:
                current_path = path_match.group(0)
            if current_path:
                details: list[str] = []
                next_index = index + 1
                while next_index < len(lines) and lines[next_index].startswith(" "):
                    details.append(lines[next_index])
                    next_index += 1
                error = {
                    "clientLinePosition": match.group(1),
                    "clientFilePath": current_path,
                    "fileName": Path(current_path).name,
                    "errorMessage": line,
                    "additionalInfo": "\n".join(details),
                    "errorLinePositionInFile": index + 1,
                }
                errors.setdefault(current_path, []).append(error)
                index = next_index
                continue
        index += 1
    return errors


def source_file(project: Path, error_path: str) -> Path:
    relative = error_path.replace("\\", "/").lstrip("/")
    parts = Path(relative).parts
    if parts and parts[0] in {project.name, "project"}:
        parts = parts[1:]
    candidate = project.joinpath(*parts)
    if candidate.is_file():
        return candidate
    # Maven logs can contain a container prefix that differs from the local
    # checkout name. Find the source by its path suffix in that case.
    for source in project.rglob(Path(relative).name):
        if source.is_file() and source.as_posix().endswith("/".join(parts[-3:])):
            return source
    return candidate
