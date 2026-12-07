"""PIPELINE name parsing.

The name used to be decoded by substring checks spread across the prompt,
repair and batch code, with nothing validating it.
"""

import pytest

from update_workflow.config import PipelineFlags


def test_baseline_enables_nothing():
    flags = PipelineFlags.parse("BASELINE")
    assert not any([flags.api_diff, flags.chain_of_thought, flags.buggy_line, flags.fix_you])


@pytest.mark.parametrize("name,expected", [
    ("BASELINE_API_DIFF", {"api_diff"}),
    ("BASELINE_COT", {"chain_of_thought"}),
    ("BASELINE_BUGGY", {"buggy_line"}),
    ("BASELINE_API_DIFF_BUGGY", {"api_diff", "buggy_line"}),
    ("BASELINE_COT_API_DIFF", {"api_diff", "chain_of_thought"}),
    ("BASELINE_COT_API_DIFF_BUGGY", {"api_diff", "chain_of_thought", "buggy_line"}),
    ("FIX_YOU", {"fix_you"}),
])
def test_each_name_sets_exactly_its_flags(name, expected):
    flags = PipelineFlags.parse(name)
    on = {f for f in ("api_diff", "chain_of_thought", "buggy_line", "fix_you") if getattr(flags, f)}
    assert on == expected


def test_a_typo_is_rejected_rather_than_run_as_baseline():
    """BASLINE_API_DIFF used to silently behave as plain baseline."""
    with pytest.raises(ValueError, match="Unknown PIPELINE"):
        PipelineFlags.parse("BASLINE_API_DIFF")


def test_from_env_reads_PIPELINE(monkeypatch):
    monkeypatch.setenv("PIPELINE", "BASELINE_COT_API_DIFF")
    assert PipelineFlags.from_env().api_diff is True

    monkeypatch.delenv("PIPELINE", raising=False)
    assert PipelineFlags.from_env().name == "BASELINE"
