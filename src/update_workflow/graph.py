"""LangGraph workflow for one breaking-update repair case.

Each repairable failure category gets its own node calling its own repair
function, so the compiled graph is an honest picture of what runs. A small
Java helper is invoked only for the Spoon/japicmp analysis behind API-diff
prompts.

Progress is checkpointed per case. An attempt costs an LLM call plus a full
Maven build in Docker, so a crash part way through a run should not throw
away the attempts that already succeeded.
"""

from __future__ import annotations

import json
import logging
import operator
import os
import sys
from pathlib import Path
from typing import Annotated, Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from .maven import classify_log
from .patches import initialize_patch_folder
from .repairs import repair_compilation, repair_java_version, repair_werror

GRAPH_RESULT_PREFIX = "UPDATE_WORKFLOW_GRAPH_RESULT="

LOG = logging.getLogger("update_workflow.graph")

# Categories with a repair node behind them.
REPAIRABLE_CATEGORIES = {
    "JAVA_VERSION_FAILURE",
    "WERROR_FAILURE",
    "COMPILATION_FAILURE",
}

# Categories the classifier recognises but nothing repairs yet. These are
# recorded once and the case stops; routing them to a no-op repair node made
# the graph spin until MAX_ATTEMPT and logged that many phantom failures.
UNIMPLEMENTED_CATEGORIES = {
    "TEST_FAILURE",
    "DEPENDENCY_LOCK_FAILURE",
    "DEPENDENCY_RESOLUTION_FAILURE",
    "ENFORCER_FAILURE",
}

HANDLED_CATEGORIES = REPAIRABLE_CATEGORIES | UNIMPLEMENTED_CATEGORIES

TERMINAL_CATEGORIES = {
    "BUILD_SUCCESS",
    "NOT_REPAIRED",
    "NOT_APIDIFF",
    "ERROR_MODEL_RESPONSE",
    "UNKNOWN_FAILURE",
    "REPAIR_ERROR",
}

REPAIR_NODES: dict[str, str] = {
    "JAVA_VERSION_FAILURE": "repair_java_version",
    "WERROR_FAILURE": "repair_werror",
    "COMPILATION_FAILURE": "repair_compilation",
}


class RepairState(TypedDict, total=False):
    # Static case configuration.
    pipeline: dict[str, Any]
    breakingUpdate: dict[str, Any]
    isBump: bool
    maxAttempts: int
    # How to rebuild. Keys absent from this schema are dropped by LangGraph,
    # so the build mode has to be declared here or every rebuild falls back
    # to Docker -- including the ones the local CLI starts.
    buildMode: str
    mavenExecutable: str
    mavenSettings: str | None
    # Evolving case state. dockerImage and logFilePath move with each repair,
    # so they are real state rather than keys buried in the pipeline dict.
    dockerImage: str
    logFilePath: str
    patchFolder: str
    originalFailureCategory: str
    failureCategory: str
    previousFailureCategory: str | None
    attemptNumber: int
    attempts: Annotated[list[dict[str, Any]], operator.add]
    lastError: str


def classify(state: RepairState) -> dict[str, Any]:
    category = classify_log(state["logFilePath"])
    return {
        "failureCategory": category,
        "originalFailureCategory": category,
        "attemptNumber": 1,
    }


def initialize(state: RepairState) -> dict[str, Any]:
    return {"patchFolder": initialize_patch_folder(state)}


def _guarded(name: str, repair: Callable[[RepairState], dict[str, Any]]):
    """Turn a crash into a terminal category instead of losing the case.

    Without this, an exception escapes invoke(), kills the subprocess, and the
    batch runner discards every attempt the case had already completed --
    results are only written once the graph returns.
    """

    def node(state: RepairState) -> dict[str, Any]:
        try:
            return repair(state)
        except Exception as error:  # noqa: BLE001 - deliberately broad
            # The message is recorded on the attempt either way, so the
            # traceback is operator convenience, not data. Keep it off the
            # console unless asked for.
            LOG.warning("Repair node %s failed: %s", name, error)
            LOG.debug("Repair node %s traceback", name, exc_info=True)
            return {
                "failureCategory": "REPAIR_ERROR",
                "lastError": f"{name}: {type(error).__name__}: {error}",
            }

    node.__name__ = name
    return node


def record_attempt(state: RepairState) -> dict[str, Any]:
    category = state["failureCategory"]
    attempt = {
        "index": state["attemptNumber"],
        "failureCategory": category,
        "outputFolder": state["patchFolder"],
        "successful": category == "BUILD_SUCCESS",
    }
    if state.get("lastError"):
        attempt["error"] = state["lastError"]
    return {"attempts": [attempt], "attemptNumber": state["attemptNumber"] + 1}


def record_initial_failure(state: RepairState) -> dict[str, Any]:
    """Record the one attempt for a case nothing can repair."""
    return {
        "attempts": [
            {
                "index": 1,
                "failureCategory": state["failureCategory"],
                "outputFolder": state["patchFolder"],
                "successful": False,
            }
        ]
    }


def repair_node_for(category: str) -> str | None:
    return REPAIR_NODES.get(category)


def route_after_initialization(state: RepairState) -> str:
    category = state["failureCategory"]
    if category == "BUILD_SUCCESS":
        return "finish"
    if state.get("maxAttempts", 1) < 1:
        return "finish"
    # Anything without a repair node -- unimplemented, terminal or unknown --
    # is recorded once and stops here.
    return repair_node_for(category) or "record_initial"


def route_after_repair(state: RepairState) -> str:
    category = state["failureCategory"]
    if category in TERMINAL_CATEGORIES:
        return "finish"
    if state["attemptNumber"] > state.get("maxAttempts", 1):
        return "finish"
    # A repair can reclassify into a category nothing handles; stop there.
    return repair_node_for(category) or "finish"


def build_graph(checkpointer: Any = None):
    graph = StateGraph(RepairState)
    graph.add_node("classify", classify)
    graph.add_node("initialize", initialize)
    graph.add_node("repair_java_version", _guarded("repair_java_version", repair_java_version))
    graph.add_node("repair_werror", _guarded("repair_werror", repair_werror))
    graph.add_node("repair_compilation", _guarded("repair_compilation", repair_compilation))
    graph.add_node("record_attempt", record_attempt)
    graph.add_node("record_initial_failure", record_initial_failure)

    graph.add_edge(START, "classify")
    graph.add_edge("classify", "initialize")

    repair_targets = {node: node for node in REPAIR_NODES.values()}
    graph.add_conditional_edges(
        "initialize",
        route_after_initialization,
        {**repair_targets, "record_initial": "record_initial_failure", "finish": END},
    )
    for repair_node in REPAIR_NODES.values():
        graph.add_edge(repair_node, "record_attempt")
    graph.add_conditional_edges(
        "record_attempt",
        route_after_repair,
        {**repair_targets, "finish": END},
    )
    graph.add_edge("record_initial_failure", END)
    return graph.compile(checkpointer=checkpointer)


def _initial_state(request: dict[str, Any]) -> RepairState:
    pipeline = request["pipeline"]
    return {
        **request,
        "dockerImage": pipeline["dockerImage"],
        "logFilePath": pipeline["logFilePath"],
        "attemptNumber": 1,
        "attempts": [],
    }


def _run(request: dict[str, Any], checkpointer: Any) -> dict[str, Any]:
    graph = build_graph(checkpointer)
    max_attempts = int(request.get("maxAttempts", 3))
    config: dict[str, Any] = {
        "recursion_limit": max(25, 2 * max_attempts + 10),
    }
    if checkpointer is None:
        return graph.invoke(_initial_state(request), config=config)

    commit = str(request["breakingUpdate"]["breakingCommit"])
    config["configurable"] = {"thread_id": commit}
    snapshot = graph.get_state(config)
    if snapshot.next:
        LOG.info("Resuming case %s from checkpoint at %s", commit, snapshot.next)
        return graph.invoke(None, config=config)
    if snapshot.values:
        LOG.info("Case %s already completed; reusing checkpointed result", commit)
        return snapshot.values
    return graph.invoke(_initial_state(request), config=config)


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
        # stdout carries the result protocol line; logs must not touch it.
        stream=sys.stderr,
    )
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m update_workflow.graph <case-request.json>")

    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

    if os.getenv("CHECKPOINT", "true").strip().lower() in {"1", "true", "yes", "on"}:
        commit = str(request["breakingUpdate"]["breakingCommit"])
        checkpoint_dir = Path(request["pipeline"]["outPutPatchFolder"]) / commit
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        with SqliteSaver.from_conn_string(str(checkpoint_dir / "checkpoint.sqlite")) as saver:
            final_state = _run(request, saver)
    else:
        final_state = _run(request, None)

    response = {
        "result": {
            "originalFailureCategory": final_state["originalFailureCategory"],
            "attempts": final_state.get("attempts", []),
        },
        "pipeline": {
            **request["pipeline"],
            "dockerImage": final_state.get("dockerImage"),
            "logFilePath": final_state.get("logFilePath"),
        },
    }
    print(GRAPH_RESULT_PREFIX + json.dumps(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
