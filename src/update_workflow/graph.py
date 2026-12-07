"""LangGraph workflow for one breaking-update repair case.

The graph and its repair actions run in Python. A small Java helper is invoked
only for the Spoon/japicmp source and API analysis used by API-diff prompts.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from .actions import classify_log, initialize_patch_folder, repair_attempt


GRAPH_RESULT_PREFIX = "UPDATE_WORKFLOW_GRAPH_RESULT="

HANDLED_CATEGORIES = {
    "JAVA_VERSION_FAILURE",
    "TEST_FAILURE",
    "WERROR_FAILURE",
    "COMPILATION_FAILURE",
    "DEPENDENCY_LOCK_FAILURE",
    "DEPENDENCY_RESOLUTION_FAILURE",
    "ENFORCER_FAILURE",
}
TERMINAL_CATEGORIES = {
    "BUILD_SUCCESS",
    "NOT_REPAIRED",
    "NOT_APIDIFF",
    "ERROR_MODEL_RESPONSE",
    "UNKNOWN_FAILURE",
}


class RepairState(TypedDict, total=False):
    pipeline: dict[str, Any]
    breakingUpdate: dict[str, Any]
    isBump: bool
    maxAttempts: int
    originalFailureCategory: str
    failureCategory: str
    previousFailureCategory: str | None
    attemptNumber: int
    attempts: list[dict[str, Any]]
    patchFolder: str


def classify(state: RepairState) -> dict[str, Any]:
    category = classify_log(state["pipeline"]["logFilePath"])
    return {
        "failureCategory": category,
        "originalFailureCategory": category,
        "attemptNumber": 1,
        "attempts": [],
    }


def initialize(state: RepairState) -> dict[str, Any]:
    return {"patchFolder": initialize_patch_folder(state)}


def repair_one_attempt(state: RepairState) -> dict[str, Any]:
    return repair_attempt(state)


def repair_java_version(state: RepairState) -> dict[str, Any]:
    return repair_one_attempt(state)


def repair_werror(state: RepairState) -> dict[str, Any]:
    return repair_one_attempt(state)


def repair_compilation(state: RepairState) -> dict[str, Any]:
    return repair_one_attempt(state)


def repair_unimplemented_category(state: RepairState) -> dict[str, Any]:
    return repair_one_attempt(state)


def record_attempt(state: RepairState) -> dict[str, Any]:
    category = state["failureCategory"]
    attempt = {
        "index": state["attemptNumber"],
        "failureCategory": category,
        "outputFolder": state["patchFolder"],
        "successful": category == "BUILD_SUCCESS",
    }
    return {
        "attempts": [*state.get("attempts", []), attempt],
        "attemptNumber": state["attemptNumber"] + 1,
    }


def record_initial_failure(state: RepairState) -> dict[str, Any]:
    category = state["failureCategory"]
    return {
        "attempts": [
            {
                "index": 1,
                "failureCategory": category,
                "outputFolder": state["patchFolder"],
                "successful": False,
            }
        ]
    }


def repair_node_for(category: str) -> str | None:
    return {
        "JAVA_VERSION_FAILURE": "repair_java_version",
        "WERROR_FAILURE": "repair_werror",
        "COMPILATION_FAILURE": "repair_compilation",
        "TEST_FAILURE": "repair_unimplemented_category",
        "DEPENDENCY_LOCK_FAILURE": "repair_unimplemented_category",
        "DEPENDENCY_RESOLUTION_FAILURE": "repair_unimplemented_category",
        "ENFORCER_FAILURE": "repair_unimplemented_category",
    }.get(category)


def route_after_initialization(state: RepairState) -> str:
    category = state["failureCategory"]
    if category == "BUILD_SUCCESS":
        return "finish"
    if state.get("maxAttempts", 1) < 1:
        return "finish"
    if category in TERMINAL_CATEGORIES or category not in HANDLED_CATEGORIES:
        return "record_initial"
    return repair_node_for(category) or "record_initial"


def route_after_repair(state: RepairState) -> str:
    category = state["failureCategory"]
    if category in TERMINAL_CATEGORIES or category not in HANDLED_CATEGORIES:
        return "finish"
    if state["attemptNumber"] > state.get("maxAttempts", 1):
        return "finish"
    return repair_node_for(category) or "finish"


def build_graph():
    graph = StateGraph(RepairState)
    graph.add_node("classify", classify)
    graph.add_node("initialize", initialize)
    graph.add_node("repair_java_version", repair_java_version)
    graph.add_node("repair_werror", repair_werror)
    graph.add_node("repair_compilation", repair_compilation)
    graph.add_node("repair_unimplemented_category", repair_unimplemented_category)
    graph.add_node("record_attempt", record_attempt)
    graph.add_node("record_initial_failure", record_initial_failure)

    graph.add_edge(START, "classify")
    graph.add_edge("classify", "initialize")
    graph.add_conditional_edges(
        "initialize",
        route_after_initialization,
        {
            "repair_java_version": "repair_java_version",
            "repair_werror": "repair_werror",
            "repair_compilation": "repair_compilation",
            "repair_unimplemented_category": "repair_unimplemented_category",
            "record_initial": "record_initial_failure",
            "finish": END,
        },
    )
    for repair_node in (
        "repair_java_version",
        "repair_werror",
        "repair_compilation",
        "repair_unimplemented_category",
    ):
        graph.add_edge(repair_node, "record_attempt")
    graph.add_conditional_edges(
        "record_attempt",
        route_after_repair,
        {
            "repair_java_version": "repair_java_version",
            "repair_werror": "repair_werror",
            "repair_compilation": "repair_compilation",
            "repair_unimplemented_category": "repair_unimplemented_category",
            "finish": END,
        },
    )
    graph.add_edge("record_initial_failure", END)
    return graph.compile()


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m update_workflow.graph <case-request.json>")

    request_path = Path(sys.argv[1])
    request = json.loads(request_path.read_text(encoding="utf-8"))
    initial_state: RepairState = {
        **request,
        "attemptNumber": 1,
        "attempts": [],
    }
    recursion_limit = max(25, 2 * int(initial_state.get("maxAttempts", 3)) + 10)
    final_state = build_graph().invoke(
        initial_state,
        config={"recursion_limit": recursion_limit},
    )
    response = {
        "result": {
            "originalFailureCategory": final_state["originalFailureCategory"],
            "attempts": final_state.get("attempts", []),
        },
        "pipeline": final_state["pipeline"],
    }
    print(GRAPH_RESULT_PREFIX + json.dumps(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
