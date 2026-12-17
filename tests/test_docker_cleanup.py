"""Removing the images a case commits.

Each rebuild in Docker mode commits a new image on top of the last. Nothing
removed any of them, and because every one is a child layer of the one
before, the reproduction image the batch runner *does* delete had dependent
children and the delete degraded to a warning -- so a long run leaked the
whole chain, not just the intermediates.
"""

import subprocess

import pytest

from update_workflow import docker


@pytest.fixture
def commands(monkeypatch):
    issued: list[list[str]] = []
    replies: dict[str, str] = {}

    def fake_run(command, **kwargs):
        issued.append(command)
        key = " ".join(command[:3])
        return subprocess.CompletedProcess(command, 0, replies.get(key, ""), "")

    monkeypatch.setattr(docker, "run", fake_run)
    return issued, replies


def test_a_label_value_with_a_space_stays_one_label(tmp_path):
    """`--change` takes a Dockerfile line: unquoted, a space would start a
    second label rather than continue the first."""
    assert docker.case_label("my case") == 'LABEL "io.github.update-workflow.case"="my case"'


def test_the_case_is_taken_from_the_directory_holding_the_checkout(tmp_path):
    project = tmp_path / "abc123commit" / "my-project"
    project.mkdir(parents=True)

    assert docker.case_id(project) == "abc123commit"


def test_a_committed_image_is_labelled_with_its_case(tmp_path, commands):
    issued, replies = commands
    replies["docker create example:image"] = "container-id"
    replies["docker commit --change"] = "sha256:new"
    project = tmp_path / "abc123" / "project"
    project.mkdir(parents=True)

    assert docker.commit_project_to_image("example:image", project) == "sha256:new"

    commit = next(c for c in issued if c[1] == "commit")
    assert docker.case_label("abc123") in commit


def test_the_java_version_image_is_labelled_too(tmp_path, commands, monkeypatch):
    issued, replies = commands
    monkeypatch.setenv("JAVA_BASE_IMAGE", "example:base")
    replies["docker image inspect"] = ""
    replies["docker create --workdir"] = "container-id"
    project = tmp_path / "abc123" / "project"
    project.mkdir(parents=True)

    docker.create_java_version_image(project, "Java 21")

    commit = next(c for c in issued if c[1] == "commit")
    assert docker.case_label("abc123") in commit


def test_images_are_removed_newest_first(commands):
    issued, replies = commands
    # `docker images` reports newest first, and that is the only order that
    # works: a parent cannot go before its child.
    replies["docker images --filter"] = "sha256:third\nsha256:second\nsha256:first\n"

    docker.remove_case_images("abc123")

    listed = next(c for c in issued if c[1] == "images")
    assert f"label={docker.CASE_LABEL}=abc123" in listed
    removed = next(c for c in issued if c[1:3] == ["image", "rm"])
    assert removed[-3:] == ["sha256:third", "sha256:second", "sha256:first"]


def test_nothing_is_removed_when_the_case_has_no_images(commands):
    issued, replies = commands
    replies["docker images --filter"] = "\n"

    docker.remove_case_images("abc123")

    assert not any(command[1:3] == ["image", "rm"] for command in issued)


def test_an_empty_case_is_not_a_wildcard(commands):
    """A blank label value would match nothing -- or, worse, everything."""
    issued, _ = commands

    docker.remove_case_images("")

    assert issued == []
