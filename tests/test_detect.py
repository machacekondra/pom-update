"""Bump detection against the POM shapes real projects actually use.

Reading `<version>` off the raw XML only works for the simplest possible
POM. These cover the rest: properties, dependencyManagement, imported BOMs,
remote parents and multi-module builds.
"""

import subprocess
from pathlib import Path

import pytest

from update_workflow.cli.detect import detect_bump, parse_pom

HEADER = '<project xmlns="http://maven.apache.org/POM/4.0.0">'


def pom(body: str) -> str:
    return f"{HEADER}\n<modelVersion>4.0.0</modelVersion>\n{body}\n</project>\n"


def dependency(group: str, artifact: str, version: str | None = None) -> str:
    version_element = f"<version>{version}</version>" if version else ""
    return (f"<dependency><groupId>{group}</groupId>"
            f"<artifactId>{artifact}</artifactId>{version_element}</dependency>")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Project:
    """A git repo you can write a before-state and an after-state into."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __fspath__(self) -> str:
        return str(self.path)

    def write(self, files: dict[str, str]) -> None:
        """Put files in the working tree, uncommitted."""
        for relative, text in files.items():
            destination = self.path / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(text, encoding="utf-8")

    def commit(self, files: dict[str, str]) -> None:
        self.write(files)
        _git(self.path, "add", "-A")
        _git(self.path, "commit", "-qm", "before")


@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo.parent, "init", "-q", str(repo))
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    return Project(repo)


# --------------------------------------------------------------------------
# Properties -- the Dependabot shape, and the headline gap.
# --------------------------------------------------------------------------

PROPERTY_POM = """\
<groupId>demo</groupId><artifactId>demo</artifactId><version>1.0</version>
<properties><commons.version>%s</commons.version></properties>
<dependencies>%s</dependencies>
"""


def test_a_property_bump_is_detected(project):
    before = pom(PROPERTY_POM % (
        "3.12.0", dependency("org.apache.commons", "commons-lang3", "${commons.version}")))
    project.commit({"pom.xml": before})
    project.write({"pom.xml": before.replace("3.12.0", "3.17.0")})

    bump = detect_bump(project.path)

    assert bump is not None, "a property bump used to look like no change at all"
    assert bump.coordinate == "org.apache.commons:commons-lang3"
    assert (bump.previous_version, bump.new_version) == ("3.12.0", "3.17.0")
    assert bump.kind == "dependency"


def test_one_property_moving_several_artifacts_is_one_bump(project):
    body = """\
<groupId>demo</groupId><artifactId>demo</artifactId><version>1.0</version>
<properties><jackson.version>%s</jackson.version></properties>
<dependencies>%s%s</dependencies>
"""
    jars = (dependency("com.fasterxml.jackson.core", "jackson-databind", "${jackson.version}")
            + dependency("com.fasterxml.jackson.core", "jackson-core", "${jackson.version}"))
    before = pom(body % ("2.15.0", *[jars, ""]))
    project.commit({"pom.xml": before})
    project.write({"pom.xml": before.replace("2.15.0", "2.17.0")})

    bump = detect_bump(project.path)

    assert bump is not None
    assert (bump.previous_version, bump.new_version) == ("2.15.0", "2.17.0")
    assert bump.also == ("com.fasterxml.jackson.core:jackson-databind",)
    assert "+1 more" in str(bump)


def test_unrelated_simultaneous_bumps_are_not_guessed(project):
    body = """\
<groupId>demo</groupId><artifactId>demo</artifactId><version>1.0</version>
<dependencies>%s%s</dependencies>
"""
    project.commit({"pom.xml": pom(body % (
        dependency("a", "one", "1.0"), dependency("b", "two", "5.0")))})
    project.write({"pom.xml": pom(body % (
        dependency("a", "one", "2.0"), dependency("b", "two", "6.0")))})

    assert detect_bump(project.path) is None


# --------------------------------------------------------------------------
# dependencyManagement -- a dependency with no <version> of its own.
# --------------------------------------------------------------------------

MANAGED_POM = """\
<groupId>demo</groupId><artifactId>demo</artifactId><version>1.0</version>
<dependencyManagement><dependencies>%s</dependencies></dependencyManagement>
<dependencies>%s</dependencies>
"""


def test_a_managed_version_bump_is_detected(project):
    before = pom(MANAGED_POM % (
        dependency("org.apache.commons", "commons-lang3", "3.12.0"),
        dependency("org.apache.commons", "commons-lang3"),
    ))
    project.commit({"pom.xml": before})
    project.write({"pom.xml": before.replace("3.12.0", "3.17.0")})

    bump = detect_bump(project.path)

    assert bump is not None, "a dependency with no <version> used to be dropped entirely"
    assert (bump.previous_version, bump.new_version) == ("3.12.0", "3.17.0")


def test_managing_a_version_nothing_depends_on_is_not_a_bump(project):
    """dependencyManagement alone pins nothing that can break."""
    before = pom(MANAGED_POM % (
        dependency("unused", "library", "1.0"),
        dependency("org.apache.commons", "commons-lang3", "3.12.0"),
    ))
    project.commit({"pom.xml": before})
    project.write({"pom.xml": before.replace("<version>1.0</version>", "<version>2.0</version>")})

    assert detect_bump(project.path) is None


# --------------------------------------------------------------------------
# Imported BOMs and remote parents -- the versions live in a remote artifact,
# so the move of the BOM or parent is the bump.
# --------------------------------------------------------------------------

def test_an_imported_bom_bump_is_reported_as_the_bom(project):
    body = """\
<groupId>demo</groupId><artifactId>demo</artifactId><version>1.0</version>
<dependencyManagement><dependencies>
  <dependency><groupId>org.springframework.boot</groupId>
    <artifactId>spring-boot-dependencies</artifactId><version>%s</version>
    <type>pom</type><scope>import</scope></dependency>
</dependencies></dependencyManagement>
<dependencies>%s</dependencies>
"""
    before = pom(body % ("3.1.0", dependency("org.springframework.boot", "spring-boot-starter-web")))
    project.commit({"pom.xml": before})
    project.write({"pom.xml": before.replace("3.1.0", "3.2.0")})

    bump = detect_bump(project.path)

    assert bump is not None
    assert bump.kind == "bom"
    assert bump.artifact_id == "spring-boot-dependencies"
    assert (bump.previous_version, bump.new_version) == ("3.1.0", "3.2.0")
    assert "(bom)" in str(bump)


def test_a_remote_parent_bump_is_reported_as_the_parent(project):
    body = """\
<parent><groupId>org.springframework.boot</groupId>
  <artifactId>spring-boot-starter-parent</artifactId>
  <version>%s</version><relativePath/></parent>
<groupId>demo</groupId><artifactId>demo</artifactId><version>1.0</version>
<dependencies>%s</dependencies>
"""
    before = pom(body % ("3.1.0", dependency("org.springframework.boot", "spring-boot-starter-web")))
    project.commit({"pom.xml": before})
    project.write({"pom.xml": before.replace("<version>3.1.0</version>", "<version>3.2.0</version>")})

    bump = detect_bump(project.path)

    assert bump is not None
    assert bump.kind == "parent"
    assert bump.artifact_id == "spring-boot-starter-parent"
    assert "(parent)" in str(bump)


# --------------------------------------------------------------------------
# Multi-module.
# --------------------------------------------------------------------------

def test_a_bump_in_a_child_module_is_detected(project):
    root = pom("""\
<groupId>demo</groupId><artifactId>root</artifactId><version>1.0</version>
<packaging>pom</packaging><modules><module>app</module></modules>
""")
    child = pom(f"""\
<parent><groupId>demo</groupId><artifactId>root</artifactId><version>1.0</version></parent>
<artifactId>app</artifactId>
<dependencies>{dependency("org.apache.commons", "commons-lang3", "3.12.0")}</dependencies>
""")
    project.commit({"pom.xml": root, "app/pom.xml": child})
    project.write({"app/pom.xml": child.replace("3.12.0", "3.17.0")})

    bump = detect_bump(project.path)

    assert bump is not None, "only the root pom.xml used to be read"
    assert (bump.previous_version, bump.new_version) == ("3.12.0", "3.17.0")


def test_a_child_resolves_a_property_from_its_parent(project):
    root = pom("""\
<groupId>demo</groupId><artifactId>root</artifactId><version>1.0</version>
<packaging>pom</packaging><modules><module>app</module></modules>
<properties><commons.version>3.12.0</commons.version></properties>
""")
    child = pom(f"""\
<parent><groupId>demo</groupId><artifactId>root</artifactId><version>1.0</version></parent>
<artifactId>app</artifactId>
<dependencies>{dependency("org.apache.commons", "commons-lang3", "${commons.version}")}</dependencies>
""")
    project.commit({"pom.xml": root, "app/pom.xml": child})
    project.write({"pom.xml": root.replace("3.12.0", "3.17.0")})

    bump = detect_bump(project.path)

    assert bump is not None
    assert (bump.previous_version, bump.new_version) == ("3.12.0", "3.17.0")


# --------------------------------------------------------------------------
# What must not be mistaken for a project dependency.
# --------------------------------------------------------------------------

def test_a_plugin_dependency_is_not_a_project_dependency(project):
    body = """\
<groupId>demo</groupId><artifactId>demo</artifactId><version>1.0</version>
<build><plugins><plugin>
  <artifactId>maven-surefire-plugin</artifactId>
  <dependencies>%s</dependencies>
</plugin></plugins></build>
"""
    project.commit({"pom.xml": pom(body % dependency("org.junit", "junit-engine", "5.9.0"))})
    project.write({"pom.xml": pom(body % dependency("org.junit", "junit-engine", "5.10.0"))})

    assert detect_bump(project.path) is None


def test_the_parser_separates_dependencies_from_management():
    """The old walk over every <dependency> conflated the two."""
    parsed = parse_pom(pom(MANAGED_POM % (
        dependency("managed", "library", "1.0"),
        dependency("direct", "library", "2.0"),
    )))

    assert [entry.group_id for entry in parsed.dependencies] == ["direct"]
    assert [entry.group_id for entry in parsed.managed] == ["managed"]


def test_a_malformed_pom_is_not_a_crash():
    assert parse_pom("<project><unclosed>") is None


def test_no_change_means_no_bump(project):
    body = pom(PROPERTY_POM % (
        "3.12.0", dependency("org.apache.commons", "commons-lang3", "${commons.version}")))
    project.commit({"pom.xml": body})

    assert detect_bump(project.path) is None
