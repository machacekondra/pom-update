"""Verify Maven evidence gates new dependency management pins."""

from pathlib import Path

import pytest

from update_workflow.builders import BuildResult, ContainerBuilder
from update_workflow.maven import resolved_transitive_jars
from update_workflow.repairs import test_failure


POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
<dependencies>
  <dependency><groupId>example</groupId><artifactId>bump</artifactId><version>2.0</version></dependency>
</dependencies>
</project>
"""
BYTE_BUDDY = (
    "<dependency><groupId>net.bytebuddy</groupId><artifactId>byte-buddy</artifactId>"
    "<version>1.18.0</version></dependency>"
)
PIN = f"<dependencyManagement><dependencies>\n  {BYTE_BUDDY}\n</dependencies></dependencyManagement>"
TREE = """[INFO] +- org.mockito:mockito-core:jar:5.3.1:test
[INFO] |  +- net.bytebuddy:byte-buddy:jar:1.14.4:test
[INFO] |  +- (net.bytebuddy:omitted:jar:1.14.4:test - omitted for conflict with 1.17.7)
[INFO] |  \\- net.bytebuddy:classified:jar:linux:1.14.4:test
[INFO] \\- example:bump:jar:2.0:compile
"""


@pytest.mark.parametrize(
    ("tree", "expected"),
    [
        (TREE, "BUILD_SUCCESS"),
        (TREE + "[INFO] \\- net.bytebuddy:byte-buddy:jar:1.14.4:test\n", "ERROR_MODEL_RESPONSE"),
        ("[INFO] \\- example:bump:jar:2.0:compile\n", "ERROR_MODEL_RESPONSE"),
        (None, "ERROR_MODEL_RESPONSE"),
    ],
)
def test_transitive_pin_uses_unmodified_container_tree_before_rebuilding(tmp_path, monkeypatch, tree, expected):
    project = tmp_path / "project"
    project.mkdir()
    pom = project / "pom.xml"
    pom.write_text(POM)
    log = tmp_path / "maven.log"
    log.write_text("[ERROR] Tests run: 1, Errors: 1\nCaused by: MockitoException: unsupported JDK\n")
    state = {
        "pipeline": {"clientFolder": str(project)},
        "patchFolder": str(tmp_path / "patch1"),
        "logFilePath": str(log),
        "breakingUpdate": {"updatedDependency": {
            "dependencyGroupID": "example", "dependencyArtifactID": "bump", "newVersion": "2.0",
        }},
        "buildMode": "container",
        "containerEngine": "podman",
        "mavenImage": "maven:example",
        "mavenSettings": "/example/settings.xml",
    }
    rebuilt = []

    def dependency_tree(cwd, *, run_maven, settings, **kwargs):
        assert cwd == project
        assert pom.read_text() == POM
        assert settings == state["mavenSettings"]
        assert run_maven.__self__.image == state["mavenImage"]
        return tree

    def build(builder, cwd, output):
        assert builder.image == state["mavenImage"]
        assert cwd == project
        assert PIN in pom.read_text()
        rebuilt.append(output)
        output.write_text("[INFO] BUILD SUCCESS\n")
        return BuildResult(output)

    def model(prompt: Path):
        assert "pin its version in dependencyManagement" in prompt.read_text()
        return f"pom.xml\n<<<<<<< SEARCH\n</project>\n=======\n{PIN}\n</project>\n>>>>>>> REPLACE"

    for name in ("prepare", "new_branch", "commit_changes"):
        monkeypatch.setattr(test_failure, name, lambda *args: None)
    monkeypatch.setattr(test_failure, "maven_dependency_tree", dependency_tree)
    monkeypatch.setattr(test_failure, "request_model", model)
    monkeypatch.setattr(ContainerBuilder, "build", build)

    result = test_failure.repair_test_failure(state)

    assert result["failureCategory"] == expected
    if expected == "BUILD_SUCCESS":
        assert len(rebuilt) == 1
    else:
        assert not rebuilt
        assert pom.read_text() == POM
        assert "Maven" in result["lastError"]


def test_tree_evidence_ignores_omitted_and_classified_dependencies():
    assert resolved_transitive_jars(TREE) == {("net.bytebuddy", "byte-buddy")}


def test_pom_guard_preserves_the_requested_upgrade_and_rejects_scope_changes():
    pinned = POM.replace("</project>", PIN + "\n</project>")
    protected = ("example", "bump")
    assert test_failure._pom_update_pins(POM, pinned, protected) == {("net.bytebuddy", "byte-buddy")}
    assert test_failure._pom_update_pins(POM, pinned.replace("2.0", "1.0"), protected) is None
    assert test_failure._pom_update_pins(
        POM, pinned.replace("<version>1.18.0</version>", "<version>1.18.0</version><scope>test</scope>"),
        protected,
    ) is None
    direct = POM.replace("</dependencies>", f"  {BYTE_BUDDY}\n</dependencies>")
    assert test_failure._pom_update_pins(POM, direct, protected) is None
