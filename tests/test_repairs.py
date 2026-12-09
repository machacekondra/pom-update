"""The compilation repair itself, with the model and the build stubbed out.

This is the path every benchmark number comes from, and it was the one part
of the package with no coverage at all: the graph tests stub the repairs out
entirely, so they prove routing works and say nothing about whether a repair
does what it claims.

Only two things are faked -- the LLM call and the Maven build. Git, the patch
folder bookkeeping, the error parsing and the source resolution are the real
implementations.
"""

from pathlib import Path

import pytest

from update_workflow.builders import BuildResult
from update_workflow.repairs import compilation

SOURCE = """\
package com.example;

public class Client {
    public void run() {
        Helper.removedMethod();
    }
}
"""

PATCHED = SOURCE.replace("removedMethod", "renamedMethod")

FAILING_LOG = """\
[INFO] Scanning for projects...
[ERROR] COMPILATION ERROR :
[ERROR] /project/src/main/java/com/example/Client.java:[5,15] cannot find symbol
  symbol:   method removedMethod()
[INFO] BUILD FAILURE
"""

PASSING_LOG = "[INFO] BUILD SUCCESS\n"


def _write_source(project: Path, package_dir: str, name: str, text: str) -> Path:
    path = project / "src" / "main" / "java" / package_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def case(tmp_path):
    """A project, a failing log, and the state the graph would hand a repair."""
    project = tmp_path / "project"
    project.mkdir()
    _write_source(project, "com/example", "Client.java", SOURCE)

    log_path = tmp_path / "maven.log"
    log_path.write_text(FAILING_LOG, encoding="utf-8")

    patch_folder = tmp_path / "patches" / "patch1"
    patch_folder.mkdir(parents=True)

    state = {
        "pipeline": {
            "clientFolder": str(project),
            "outPutPatchFolder": str(tmp_path / "patches"),
            "libraryName": "com.example",
            "baseVersion": "1.0",
            "newVersion": "2.0",
        },
        "breakingUpdate": {
            "breakingCommit": "local",
            "updatedDependency": {
                "dependencyGroupID": "com.example",
                "dependencyArtifactID": "helper",
                "previousVersion": "1.0",
                "newVersion": "2.0",
            },
        },
        "buildMode": "local",
        "logFilePath": str(log_path),
        "patchFolder": str(patch_folder),
        "failureCategory": "COMPILATION_FAILURE",
        "attemptNumber": 1,
    }
    return state, project, patch_folder


@pytest.fixture
def stub(monkeypatch):
    """Stub the LLM and the build; record what each was asked for."""
    calls = {"prompts": [], "builds": 0}

    def fake_builder(state):
        class Builder:
            def build(self, project, log_path):
                calls["builds"] += 1
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(calls["log"], encoding="utf-8")
                return BuildResult(log_path=log_path)

        return Builder()

    def set_model(reply, log=PASSING_LOG):
        calls["log"] = log

        def fake_request_model(prompt_path):
            calls["prompts"].append(Path(prompt_path).read_text(encoding="utf-8"))
            return reply

        monkeypatch.setattr(compilation, "request_model", fake_request_model)

    monkeypatch.setattr(compilation, "builder_for", fake_builder)
    calls["set_model"] = set_model
    return calls


def test_a_successful_patch_is_applied_and_the_case_rebuilt(case, stub):
    state, project, patch_folder = case
    stub["set_model"](f"Here you go:\n```java\n{PATCHED}```")

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "BUILD_SUCCESS"
    source = project / "src/main/java/com/example/Client.java"
    assert "renamedMethod" in source.read_text(encoding="utf-8")
    assert stub["builds"] == 1
    # The new log must be carried forward, or the next attempt reclassifies
    # the stale one and loops on an already-fixed failure.
    assert delta["logFilePath"] == str(patch_folder / "output.log")


def test_the_prompt_carries_the_source_and_the_error(case, stub):
    state, _, _ = case
    stub["set_model"](f"```java\n{PATCHED}```")

    compilation.repair_compilation(state)

    prompt = stub["prompts"][0]
    assert "public class Client" in prompt
    assert "cannot find symbol" in prompt


def test_a_reply_without_a_code_block_is_not_applied(case, stub):
    state, project, _ = case
    stub["set_model"]("I cannot fix this, sorry.")

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "ERROR_MODEL_RESPONSE"
    source = project / "src/main/java/com/example/Client.java"
    assert source.read_text(encoding="utf-8") == SOURCE
    assert stub["builds"] == 0


def test_an_unchanged_patch_does_not_trigger_a_build(case, stub):
    """A model that echoes the input back has not repaired anything."""
    state, _, _ = case
    stub["set_model"](f"```java\n{SOURCE}```")

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "NOT_REPAIRED"
    assert stub["builds"] == 0


def test_a_log_with_no_errors_stops_before_calling_the_model(case, stub):
    state, _, _ = case
    Path(state["logFilePath"]).write_text("[INFO] nothing to see\n", encoding="utf-8")
    stub["set_model"](f"```java\n{PATCHED}```")

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "NOT_REPAIRED"
    assert stub["prompts"] == []


def test_artifacts_are_written_for_inspection(case, stub):
    state, _, patch_folder = case
    stub["set_model"](f"```java\n{PATCHED}```")

    compilation.repair_compilation(state)

    stem = "project_src_main_java_com_example_Client.java"
    assert (patch_folder / "prompts" / f"{stem}_prompt.txt").is_file()
    assert (patch_folder / "responses" / f"{stem}_model_response.txt").is_file()
    assert (patch_folder / "original" / stem).read_text(encoding="utf-8") == SOURCE
    assert "renamedMethod" in (patch_folder / "updated" / stem).read_text(encoding="utf-8")
    # Both snapshots are needed for the benchmark's error metrics.
    assert (patch_folder / "files" / "prefix_Files.txt").is_file()
    assert (patch_folder / "files" / "postfix_Files.txt").is_file()


def test_same_named_classes_keep_separate_artifacts(tmp_path, case, stub):
    """Two Client.java in different packages must not share a prompt or diff."""
    state, project, patch_folder = case
    _write_source(project, "com/example/other", "Client.java", SOURCE)
    Path(state["logFilePath"]).write_text(
        FAILING_LOG
        + "[ERROR] /project/src/main/java/com/example/other/Client.java:[5,15] cannot find symbol\n",
        encoding="utf-8",
    )
    stub["set_model"](f"```java\n{PATCHED}```")

    compilation.repair_compilation(state)

    prompts = sorted(path.name for path in (patch_folder / "prompts").iterdir())
    assert prompts == [
        "project_src_main_java_com_example_Client.java_prompt.txt",
        "project_src_main_java_com_example_other_Client.java_prompt.txt",
    ]
    assert len(stub["prompts"]) == 2


def test_the_repair_commits_on_its_own_branch(case, stub):
    """The pre-repair state has to stay recoverable from Git."""
    import subprocess

    state, project, _ = case
    stub["set_model"](f"```java\n{PATCHED}```")

    compilation.repair_compilation(state)

    branch = subprocess.run(
        ["git", "-C", str(project), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert branch == "repair_direct_compilation_failure_0"

    original = subprocess.run(
        ["git", "-C", str(project), "show",
         "original_status:src/main/java/com/example/Client.java"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "removedMethod" in original
