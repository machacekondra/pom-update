"""Getting the model's reply back out of the client subprocess.

The reply used to be the subprocess's whole stdout, so any library that
printed a line put it inside the model's answer -- and the test repair reads
`TEST_LOCALE=` off the first line of a reply and `REPAIR_NOTE=` off the last.
"""

import json
import subprocess

import pytest

from update_workflow.llm import RESULT_PREFIX, invoke
from update_workflow.prompts import repair_note
from update_workflow.repairs._test_locale import locale_response


def _stub_client(monkeypatch, stdout: str, returncode: int = 0):
    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, returncode, stdout, "")

    monkeypatch.setattr(invoke, "run", fake_run)


def test_a_framed_reply_is_returned_verbatim(monkeypatch, tmp_path):
    reply = "TEST_LOCALE=en-GB\nsome edits\nREPAIR_NOTE=done"
    _stub_client(monkeypatch, RESULT_PREFIX + json.dumps(reply) + "\n")

    assert invoke.request_model(tmp_path / "prompt.txt") == reply


def test_chatter_on_stdout_does_not_reach_the_reply(monkeypatch, tmp_path):
    reply = "TEST_LOCALE=en-GB\nsome edits\nREPAIR_NOTE=done"
    _stub_client(
        monkeypatch,
        "LiteLLM: provider deprecation warning\n"
        + RESULT_PREFIX + json.dumps(reply) + "\n"
        + "Flushing telemetry...\n",
    )

    received = invoke.request_model(tmp_path / "prompt.txt")

    assert received == reply
    # The two directives the repairs read off the ends still parse.
    assert locale_response(received)[1] == "en-GB"
    assert repair_note(received) == "done"


def test_an_unframed_reply_still_works_for_a_custom_client(monkeypatch, tmp_path):
    """LLM_CLIENT_MODULE can point at something that just prints the text."""
    _stub_client(monkeypatch, "plain text reply\n")

    assert invoke.request_model(tmp_path / "prompt.txt") == "plain text reply\n"


def test_a_failing_client_still_raises(monkeypatch, tmp_path):
    _stub_client(monkeypatch, "", returncode=1)

    with pytest.raises(RuntimeError, match="LLM call failed"):
        invoke.request_model(tmp_path / "prompt.txt")


def test_a_multiline_reply_survives_framing(monkeypatch, tmp_path):
    """JSON on one line: an embedded newline must not split the frame."""
    reply = "line one\n\nline three\twith a tab\n"
    _stub_client(monkeypatch, RESULT_PREFIX + json.dumps(reply) + "\n")

    assert invoke.request_model(tmp_path / "prompt.txt") == reply


def test_a_failing_client_does_not_carry_its_whole_output_into_the_error(monkeypatch, tmp_path):
    """This message becomes lastError on the attempt record."""
    from update_workflow.process import MAX_ERROR_OUTPUT_CHARS

    _stub_client(monkeypatch, "x" * 200_000, returncode=1)

    with pytest.raises(RuntimeError) as failure:
        invoke.request_model(tmp_path / "prompt.txt")

    message = str(failure.value)
    assert "earlier characters omitted" in message
    assert len(message) < 3 * MAX_ERROR_OUTPUT_CHARS


def test_a_truncated_result_line_is_reported_clearly(monkeypatch, tmp_path):
    _stub_client(monkeypatch, RESULT_PREFIX + '"half a repl')

    with pytest.raises(RuntimeError, match="unreadable"):
        invoke.request_model(tmp_path / "prompt.txt")
