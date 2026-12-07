"""Graph routing decisions.

The repair nodes themselves need Docker and an LLM, so these cover the
routing functions, which are pure.
"""

import pytest

from update_workflow.graph import (
    HANDLED_CATEGORIES,
    TERMINAL_CATEGORIES,
    repair_node_for,
    route_after_initialization,
    route_after_repair,
)


@pytest.mark.parametrize("category,node", [
    ("JAVA_VERSION_FAILURE", "repair_java_version"),
    ("WERROR_FAILURE", "repair_werror"),
    ("COMPILATION_FAILURE", "repair_compilation"),
    ("TEST_FAILURE", "repair_unimplemented_category"),
])
def test_each_handled_category_has_a_node(category, node):
    assert repair_node_for(category) == node


def test_every_handled_category_routes_somewhere():
    """A handled category with no node would silently fall through to finish."""
    for category in HANDLED_CATEGORIES:
        assert repair_node_for(category) is not None, category


def test_build_success_finishes_without_repairing():
    state = {"failureCategory": "BUILD_SUCCESS", "maxAttempts": 3}
    assert route_after_initialization(state) == "finish"


def test_terminal_categories_stop_the_loop():
    for category in TERMINAL_CATEGORIES:
        state = {"failureCategory": category, "attemptNumber": 1, "maxAttempts": 3}
        assert route_after_repair(state) == "finish", category


def test_repair_loop_stops_at_max_attempts():
    state = {"failureCategory": "COMPILATION_FAILURE", "attemptNumber": 4, "maxAttempts": 3}
    assert route_after_repair(state) == "finish"

    state["attemptNumber"] = 3
    assert route_after_repair(state) == "repair_compilation"


def test_zero_max_attempts_does_not_repair():
    state = {"failureCategory": "COMPILATION_FAILURE", "maxAttempts": 0}
    assert route_after_initialization(state) == "finish"
