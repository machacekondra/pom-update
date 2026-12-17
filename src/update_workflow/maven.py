"""Talking to Maven: invocation flags, failure classification, error extraction."""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Callable
from itertools import islice
from pathlib import Path
from typing import Any

from .config import command_timeout
from .process import run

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
    "68.0": "Java 24", "69.0": "Java 25", "70.0": "Java 26",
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
#: The file in `<path>:[line,col]`, anchored on the position rather than on
#: the first slash in the line. Anchoring on the slash dropped the leading
#: segment of any relative path Maven logged -- `src/main/java/B.java` was
#: recorded as `/main/java/B.java`, which is the key the patch artifacts and
#: the harness's error metrics are then written under.
ERROR_PATH_RE = re.compile(r"(?:[A-Za-z]:)?[^\s:\[\]]+\.[A-Za-z]\w*(?=:\[\d+,\d+\])")
JAVA_VERSION_RE = re.compile(r"class file has wrong version (\d+\.\d+), should be (\d+\.\d+)", re.I)
DEPENDENCY_TREE_ENTRY = re.compile(r"^\[INFO\] ((?:\|  |   )*)(?:\+- |\\- )(.+)$")
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def dependency_tree_timeout() -> int:
    """How long `dependency:tree` may take, as a share of the build ceiling.

    Resolving a multi-module reactor against a cold local repository
    routinely needs several minutes, so a flat 60s cap meant the dependency
    checks built on it almost always timed out and were skipped.
    """
    ceiling = command_timeout()
    return min(ceiling, max(60, ceiling // 6))


def maven_settings_args(settings: str | Path | None) -> list[str]:
    """`--settings` flags for a custom settings.xml, or nothing.

    Every local Maven call goes through this, so a mirror, proxy or private
    repository configured once on the command line applies to the build, the
    repository lookup and the jar downloads alike.
    """
    return ["--settings", str(settings)] if settings else []


def _companion_conflicts(tree: str, upgraded: tuple[str, str, str]) -> dict[tuple[str, str], tuple[str, str]]:
    """Map a conflicting direct child of the upgrade to (selected, required) versions."""
    group, artifact, version = upgraded
    depth_of_upgrade: int | None = None
    conflicts: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for line in tree.splitlines():
        match = DEPENDENCY_TREE_ENTRY.match(line)
        if not match:
            continue
        indent, entry = match.groups()
        depth = len(indent) // 3
        coordinate, _, omission = entry.lstrip("(").partition(" - ")
        parts = coordinate.split(":")
        if len(parts) < 5:
            depth_of_upgrade = None
            continue
        child_group, child_artifact = parts[:2]
        child_version = parts[-2]
        if (child_group, child_artifact, child_version) == (group, artifact, version) and not omission:
            depth_of_upgrade = depth
            continue
        if depth_of_upgrade is None or depth <= depth_of_upgrade:
            depth_of_upgrade = None
            continue
        if depth != depth_of_upgrade + 1 or len(parts) != 5 or parts[2] != "jar":
            continue
        selected = re.fullmatch(r"omitted for conflict with ([\w.+-]+)\)", omission)
        if selected and re.fullmatch(r"[\w.+-]+", child_version):
            conflicts.setdefault((child_group, child_artifact), set()).add((selected[1], child_version))
    # A reactor can report different resolutions in different modules.
    return {key: next(iter(versions)) for key, versions in conflicts.items() if len(versions) == 1}


def maven_companion_conflicts(project: Path, upgraded: tuple[str, str, str], *,
                              maven: str, settings: str | None,
                              run_maven: Callable[..., subprocess.CompletedProcess[str]] | None = None,
                              ) -> dict[tuple[str, str], tuple[str, str]]:
    """Read Maven's selected versions for direct dependencies of the upgraded library."""
    tree = maven_dependency_tree(project, maven=maven, settings=settings, run_maven=run_maven)
    return _companion_conflicts(tree, upgraded) if tree is not None else {}


def maven_dependency_tree(project: Path, *, maven: str, settings: str | None,
                          run_maven: Callable[..., subprocess.CompletedProcess[str]] | None = None,
                          pom: str | None = None) -> str | None:
    """Read Maven's dependency tree before applying source or POM edits."""
    arguments = [
        *(["--file", pom] if pom else []),
        "-B", "-Dstyle.color=never",
        "org.apache.maven.plugins:maven-dependency-plugin:3.11.0:tree",
        "-Dverbose",
    ]
    timeout = dependency_tree_timeout()
    try:
        if run_maven is None:
            process = run([maven, *maven_settings_args(settings), *arguments],
                          cwd=project, check=False, timeout=timeout)
        else:
            process = run_maven(project, arguments, timeout=timeout)
    except subprocess.TimeoutExpired:
        # Said out loud, not at DEBUG: the alignment repair and the pin
        # check both skip silently when the tree does not arrive, and a flat
        # 60s ceiling made that the usual outcome on any multi-module
        # project resolving against a cold local repository.
        LOG.info("Maven's dependency tree did not finish within %ds; continuing without it", timeout)
        return None
    except (OSError, RuntimeError) as error:
        LOG.debug("Could not read the Maven dependency tree: %s", error)
        return None
    if process.returncode:
        LOG.debug("Maven dependency tree failed: %s", (process.stdout + process.stderr)[-2000:])
        return None
    return ANSI_ESCAPE_RE.sub("", process.stdout)


def resolved_transitive_jars(tree: str) -> set[tuple[str, str]]:
    """Selected unclassified JARs present only as transitive dependencies."""
    direct, transitive = set(), set()
    for line in tree.splitlines():
        match = DEPENDENCY_TREE_ENTRY.match(line)
        if not match:
            continue
        indent, entry = match.groups()
        parts = entry.split(":")
        if len(parts) != 5 or parts[2] != "jar" or entry.startswith("(") or " - " in entry:
            continue
        (transitive if indent else direct).add((parts[0], parts[1]))
    return transitive - direct


def classify_log(log_path: str | Path) -> str:
    content = Path(log_path).read_text(encoding="utf-8", errors="replace")
    for pattern, category in FAILURE_PATTERNS:
        if pattern.search(content):
            return category
    return "UNKNOWN_FAILURE"


def maven_error_lines(log_path: Path) -> list[str]:
    """Take Maven's error lines and their exception and stack trace details."""
    lines: dict[str, None] = {}
    after_error = False
    with log_path.open(encoding="utf-8", errors="replace") as log:
        for raw_line in log:
            line = ANSI_ESCAPE_RE.sub("", raw_line).strip()
            if line.startswith("[ERROR]"):
                after_error = True
                line = line.removeprefix("[ERROR]").strip()
            elif line.startswith("[") or not after_error:
                after_error = False
                continue
            if line:
                lines.setdefault(line, None)
    return list(lines)


def maven_exception_details(lines: list[str]) -> list[str]:
    """Collect nested exception causes and their continuation messages."""
    details: list[str] = []
    for index, line in enumerate(lines):
        if line.startswith("Caused by:"):
            details.append(line)
            if line.endswith(":"):
                for continuation in lines[index + 1:index + 4]:
                    if continuation.startswith(("at ", "Caused by:", "...", "Tests run:", "Suppressed:")):
                        break
                    details.append(continuation)
    return list(dict.fromkeys(details))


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
    # utf-8, like every other reader here. Decoding Maven's output as
    # latin-1 never raised, it just turned any non-ASCII identifier or
    # message in the log into mojibake in the stored error text.
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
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
