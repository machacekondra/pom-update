"""PIPELINE name parsing.

The name used to be decoded by substring checks spread across the prompt,
repair and batch code, with nothing validating it.
"""

import pytest

from update_workflow.config import PipelineFlags, flags_for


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


class TestDowngradingTheApiDiff:
    """`without_api_diff` for when the diff was asked for but is impossible.

    The CLI printed "continuing without API diff" and then continued with it,
    because the repair re-read PIPELINE from the environment further down.
    The downgrade has to produce a real named pipeline so it can be carried
    in the state and parsed back.
    """

    @pytest.mark.parametrize("name,expected", [
        ("BASELINE_API_DIFF", "BASELINE"),
        ("BASELINE_API_DIFF_BUGGY", "BASELINE_BUGGY"),
        ("BASELINE_COT_API_DIFF", "BASELINE_COT"),
        ("BASELINE_COT_API_DIFF_BUGGY", "BASELINE_COT_BUGGY"),
    ])
    def test_it_lands_on_the_matching_named_pipeline(self, name, expected):
        downgraded = PipelineFlags.parse(name).without_api_diff()

        assert downgraded.name == expected
        assert downgraded == PipelineFlags.parse(expected)

    def test_the_result_can_be_parsed_back(self):
        """It travels through the graph state as a string."""
        for name in PipelineFlags.KNOWN:
            downgraded = PipelineFlags.parse(name).without_api_diff()
            assert PipelineFlags.parse(downgraded.name) == downgraded

    def test_the_other_modifiers_survive(self):
        downgraded = PipelineFlags.parse("BASELINE_COT_API_DIFF_BUGGY").without_api_diff()

        assert not downgraded.api_diff
        assert downgraded.chain_of_thought
        assert downgraded.buggy_line

    def test_a_pipeline_without_the_diff_is_returned_unchanged(self):
        flags = PipelineFlags.parse("BASELINE_COT")

        assert flags.without_api_diff() is flags


class TestResolvingFromState:
    def test_the_state_wins_over_the_environment(self, monkeypatch):
        monkeypatch.setenv("PIPELINE", "BASELINE_COT_API_DIFF")

        assert flags_for({"pipelineName": "BASELINE"}) == PipelineFlags.parse("BASELINE")

    def test_the_environment_is_the_fallback(self, monkeypatch):
        monkeypatch.setenv("PIPELINE", "BASELINE_BUGGY")

        assert flags_for({}) == PipelineFlags.parse("BASELINE_BUGGY")
