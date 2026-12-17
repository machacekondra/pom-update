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
    # One prompt for the whole failing set; the rest stay per file.
    assert (patch_folder / "prompts" / "repair_prompt.txt").is_file()
    assert (patch_folder / "responses" / "repair_model_response.txt").is_file()
    assert (patch_folder / "responses" / f"{stem}_response.txt").is_file()
    assert (patch_folder / "original" / stem).read_text(encoding="utf-8") == SOURCE
    assert "renamedMethod" in (patch_folder / "updated" / stem).read_text(encoding="utf-8")
    # Both snapshots are needed for the benchmark's error metrics.
    assert (patch_folder / "files" / "prefix_Files.txt").is_file()
    assert (patch_folder / "files" / "postfix_Files.txt").is_file()


def test_same_named_classes_keep_separate_artifacts(tmp_path, case, stub):
    """Two Client.java in different packages must not share a diff.

    The prompt is now shared -- the whole failing set goes to the model at
    once -- but everything keyed per file still has to stay apart, because
    the harness computes its error metrics from those.
    """
    state, project, patch_folder = case
    _write_source(project, "com/example/other", "Client.java", SOURCE)
    Path(state["logFilePath"]).write_text(
        FAILING_LOG
        + "[ERROR] /project/src/main/java/com/example/other/Client.java:[5,15] cannot find symbol\n",
        encoding="utf-8",
    )
    stub["set_model"](
        "src/main/java/com/example/Client.java\n" + SEARCH_REPLACE + "\n\n"
        "src/main/java/com/example/other/Client.java\n" + SEARCH_REPLACE)

    compilation.repair_compilation(state)

    for folder in ("diffs", "updated", "original"):
        names = sorted(path.name for path in (patch_folder / folder).iterdir())
        assert len(names) == 2, (folder, names)
        assert any("com_example_other" in name for name in names), (folder, names)
    # One call for the set, not one per file.
    assert len(stub["prompts"]) == 1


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


def test_a_bail_out_part_way_leaves_no_half_applied_patch(case, stub, monkeypatch):
    """One bad response must not strand the files already patched.

    The sources were written as each file came back from the model, so an
    abort on a later file -- no code block here -- left the earlier ones
    rewritten on disk under a category saying nothing was repaired. Those
    edits were never built, never committed, and in the CLI showed up as a
    diff over a build that still failed.
    """
    state, project, _ = case
    _write_source(project, "com/example/other", "Client.java", SOURCE)
    Path(state["logFilePath"]).write_text(
        FAILING_LOG
        + "[ERROR] /project/src/main/java/com/example/other/Client.java:[5,15] cannot find symbol\n",
        encoding="utf-8",
    )

    # The first file comes back with a usable patch, the second does not.
    stub["set_model"]("")  # sets the build log the stubbed builder would write
    replies = iter([f"```java\n{PATCHED}```", "sorry, no idea"])
    monkeypatch.setattr(compilation, "request_model",
                        lambda _prompt_path: next(replies))

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "ERROR_MODEL_RESPONSE"
    assert stub["builds"] == 0
    for package in ("com/example", "com/example/other"):
        source = project / "src/main/java" / package / "Client.java"
        assert source.read_text(encoding="utf-8") == SOURCE, package


def test_every_patched_file_is_written_once_the_whole_set_succeeds(case, stub):
    state, project, _ = case
    _write_source(project, "com/example/other", "Client.java", SOURCE)
    Path(state["logFilePath"]).write_text(
        FAILING_LOG
        + "[ERROR] /project/src/main/java/com/example/other/Client.java:[5,15] cannot find symbol\n",
        encoding="utf-8",
    )
    stub["set_model"](
        "src/main/java/com/example/Client.java\n" + SEARCH_REPLACE + "\n\n"
        "src/main/java/com/example/other/Client.java\n" + SEARCH_REPLACE)

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "BUILD_SUCCESS"
    for package in ("com/example", "com/example/other"):
        source = project / "src/main/java" / package / "Client.java"
        assert "renamedMethod" in source.read_text(encoding="utf-8"), package


def test_the_java_version_repair_refuses_local_mode_instead_of_using_docker(case):
    """It can only work by rebuilding in a container.

    Under local build mode it used to call Docker directly anyway, pulling an
    image a developer repairing their own checkout never asked for. Saying so
    is better than doing it: the graph turns the error into REPAIR_ERROR and
    the message reaches the attempt record.
    """
    from update_workflow.repairs import java_version

    state, _, _ = case
    assert state["buildMode"] == "local"

    with pytest.raises(RuntimeError, match="--maven-image"):
        java_version.repair_java_version(state)


def test_java_version_failure_reports_required_jdk_for_chosen_image(case):
    from update_workflow.repairs import java_version

    state, _, _ = case
    state.update(buildMode="container", mavenImage="maven:java17")
    Path(state["logFilePath"]).write_text("class file has wrong version 65.0, should be 61.0\n")

    with pytest.raises(RuntimeError, match=r"requires Java 21.*--maven-image.*maven:java17"):
        java_version.repair_java_version(state)


class TestTheApiDiffIsBestEffort:
    """It used to be opt-in, and fatal when it found nothing.

    Under an `*_API_DIFF` pipeline a file japicmp had nothing to say about
    returned the terminal category `NOT_APIDIFF` and killed the case. That is
    sensible when the point is to score only the cases the diff explains, and
    wrong for a tool meant to repair the build. The analysis now runs when it
    can and the repair proceeds either way.
    """

    def test_a_helper_failure_does_not_stop_the_repair(self, case, stub, monkeypatch):
        state, project, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")
        monkeypatch.setattr(compilation, "extract_spoon_japicmp",
                            lambda _state: (_ for _ in ()).throw(RuntimeError("no jar")))

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "BUILD_SUCCESS"
        assert "renamedMethod" in (project / "src/main/java/com/example/Client.java").read_text()

    def test_a_file_with_no_api_change_is_still_repaired(self, case, stub, monkeypatch):
        """This is the case that used to return NOT_APIDIFF and stop."""
        state, project, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")
        # The helper ran and resolved the errors, but attached no apiChanges.
        monkeypatch.setattr(compilation, "extract_spoon_japicmp", lambda s: {
            "files": {"/project/src/main/java/com/example/Client.java": [
                {"errorMessage": "[ERROR] cannot find symbol",
                 "additionalInfo": "", "clientLinePosition": "5"}
            ]}
        })

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "BUILD_SUCCESS"
        assert "NOT_APIDIFF" not in str(delta)

    def test_api_changes_reach_the_prompt_without_being_asked_for(self, case, stub, monkeypatch):
        state, _, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")
        monkeypatch.setattr(compilation, "extract_spoon_japicmp", lambda s: {
            "files": {"/project/src/main/java/com/example/Client.java": [
                {"errorMessage": "[ERROR] cannot find symbol", "additionalInfo": "",
                 "clientLinePosition": "5", "constructType": "Method",
                 "apiChanges": [{"element": "removedMethod", "action": "REMOVED"}]}
            ]}
        })

        compilation.repair_compilation(state)

        assert "Method removedMethod has been REMOVED" in stub["prompts"][0]


SEARCH_REPLACE = """\
<<<<<<< SEARCH
        Helper.removedMethod();
=======
        Helper.renamedMethod();
>>>>>>> REPLACE"""


class TestSearchReplaceEdits:
    """Targeted edits instead of handing back the whole class."""

    def test_an_edit_is_applied_to_the_source(self, case, stub):
        state, project, _ = case
        stub["set_model"](SEARCH_REPLACE)

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "BUILD_SUCCESS"
        source = (project / "src/main/java/com/example/Client.java").read_text()
        assert "renamedMethod" in source
        # Everything else is untouched, which whole-file replies cannot promise.
        assert source.startswith("package com.example;")
        assert "public class Client {" in source

    def test_a_whole_class_reply_is_still_accepted(self, case, stub):
        """Models that ignore the format must not break the repair."""
        state, project, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "BUILD_SUCCESS"
        assert "renamedMethod" in (project / "src/main/java/com/example/Client.java").read_text()

    def test_an_elided_whole_class_is_discarded_not_written(self, case, stub):
        """The failure the edit format exists to prevent.

        Writing this truncates the file; the build then fails and the case is
        scored as a model that could not repair it, when the source was
        corrupted here instead.
        """
        state, project, _ = case
        stub["set_model"](
            "```java\npublic class Client {\n"
            "    // ... rest of the class unchanged\n}\n```")

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "ERROR_MODEL_RESPONSE"
        assert stub["builds"] == 0
        assert (project / "src/main/java/com/example/Client.java").read_text() == SOURCE

    def test_an_unmatched_edit_is_retried_with_the_reason(self, case, stub, monkeypatch):
        state, project, _ = case
        stub["set_model"]("")
        replies = iter([
            "<<<<<<< SEARCH\n        Helper.neverExisted();\n=======\n        x();\n>>>>>>> REPLACE",
            SEARCH_REPLACE,
        ])
        asked: list[str] = []

        def fake_request_model(prompt_path):
            asked.append(Path(prompt_path).read_text(encoding="utf-8"))
            return next(replies)

        monkeypatch.setattr(compilation, "request_model", fake_request_model)

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "BUILD_SUCCESS"
        assert len(asked) == 2
        assert "does not appear in the file" in asked[1]
        assert "renamedMethod" in (project / "src/main/java/com/example/Client.java").read_text()

    def test_edits_that_never_match_do_not_corrupt_the_file(self, case, stub):
        state, project, _ = case
        stub["set_model"](
            "<<<<<<< SEARCH\n        Helper.neverExisted();\n=======\n        x();\n>>>>>>> REPLACE")

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "ERROR_MODEL_RESPONSE"
        assert "does not appear in the file" in delta["lastError"]
        assert (project / "src/main/java/com/example/Client.java").read_text() == SOURCE

    def test_the_retry_prompt_is_kept_as_an_artifact(self, case, stub, monkeypatch):
        state, _, patch_folder = case
        stub["set_model"]("")
        replies = iter([
            "<<<<<<< SEARCH\n        nope();\n=======\n        x();\n>>>>>>> REPLACE",
            SEARCH_REPLACE,
        ])
        monkeypatch.setattr(compilation, "request_model",
                            lambda p: next(replies))

        compilation.repair_compilation(state)

        names = sorted(path.name for path in (patch_folder / "prompts").iterdir())
        assert any("_retry1_prompt.txt" in name for name in names), names


class TestRepairingSeveralFilesAtOnce:
    """The failing set goes to the model in one call.

    One call per file meant the call fixing an interface could not see the
    call fixing its implementors, and nothing stopped the two patches from
    contradicting each other -- which the single rebuild afterwards then
    reported as a failure of the repair rather than of how it was split.
    """

    @pytest.fixture
    def two_files(self, case):
        state, project, patch_folder = case
        _write_source(project, "com/example/other", "Caller.java", SOURCE)
        Path(state["logFilePath"]).write_text(
            FAILING_LOG
            + "[ERROR] /project/src/main/java/com/example/other/Caller.java:[5,15] cannot find symbol\n",
            encoding="utf-8",
        )
        return state, project, patch_folder

    def test_both_files_are_in_one_prompt(self, two_files, stub):
        state, _, _ = two_files
        stub["set_model"]("src/main/java/com/example/Client.java\n" + SEARCH_REPLACE)

        compilation.repair_compilation(state)

        assert len(stub["prompts"]) == 1
        prompt = stub["prompts"][0]
        assert "com/example/Client.java" in prompt
        assert "com/example/other/Caller.java" in prompt
        assert "must end up consistent with each other" in prompt

    def test_edits_are_routed_to_the_file_each_names(self, two_files, stub):
        state, project, _ = two_files
        stub["set_model"](
            "src/main/java/com/example/other/Caller.java\n" + SEARCH_REPLACE)

        compilation.repair_compilation(state)

        assert "renamedMethod" in (
            project / "src/main/java/com/example/other/Caller.java").read_text()
        # The file the model did not name is untouched.
        assert "removedMethod" in (
            project / "src/main/java/com/example/Client.java").read_text()

    def test_a_run_of_blocks_continues_the_last_named_file(self, two_files, stub):
        state, project, _ = two_files
        stub["set_model"](
            "src/main/java/com/example/other/Caller.java\n"
            + SEARCH_REPLACE + "\n\n"
            + "<<<<<<< SEARCH\npublic class Client {\n=======\npublic class Caller {\n>>>>>>> REPLACE")

        compilation.repair_compilation(state)

        caller = (project / "src/main/java/com/example/other/Caller.java").read_text()
        assert "renamedMethod" in caller
        assert "public class Caller {" in caller

    def test_a_path_we_did_not_offer_is_refused(self, two_files, stub):
        """A model must not be able to name a file and have us write to it."""
        state, project, _ = two_files
        outside = project.parent / "Outside.java"
        outside.write_text(SOURCE, encoding="utf-8")
        stub["set_model"]("../Outside.java\n" + SEARCH_REPLACE)

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "ERROR_MODEL_RESPONSE"
        assert outside.read_text(encoding="utf-8") == SOURCE

    def test_a_whole_class_reply_is_ambiguous_with_several_files(self, two_files, stub):
        """Which of the two is it? Refuse rather than guess."""
        state, project, _ = two_files
        stub["set_model"](f"```java\n{PATCHED}```")

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "ERROR_MODEL_RESPONSE"
        assert "removedMethod" in (
            project / "src/main/java/com/example/Client.java").read_text()


class TestTheCallerMapReachesThePrompt:
    """The helper reports who else in the project uses each failing file.

    Java being statically typed, a breaking change usually breaks the callers
    too, so they are already in the error log and already in the prompt. The
    ones this covers are the callers that still compile -- invisible to the
    error log, and exactly what a repair breaks without noticing.
    """

    def helper(self, *references):
        return lambda _state: {
            "files": {"/project/src/main/java/com/example/Client.java": [
                {"errorMessage": "[ERROR] cannot find symbol", "additionalInfo": "",
                 "clientLinePosition": "5"}
            ]},
            "references": {
                "/project/src/main/java/com/example/Client.java": list(references)},
        }

    def test_a_reference_is_shown_with_a_project_relative_path(self, case, stub, monkeypatch):
        state, project, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")
        monkeypatch.setattr(compilation, "extract_spoon_japicmp", self.helper(
            {"relation": "uses", "member": "com.example.Engine.run() : void",
             "file": str(project / "src/main/java/com/example/Engine.java")}))

        compilation.repair_compilation(state)

        assert ("src/main/java/com/example/Engine.java: com.example.Engine.run() "
                ": void uses it") in stub["prompts"][0]

    def test_the_model_is_told_to_stay_compatible(self, case, stub, monkeypatch):
        state, project, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")
        monkeypatch.setattr(compilation, "extract_spoon_japicmp", self.helper(
            {"relation": "implements", "member": "com.example.Sub",
             "file": str(project / "src/main/java/com/example/Sub.java")}))

        compilation.repair_compilation(state)

        assert "Stay compatible with the uses listed" in stub["prompts"][0]

    def test_a_helper_that_reports_none_adds_no_section(self, case, stub, monkeypatch):
        """Older helper jars have no `references` key at all."""
        state, _, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")
        monkeypatch.setattr(compilation, "extract_spoon_japicmp", lambda s: {
            "files": {"/project/src/main/java/com/example/Client.java": [
                {"errorMessage": "x", "additionalInfo": "", "clientLinePosition": "5"}]}})

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "BUILD_SUCCESS"
        assert "still compile and use" not in stub["prompts"][0]

    def test_the_list_is_capped(self, case, stub, monkeypatch):
        """A widely used class must not crowd the source out of the prompt."""
        state, project, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")
        monkeypatch.setattr(compilation, "extract_spoon_japicmp", self.helper(*[
            {"relation": "uses", "member": f"com.example.C{n}.run()",
             "file": str(project / f"src/main/java/com/example/C{n}.java")}
            for n in range(100)]))

        compilation.repair_compilation(state)

        listed = stub["prompts"][0].count(" uses it")
        assert listed == compilation.MAX_USED_BY_LINES

    def test_a_path_outside_the_project_keeps_its_name(self, case, stub, monkeypatch):
        state, _, _ = case
        stub["set_model"](f"```java\n{PATCHED}```")
        monkeypatch.setattr(compilation, "extract_spoon_japicmp", self.helper(
            {"relation": "uses", "member": "other.Thing.f()", "file": "/somewhere/Thing.java"}))

        compilation.repair_compilation(state)

        assert "Thing.java: other.Thing.f() uses it" in stub["prompts"][0]


class TestPartialPatchesSurviveTheRetry:
    """The retry asks only about the blocks that failed.

    Each round used to be applied to the pristine sources, so the edits that
    landed in round one were dropped when round two came back with only the
    corrected ones -- and the rebuild then compiled a tree holding half the
    repair, which the harness scored as the model's failure.
    """

    @pytest.fixture
    def two_files(self, case):
        state, project, patch_folder = case
        _write_source(project, "com/example/other", "Caller.java", SOURCE)
        Path(state["logFilePath"]).write_text(
            FAILING_LOG
            + "[ERROR] /project/src/main/java/com/example/other/Caller.java:[5,15] cannot find symbol\n",
            encoding="utf-8",
        )
        return state, project, patch_folder

    def test_an_edit_from_the_first_round_is_kept(self, two_files, stub, monkeypatch):
        state, project, _ = two_files
        good = "src/main/java/com/example/Client.java\n" + SEARCH_REPLACE
        bad = ("src/main/java/com/example/other/Caller.java\n"
               "<<<<<<< SEARCH\n        Helper.notInTheFile();\n"
               "=======\n        Helper.renamedMethod();\n>>>>>>> REPLACE")
        fixed = "src/main/java/com/example/other/Caller.java\n" + SEARCH_REPLACE

        stub["set_model"]("")
        replies = iter([f"{good}\n\n{bad}", fixed])
        monkeypatch.setattr(compilation, "request_model", lambda _p: next(replies))

        delta = compilation.repair_compilation(state)

        assert delta["failureCategory"] == "BUILD_SUCCESS"
        # The retried edit lands, and so does the one from round one.
        assert "renamedMethod" in (
            project / "src/main/java/com/example/other/Caller.java").read_text()
        assert "renamedMethod" in (
            project / "src/main/java/com/example/Client.java").read_text()


def test_an_error_path_with_no_source_file_does_not_sink_the_attempt(case, stub):
    """Raising here turned one unplaceable path into terminal REPAIR_ERROR."""
    state, project, _ = case
    Path(state["logFilePath"]).write_text(
        FAILING_LOG
        + "[ERROR] /project/src/main/java/com/example/Ghost.java:[3,1] cannot find symbol\n",
        encoding="utf-8",
    )
    stub["set_model"]("src/main/java/com/example/Client.java\n" + SEARCH_REPLACE)

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "BUILD_SUCCESS"
    assert "renamedMethod" in (
        project / "src/main/java/com/example/Client.java").read_text()


def test_a_patch_that_adds_errors_is_reverted(case, stub):
    """The prefix/postfix snapshots were collected and never read.

    A patch leaving more compiler errors than it found is not progress, and
    keeping it meant the next attempt started from a tree the repair had
    made worse.
    """
    state, project, _ = case
    worse = FAILING_LOG + "".join(
        f"[ERROR] /project/src/main/java/com/example/Client.java:[{line},1] broken\n"
        for line in range(10, 20)
    )
    stub["set_model"](f"```java\n{PATCHED}```", log=worse)

    delta = compilation.repair_compilation(state)

    assert "reverted" in delta["lastError"]
    # The tree the next step sees is the one that was merely broken.
    assert (project / "src/main/java/com/example/Client.java").read_text() == SOURCE


def test_a_reverted_patch_does_not_end_the_case(case, stub):
    """NOT_REPAIRED is terminal, so returning it here would spend the whole
    remaining budget on one bad sample. The tree is back where the attempt
    found it, so the next attempt can simply ask again."""
    from update_workflow.graph import TERMINAL_CATEGORIES

    state, _, _ = case
    worse = FAILING_LOG + "".join(
        f"[ERROR] /project/src/main/java/com/example/Client.java:[{line},1] broken\n"
        for line in range(10, 20)
    )
    stub["set_model"](f"```java\n{PATCHED}```", log=worse)

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "COMPILATION_FAILURE"
    assert delta["failureCategory"] not in TERMINAL_CATEGORIES
    # Same repair episode: the next attempt must not cut a fresh branch.
    assert delta["previousFailureCategory"] == delta["failureCategory"]


def test_a_patch_that_removes_errors_is_kept(case, stub):
    state, project, _ = case
    better = FAILING_LOG  # same single error, not more
    stub["set_model"](f"```java\n{PATCHED}```", log=better)

    delta = compilation.repair_compilation(state)

    assert delta["failureCategory"] == "COMPILATION_FAILURE"
    assert "renamedMethod" in (
        project / "src/main/java/com/example/Client.java").read_text()


def test_the_prompt_budget_names_the_files_it_left_out(case, stub, monkeypatch):
    """One call carried every failing file in full, with no ceiling at all."""
    state, project, _ = case
    monkeypatch.setattr(compilation, "MAX_PROMPT_FILES", 2)
    extra = "".join(
        f"[ERROR] /project/src/main/java/com/example/F{index}.java:[5,15] cannot find symbol\n"
        for index in range(4)
    )
    for index in range(4):
        _write_source(project, "com/example", f"F{index}.java", SOURCE)
    Path(state["logFilePath"]).write_text(FAILING_LOG + extra, encoding="utf-8")
    stub["set_model"]("src/main/java/com/example/Client.java\n" + SEARCH_REPLACE)

    compilation.repair_compilation(state)

    prompt = stub["prompts"][0]
    assert "did not fit in one request" in prompt
    # Still snapshotted in full: the metrics cover the whole failing set.
    files = (Path(state["patchFolder"]) / "files" / "prefix_Files.txt").read_text()
    assert len(files.strip().splitlines()) == 5
