"""Graph routing decisions.

The repair nodes themselves need Docker and an LLM, so these cover the
routing functions, which are pure.
"""

import pytest

from update_workflow.graph import (
    REPAIRABLE_CATEGORIES,
    TERMINAL_CATEGORIES,
    UNIMPLEMENTED_CATEGORIES,
    repair_node_for,
    route_after_initialization,
    route_after_repair,
)


@pytest.mark.parametrize("category,node", [
    ("JAVA_VERSION_FAILURE", "repair_java_version"),
    ("WERROR_FAILURE", "repair_werror"),
    ("COMPILATION_FAILURE", "repair_compilation"),
    ("TEST_FAILURE", "repair_test_failure"),
])
def test_each_repairable_category_has_a_node(category, node):
    assert repair_node_for(category) == node


def test_every_repairable_category_routes_somewhere():
    for category in REPAIRABLE_CATEGORIES:
        assert repair_node_for(category) is not None, category


def test_unimplemented_categories_have_no_repair_node():
    """They are recorded once, not sent round a no-op loop."""
    for category in UNIMPLEMENTED_CATEGORIES:
        assert repair_node_for(category) is None, category


@pytest.mark.parametrize("category", sorted(UNIMPLEMENTED_CATEGORIES))
def test_unimplemented_category_records_once_and_stops(category):
    state = {"failureCategory": category, "attemptNumber": 1, "maxAttempts": 3}
    assert route_after_initialization(state) == "record_initial"


def test_unimplemented_category_does_not_spin():
    """Regression: these used to loop MAX_ATTEMPT times through a no-op node,
    logging that many phantom failed attempts."""
    state = {"failureCategory": "ENFORCER_FAILURE", "attemptNumber": 1, "maxAttempts": 3}
    # Reached only if something routes it into a repair node; it should not.
    assert route_after_repair(state) == "finish"


def test_build_success_finishes_without_repairing():
    state = {"failureCategory": "BUILD_SUCCESS", "maxAttempts": 3}
    assert route_after_initialization(state) == "finish"


def test_terminal_categories_stop_the_loop():
    for category in TERMINAL_CATEGORIES:
        state = {"failureCategory": category, "attemptNumber": 1, "maxAttempts": 3}
        assert route_after_repair(state) == "finish", category


def test_repair_error_is_terminal():
    """A crashed node must not be retried forever."""
    assert "REPAIR_ERROR" in TERMINAL_CATEGORIES
    state = {"failureCategory": "REPAIR_ERROR", "attemptNumber": 1, "maxAttempts": 3}
    assert route_after_repair(state) == "finish"


def test_repair_loop_stops_at_max_attempts():
    state = {"failureCategory": "COMPILATION_FAILURE", "attemptNumber": 4, "maxAttempts": 3}
    assert route_after_repair(state) == "finish"

    state["attemptNumber"] = 3
    assert route_after_repair(state) == "repair_compilation"


@pytest.mark.parametrize("category,node", [
    ("JAVA_VERSION_FAILURE", "repair_java_version"),
    ("TEST_FAILURE", "repair_test_failure"),
])
def test_category_can_change_between_attempts(category, node):
    """A compilation fix can expose a different repairable failure."""
    state = {"failureCategory": category, "attemptNumber": 2, "maxAttempts": 3}
    assert route_after_repair(state) == node


def test_zero_max_attempts_does_not_repair():
    state = {"failureCategory": "COMPILATION_FAILURE", "maxAttempts": 0}
    assert route_after_initialization(state) == "finish"


def test_a_rejected_reply_goes_back_to_the_repair_it_came_from():
    """One unusable reply used to end the case with the budget untouched."""
    state = {"failureCategory": "ERROR_MODEL_RESPONSE", "rejectedFrom": "COMPILATION_FAILURE",
             "attemptNumber": 2, "maxAttempts": 3}
    assert route_after_repair(state) == "repair_compilation"


def test_a_rejected_reply_still_respects_the_attempt_limit():
    state = {"failureCategory": "ERROR_MODEL_RESPONSE", "rejectedFrom": "COMPILATION_FAILURE",
             "attemptNumber": 4, "maxAttempts": 3}
    assert route_after_repair(state) == "finish"


def test_a_rejection_with_nowhere_to_go_back_to_finishes():
    state = {"failureCategory": "ERROR_MODEL_RESPONSE", "rejectedFrom": "ENFORCER_FAILURE",
             "attemptNumber": 1, "maxAttempts": 3}
    assert route_after_repair(state) == "finish"
