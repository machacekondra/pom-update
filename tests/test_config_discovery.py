"""Where configuration is found from.

These used to be anchored on `Path(__file__).parents[2]`, which is the
repository root only in a checkout. Installed, it resolved to a directory
inside the virtualenv, so a pip-installed run read no `.env` at all and
reported "No model configured" while standing next to one.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from update_workflow import config


@pytest.fixture
def unset_llm(monkeypatch):
    for name in ("LLM_TYPE", "LLM", "API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_env_file_is_found_in_the_project_itself(tmp_path, unset_llm, monkeypatch):
    monkeypatch.setattr(config, "CHECKOUT_ROOT", None)
    (tmp_path / ".env").write_text("LLM_TYPE=openai\nLLM=gpt-6-luna\n", encoding="utf-8")

    # The path, not just the values: a developer's own checkout usually has a
    # .env too, so asserting only that LLM_TYPE ended up set would pass even
    # if the search had ignored `start` entirely and read that one.
    assert config.env_file(tmp_path) == tmp_path / ".env"

    config.load_config(tmp_path)
    assert config.os.getenv("LLM_TYPE") == "openai"
    assert config.os.getenv("LLM") == "gpt-6-luna"


def test_env_file_is_found_in_a_parent_directory(tmp_path, unset_llm, monkeypatch):
    monkeypatch.setattr(config, "CHECKOUT_ROOT", None)
    (tmp_path / ".env").write_text("LLM_TYPE=anthropic\n", encoding="utf-8")
    module = tmp_path / "services" / "api"
    module.mkdir(parents=True)

    assert config.env_file(module) == tmp_path / ".env"

    config.load_config(module)
    assert config.os.getenv("LLM_TYPE") == "anthropic"


def test_the_environment_wins_over_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CHECKOUT_ROOT", None)
    monkeypatch.setenv("LLM_TYPE", "google")
    (tmp_path / ".env").write_text("LLM_TYPE=openai\n", encoding="utf-8")

    config.load_config(tmp_path)

    assert config.os.getenv("LLM_TYPE") == "google"


def test_no_env_file_anywhere_is_not_an_error(tmp_path, unset_llm, monkeypatch):
    monkeypatch.setattr(config, "CHECKOUT_ROOT", None)

    config.load_config(tmp_path)

    assert config.env_file(tmp_path) is None


def test_the_checkout_env_is_the_fallback(tmp_path, unset_llm, monkeypatch):
    """A benchmark run has no .env beside the case; the repo's one applies."""
    checkout = tmp_path / "repo"
    checkout.mkdir()
    (checkout / ".env").write_text("LLM_TYPE=openrouter\n", encoding="utf-8")
    monkeypatch.setattr(config, "CHECKOUT_ROOT", checkout)
    elsewhere = tmp_path / "somewhere" / "deep"
    elsewhere.mkdir(parents=True)

    assert config.env_file(elsewhere) == checkout / ".env"


def test_checkout_root_is_none_when_there_is_no_pyproject(monkeypatch, tmp_path):
    """The detection, not the value: an installed package has no checkout."""
    fake = tmp_path / "lib" / "python3.11" / "site-packages" / "update_workflow"
    fake.mkdir(parents=True)
    (fake / "config.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "__file__", str(fake / "config.py"))

    assert config._checkout_root() is None


def test_subprocess_env_adds_no_src_path_when_installed(monkeypatch):
    monkeypatch.setattr(config, "CHECKOUT_ROOT", None)
    monkeypatch.delenv("PYTHONPATH", raising=False)

    assert "PYTHONPATH" not in config.subprocess_env()


def test_subprocess_env_adds_src_in_a_checkout(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CHECKOUT_ROOT", tmp_path)
    monkeypatch.delenv("PYTHONPATH", raising=False)

    assert config.subprocess_env()["PYTHONPATH"] == str(tmp_path / "src")


def test_working_directory_follows_the_checkout(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CHECKOUT_ROOT", tmp_path)
    assert config.working_directory() == tmp_path

    monkeypatch.setattr(config, "CHECKOUT_ROOT", None)
    monkeypatch.chdir(tmp_path)
    assert config.working_directory() == Path.cwd()


def test_the_helper_jar_default_is_absolute_and_only_set_when_present(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "CHECKOUT_ROOT", tmp_path)
    monkeypatch.delenv("UPDATE_WORKFLOW_JAVA_CLASSPATH", raising=False)

    config.load_config(tmp_path)
    # No jar built: leave it unset so spoon.py can explain itself.
    assert config.os.getenv("UPDATE_WORKFLOW_JAVA_CLASSPATH") is None

    jar = tmp_path / "target" / "SpoonJapicmpHelper.jar"
    jar.parent.mkdir(parents=True)
    jar.write_bytes(b"")
    config.load_config(tmp_path)

    assert config.os.getenv("UPDATE_WORKFLOW_JAVA_CLASSPATH") == str(jar)
