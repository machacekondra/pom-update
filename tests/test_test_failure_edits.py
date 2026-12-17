"""Applying a model's test-repair edits.

The test repair used to reject a whole reply over a single unmatched SEARCH
section, with no retry, while the compilation repair kept what applied and
asked again. Both paths are model-driven and fail the same way, so they get
the same treatment.
"""

from pathlib import Path

import pytest

from update_workflow.builders import BuildResult
from update_workflow.repairs import test_failure

POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
<dependencies>
  <dependency><groupId>example</groupId><artifactId>bump</artifactId><version>2.0</version></dependency>
</dependencies>
</project>
"""
SOURCE = """\
package com.example;

public class Widget {
    public int size() {
        return 1;
    }
}
"""
FAILING_LOG = (
    "[ERROR] Tests run: 1, Failures: 1\n"
    "[ERROR] com.example.WidgetTest.checks:12 expected:<2> but was:<1>\n"
)


TEST_SOURCE = """\
package com.example;

public class WidgetTest {
    public void checks() {
        new Widget().size();
    }
}
"""


@pytest.fixture
def case(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / "src/main/java/com/example").mkdir(parents=True)
    (project / "src/main/java/com/example/Widget.java").write_text(SOURCE, encoding="utf-8")
    (project / "src/test/java/com/example").mkdir(parents=True)
    (project / "src/test/java/com/example/WidgetTest.java").write_text(
        TEST_SOURCE, encoding="utf-8")
    (project / "pom.xml").write_text(POM, encoding="utf-8")
    log = tmp_path / "maven.log"
    log.write_text(FAILING_LOG, encoding="utf-8")
    patch_folder = tmp_path / "patch1"
    patch_folder.mkdir()

    state = {
        "pipeline": {"clientFolder": str(project)},
        "patchFolder": str(patch_folder),
        "logFilePath": str(log),
        "breakingUpdate": {"updatedDependency": {
            "dependencyGroupID": "example", "dependencyArtifactID": "bump",
            "previousVersion": "1.0", "newVersion": "2.0",
        }},
        "buildMode": "local",
        "attemptNumber": 1,
    }
    for name in ("prepare", "new_branch", "commit_changes"):
        monkeypatch.setattr(test_failure, name, lambda *args, **kwargs: None)

    builds: list[Path] = []

    def builder_for(_state):
        class Builder:
            def build(self, _project, output):
                builds.append(output)
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text("[INFO] BUILD SUCCESS\n", encoding="utf-8")
                return BuildResult(log_path=output)
        return Builder()

    monkeypatch.setattr(test_failure, "builder_for", builder_for)
    return state, project, patch_folder, builds


def _replies(monkeypatch, *responses):
    asked: list[str] = []
    answers = iter(responses)

    def model(prompt_path: Path) -> str:
        asked.append(Path(prompt_path).read_text(encoding="utf-8"))
        return next(answers)

    monkeypatch.setattr(test_failure, "request_model", model)
    return asked


SOURCE_EDIT = (
    "src/main/java/com/example/Widget.java\n"
    "<<<<<<< SEARCH\n        return 1;\n=======\n        return 2;\n>>>>>>> REPLACE"
)
BAD_EDIT = (
    "pom.xml\n"
    "<<<<<<< SEARCH\n<notInThisFile/>\n=======\n<stillNot/>\n>>>>>>> REPLACE"
)


def test_an_edit_that_applies_is_kept_when_another_one_misses(case, monkeypatch):
    state, project, _, builds = case
    asked = _replies(monkeypatch, f"{SOURCE_EDIT}\n\n{BAD_EDIT}", "nothing further")

    delta = test_failure.repair_test_failure(state)

    assert len(asked) == 2, "the unmatched block should be asked about again"
    assert "does not appear in the file" in asked[1]
    assert delta["failureCategory"] == "BUILD_SUCCESS"
    assert "return 2;" in (project / "src/main/java/com/example/Widget.java").read_text()
    assert len(builds) == 1


def test_a_reply_with_nothing_usable_is_still_rejected(case, monkeypatch):
    state, project, _, builds = case
    _replies(monkeypatch, BAD_EDIT, BAD_EDIT)

    delta = test_failure.repair_test_failure(state)

    assert delta["failureCategory"] == "ERROR_MODEL_RESPONSE"
    assert "does not appear in the file" in delta["lastError"]
    assert (project / "src/main/java/com/example/Widget.java").read_text() == SOURCE
    assert not builds


def test_a_refused_pom_edit_is_explained_on_the_retry(case, monkeypatch):
    """A policy refusal is not about a block, so the retry has to describe it."""
    state, project, _, _ = case
    outside = ("pom.xml\n<<<<<<< SEARCH\n</dependencies>\n=======\n"
               "</dependencies>\n<modules><module>evil</module></modules>\n>>>>>>> REPLACE")
    asked = _replies(monkeypatch, outside, SOURCE_EDIT)

    delta = test_failure.repair_test_failure(state)

    assert len(asked) == 2
    assert "POM edits must stay within allowed version changes" in asked[1]
    assert delta["failureCategory"] == "BUILD_SUCCESS"
    assert (project / "pom.xml").read_text() == POM
    assert "return 2;" in (project / "src/main/java/com/example/Widget.java").read_text()


def test_the_before_after_and_diff_of_each_edit_are_kept(case, monkeypatch):
    """Only the prompt and the raw reply were stored, so the one thing a
    reader wants from a patch folder had to be dug out of Git."""
    state, _, patch_folder, _ = case
    _replies(monkeypatch, SOURCE_EDIT)

    test_failure.repair_test_failure(state)

    stem = "src_main_java_com_example_Widget.java"
    assert (patch_folder / "original" / stem).read_text() == SOURCE
    assert "return 2;" in (patch_folder / "updated" / stem).read_text()
    diff = (patch_folder / "diffs" / f"{stem}_diff.txt").read_text()
    assert "-        return 1;" in diff and "+        return 2;" in diff


def test_poms_cannot_spend_the_whole_file_budget(tmp_path, monkeypatch):
    """A large root POM used to leave nothing for the failing source."""
    project = tmp_path / "project"
    (project / "src/main/java/com/example").mkdir(parents=True)
    (project / "src/main/java/com/example/Widget.java").write_text(SOURCE, encoding="utf-8")
    padding = "<!-- " + "x" * test_failure.MAX_POM_CHARS + " -->\n"
    (project / "pom.xml").write_text(POM.replace("<dependencies>", padding + "<dependencies>"),
                                     encoding="utf-8")

    editable, _tests, skipped = test_failure._repair_files(project, ["com.example.Widget"])

    assert "pom.xml" in skipped, "the oversized POM is the one that should give way"
    assert "src/main/java/com/example/Widget.java" in editable


def test_build_output_is_not_walked(tmp_path):
    project = tmp_path / "project"
    (project / "target/generated/src/main/java/com/example").mkdir(parents=True)
    (project / "target/generated/src/main/java/com/example/Widget.java").write_text(
        SOURCE, encoding="utf-8")
    (project / "src/main/java/com/example").mkdir(parents=True)
    (project / "src/main/java/com/example/Widget.java").write_text(SOURCE, encoding="utf-8")

    found = test_failure._java_sources(project)

    assert found == [project / "src/main/java/com/example/Widget.java"]


def test_the_commit_message_names_the_repair_attempt_not_the_retry(case, monkeypatch):
    state, project, _, _ = case
    state["attemptNumber"] = 3
    messages: list[str] = []
    monkeypatch.setattr(test_failure, "commit_changes",
                        lambda _project, message: messages.append(message))
    _replies(monkeypatch, f"{SOURCE_EDIT}\n\n{BAD_EDIT}", "nothing further")

    test_failure.repair_test_failure(state)

    assert messages == ["Test failure repair attempt 3"]


def test_an_explanation_from_the_first_round_survives_the_retry(case, monkeypatch):
    state, _project, _, _ = case
    state["captureAttemptDetails"] = True
    _replies(monkeypatch,
             f"{SOURCE_EDIT}\n\n{BAD_EDIT}\nREPAIR_NOTE=Widget now returns two.",
             "nothing further")

    delta = test_failure.repair_test_failure(state)

    assert delta["repairNotes"] == ["Model explanation: Widget now returns two."]
