"""Choose the JVM for a CLI Maven build from the checkout's configuration."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from pathlib import Path

import yaml

from ..maven import ANSI_ESCAPE_RE
from .detect import WorkingTree, _ancestry, _effective_properties, _module_poms, _resolve

LOG = logging.getLogger(__name__)
MAVEN_IMAGE_VERSIONS = {8: "3.9.11", 11: "3.9.11", 17: "3.9.11", 21: "3.9.11",
                        25: "3.9.11", 26: "3.9.16"}
JAVA_VERSION = re.compile(r"(?:1\.)?([1-9]\d*)(?:\.(?:\d+|x))*(?:[+_]\d+)?")
MATRIX_VALUE = re.compile(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}")
MAVEN_COMMAND = re.compile(r"(?<![\w.-])mvnw?(?:\.cmd)?(?![\w.-])")


def _java_major(value: object) -> int | None:
    match = JAVA_VERSION.fullmatch(str(value).strip())
    return int(match[1]) if match else None


def maven_runtime_java(output: str) -> int | None:
    match = re.search(r"^Java version:\s*([^,\s]+)", ANSI_ESCAPE_RE.sub("", output), re.MULTILINE)
    return _java_major(match[1]) if match else None


def maven_image(java_version: int) -> str:
    maven = MAVEN_IMAGE_VERSIONS.get(java_version)
    if maven is None:
        raise ValueError(f"Java {java_version} has no default Maven image. Pass --maven-image for this JDK.")
    return f"docker.io/library/maven:{maven}-eclipse-temurin-{java_version}"


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _setup_java_versions(value: object, matrix: dict) -> Iterator[int | None]:
    if match := MATRIX_VALUE.fullmatch(str(value).strip()):
        key = match[1]
        choices = matrix.get(key, [])
        include = matrix.get("include", [])
        values = list(choices) if isinstance(choices, list) else []
        if isinstance(include, list):
            values.extend(entry[key] for entry in include if isinstance(entry, dict) and key in entry)
    else:
        values = str(value).splitlines()
    values = [choice for choice in values if str(choice).strip()]
    yield from (_java_major(choice) for choice in values or [None])


def _ci_versions(project: Path) -> Iterator[tuple[int | None, str]]:
    workflows = project / ".github" / "workflows"
    for path in sorted(workflows.glob("*.y*ml")):
        if path.suffix not in {".yml", ".yaml"} or not path.is_file():
            continue
        try:
            workflow = _mapping(yaml.safe_load(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeError, yaml.YAMLError):
            LOG.debug("Could not read workflow %s", path, exc_info=True)
            continue
        for job in _mapping(workflow.get("jobs")).values():
            job = _mapping(job)
            matrix = _mapping(_mapping(job.get("strategy")).get("matrix"))
            steps = job.get("steps")
            if not isinstance(steps, list):
                continue
            setup = None
            for step in steps:
                step = _mapping(step)
                if str(step.get("uses", "")).startswith("actions/setup-java@"):
                    setup = _mapping(step.get("with"))
                if setup is not None and MAVEN_COMMAND.search(str(step.get("run", ""))):
                    for major in _setup_java_versions(setup.get("java-version"), matrix):
                        yield major, path.relative_to(project).as_posix()


def _pom_versions(project: Path) -> Iterator[tuple[int | None, str]]:
    source = WorkingTree(project)
    for path in _module_poms(source):
        chain, _ = _ancestry(source, path)
        properties = _effective_properties(chain)
        compiler: dict[str, str] = {}
        for pom in reversed(chain):
            compiler.update(pom.compiler)
        values = [
            compiler.get(name) or properties.get(f"maven.compiler.{name}")
            for name in ("release", "target", "source")
        ]
        if value := next((value for value in values if value), properties.get("java.version")):
            yield _java_major(_resolve(value, properties)), path


def detect_java(project: Path) -> tuple[int, str]:
    ci = list(_ci_versions(project))
    candidates = ci or list(_pom_versions(project))
    choices = {major for major, _ in candidates if major is not None}
    if len(choices) > 1:
        versions = ", ".join(map(str, sorted(choices)))
        source = "GitHub Actions Maven jobs" if ci else "the Maven POMs"
        raise ValueError(f"Multiple Java versions in {source} ({versions}). Choose --java-version or --maven-image.")
    if not choices or any(major is None for major, _ in candidates):
        raise ValueError("Could not determine a single project JDK. Pass --java-version or --maven-image.")
    source = candidates[0][1]
    return choices.pop(), f"CI workflow {source}" if ci else source
