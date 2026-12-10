"""CLI behaviour that needs neither Docker nor an LLM."""

import subprocess
from pathlib import Path

import pytest

from update_workflow.builders import LocalBuilder, builder_for
from update_workflow.cli.detect import DependencyBump, detect_bump
from update_workflow.cli.main import (
    _changed_files,
    _missing_llm_config,
    _settings_file,
)

POM = """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>demo</groupId><artifactId>demo</artifactId><version>1.0</version>
  <dependencies><dependency>
    <groupId>org.apache.commons</groupId><artifactId>commons-lang3</artifactId>
    <version>%s</version>
  </dependency></dependencies>
</project>
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path.parent, "init", "-q", str(tmp_path))
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "pom.xml").write_text(POM % "3.12.0", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "before bump")
    return tmp_path


def test_detects_an_uncommitted_bump(repo):
    (repo / "pom.xml").write_text(POM % "3.17.0", encoding="utf-8")
    bump = detect_bump(repo, "HEAD")
    assert bump == DependencyBump("org.apache.commons", "commons-lang3", "3.12.0", "3.17.0")


def test_detects_a_committed_bump_against_the_previous_commit(repo):
    """Dependabot and Renovate deliver the bump *as* a commit, so comparing
    the working tree against HEAD finds nothing."""
    (repo / "pom.xml").write_text(POM % "3.17.0", encoding="utf-8")
    _git(repo, "commit", "-qam", "bump")

    assert detect_bump(repo, "HEAD") is None
    assert detect_bump(repo, "HEAD~1").new_version == "3.17.0"


def test_no_change_means_no_bump(repo):
    assert detect_bump(repo, "HEAD") is None


def test_several_simultaneous_bumps_are_not_guessed(repo):
    """With more than one moved version, which broke the build is ambiguous."""
    pom = (repo / "pom.xml").read_text()
    pom = pom.replace("</dependencies>", """<dependency>
    <groupId>com.google.guava</groupId><artifactId>guava</artifactId>
    <version>32.0.0-jre</version>
  </dependency></dependencies>""")
    (repo / "pom.xml").write_text(pom, encoding="utf-8")
    _git(repo, "commit", "-qam", "add guava")

    both = pom.replace("3.12.0", "3.17.0").replace("32.0.0-jre", "33.0.0-jre")
    (repo / "pom.xml").write_text(both, encoding="utf-8")
    assert detect_bump(repo, "HEAD") is None


def test_changed_files_are_relative_and_skip_build_output(tmp_path):
    project, sandbox = tmp_path / "p", tmp_path / "s"
    for root in (project, sandbox):
        (root / "src").mkdir(parents=True)
        (root / "target").mkdir()
        (root / ".git").mkdir()
    (project / "src" / "A.java").write_text("old", encoding="utf-8")
    (sandbox / "src" / "A.java").write_text("new", encoding="utf-8")
    (project / "src" / "B.java").write_text("same", encoding="utf-8")
    (sandbox / "src" / "B.java").write_text("same", encoding="utf-8")
    (project / "target" / "C.java").write_text("old", encoding="utf-8")
    (sandbox / "target" / "C.java").write_text("new", encoding="utf-8")
    (project / ".git" / "HEAD").write_text("old", encoding="utf-8")
    (sandbox / ".git" / "HEAD").write_text("new", encoding="utf-8")

    changes = _changed_files(project, sandbox)
    assert changes.modified == [Path("src/A.java")]
    assert changes.created == []


def test_non_java_repairs_are_visible_to_the_cli(tmp_path):
    """The Werror and Java-version repairs never touch a .java file.

    Globbing `*.java` meant a repair that edited the POM or a workflow YAML
    came back as "no repair found" even when it had fixed the build.
    """
    project, sandbox = tmp_path / "p", tmp_path / "s"
    for root in (project, sandbox):
        (root / ".github" / "workflows").mkdir(parents=True)
    (project / "pom.xml").write_text("<project><a>1</a></project>", encoding="utf-8")
    (sandbox / "pom.xml").write_text("<project><a>2</a></project>", encoding="utf-8")
    (project / ".github" / "workflows" / "ci.yml").write_text("java: [8]", encoding="utf-8")
    (sandbox / ".github" / "workflows" / "ci.yml").write_text("java: [17]", encoding="utf-8")

    changes = _changed_files(project, sandbox)
    assert changes.modified == [Path(".github/workflows/ci.yml"), Path("pom.xml")]


def test_repair_scratch_files_are_not_part_of_the_patch(tmp_path):
    project, sandbox = tmp_path / "p", tmp_path / "s"
    project.mkdir()
    sandbox.mkdir()
    (project / "pom.xml").write_text("<project/>", encoding="utf-8")
    (sandbox / "pom.xml").write_text("<project/>", encoding="utf-8")
    for scratch in ("pom_backup.xml", "mavenLog.log", "output.log"):
        (sandbox / scratch).write_text("scratch", encoding="utf-8")
    (sandbox / "src.java").write_text("genuinely new", encoding="utf-8")

    changes = _changed_files(project, sandbox)
    assert changes.modified == []
    assert changes.created == [Path("src.java")]


class TestCustomSettings:
    """`--settings` has to reach every Maven call, not just the first build."""

    def test_absent_by_default(self, tmp_path, monkeypatch):
        recorded = {}

        def fake_run(command, **kwargs):
            recorded["command"] = command
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr("update_workflow.builders.run", fake_run)
        LocalBuilder().build(tmp_path, tmp_path / "maven.log")
        assert "--settings" not in recorded["command"]

    def test_passed_to_the_build(self, tmp_path, monkeypatch):
        recorded = {}

        def fake_run(command, **kwargs):
            recorded["command"] = command
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr("update_workflow.builders.run", fake_run)
        LocalBuilder(settings="/etc/corp.xml").build(tmp_path, tmp_path / "maven.log")
        assert recorded["command"][:3] == ["mvn", "--settings", "/etc/corp.xml"]

    def test_survives_into_the_repair_rebuild(self):
        """The repair nodes rebuild through builder_for(state)."""
        builder = builder_for({"buildMode": "local", "mavenSettings": "/etc/corp.xml"})
        assert builder == LocalBuilder(maven="mvn", settings="/etc/corp.xml")

    def test_relative_path_is_made_absolute(self, tmp_path, monkeypatch):
        """Maven runs in the sandbox, not the directory the user typed in."""
        (tmp_path / "corp.xml").write_text("<settings/>", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        assert _settings_file("corp.xml") == (tmp_path / "corp.xml").resolve()

    def test_missing_file_is_reported_up_front(self, tmp_path):
        with pytest.raises(SystemExit, match="no such file"):
            _settings_file(str(tmp_path / "nope.xml"))

    def test_unset_is_none(self):
        assert _settings_file(None) is None


class TestPreflight:
    """Fail before spending a Maven build on a missing setting."""

    def test_unset_provider(self, monkeypatch):
        for key in ("LLM_TYPE", "LLM", "API_KEY", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        assert "No model configured" in _missing_llm_config()

    def test_unknown_provider(self, monkeypatch):
        monkeypatch.setenv("LLM_TYPE", "notaprovider")
        assert "not recognised" in _missing_llm_config()

    def test_missing_key_names_the_variable(self, monkeypatch):
        monkeypatch.setenv("LLM_TYPE", "anthropic")
        monkeypatch.setenv("LLM", "claude")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        assert "ANTHROPIC_API_KEY" in _missing_llm_config()

    def test_fully_configured_passes(self, monkeypatch):
        monkeypatch.setenv("LLM_TYPE", "anthropic")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        monkeypatch.setenv("LLM", "claude")
        assert _missing_llm_config() is None


class TestTheResolvedPipelineReachesTheGraph:
    """A runtime downgrade has to be recorded, not just announced.

    `update-workflow fix` printed "continuing without API diff" and then
    continued with it: the repair called `PipelineFlags.from_env()` again,
    got api_diff back, and ran the Spoon helper against jars that were never
    staged. The resolved pipeline now travels in the state.
    """

    @pytest.fixture
    def driver(self, tmp_path, monkeypatch):
        from update_workflow.builders import BuildResult
        from update_workflow.cli import main as cli

        project = tmp_path / "project"
        project.mkdir()
        (project / "pom.xml").write_text("<project/>", encoding="utf-8")

        for key, value in {"LLM_TYPE": "anthropic", "ANTHROPIC_API_KEY": "x",
                           "LLM": "claude"}.items():
            monkeypatch.setenv(key, value)

        class FakeBuilder:
            def __init__(self, *args, **kwargs):
                pass

            def build(self, sandbox, log_path):
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text("COMPILATION ERROR", encoding="utf-8")
                return BuildResult(log_path=log_path)

        recorded = {}

        class FakeGraph:
            def invoke(self, state, config=None):
                recorded["state"] = state
                return {"attempts": []}

        monkeypatch.setattr("update_workflow.builders.LocalBuilder", FakeBuilder)
        monkeypatch.setattr(cli, "classify_log", lambda _path: "COMPILATION_FAILURE")
        monkeypatch.setattr(cli, "build_graph", lambda *a, **k: FakeGraph())

        def run(bump, *, jars=object(), pipeline="BASELINE_API_DIFF"):
            monkeypatch.setenv("PIPELINE", pipeline)
            monkeypatch.setattr(cli, "detect_bump", lambda *a, **k: bump)
            monkeypatch.setattr(cli, "resolve_jars", lambda *a, **k: jars)
            args = cli._parser().parse_args(["fix", "-C", str(project)])
            cli._run_fix(args)
            return recorded["state"]

        return run

    def test_a_bom_bump_downgrades_because_there_is_no_jar(self, driver):
        bump = DependencyBump("com.example", "bom", "1.0", "2.0", kind="bom")

        assert driver(bump)["pipelineName"] == "BASELINE"

    def test_unresolvable_jars_downgrade(self, driver):
        bump = DependencyBump("com.example", "lib", "1.0", "2.0")

        assert driver(bump, jars=None)["pipelineName"] == "BASELINE"

    def test_the_modifiers_survive_the_downgrade(self, driver):
        bump = DependencyBump("com.example", "lib", "1.0", "2.0")

        state = driver(bump, jars=None, pipeline="BASELINE_COT_API_DIFF_BUGGY")

        assert state["pipelineName"] == "BASELINE_COT_BUGGY"

    def test_resolvable_jars_keep_the_api_diff(self, driver):
        bump = DependencyBump("com.example", "lib", "1.0", "2.0")

        assert driver(bump)["pipelineName"] == "BASELINE_API_DIFF"

    def test_a_pipeline_without_the_diff_is_recorded_as_is(self, driver):
        bump = DependencyBump("com.example", "lib", "1.0", "2.0")

        assert driver(bump, pipeline="BASELINE_COT")["pipelineName"] == "BASELINE_COT"
