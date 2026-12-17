"""LangGraph workflow for one breaking-update repair case.

Each repairable failure category gets its own node calling its own repair
function, so the compiled graph is an honest picture of what runs. A small
Java helper is invoked only for the Spoon/japicmp analysis behind API-diff
prompts.

`build_graph` takes an optional checkpointer but does not choose one. Running
a case as its own process, resuming it from a checkpoint and reporting the
result over a stdout protocol are all things a batch harness needs and a
developer repairing one project does not, so they live with the harness.
"""

from __future__ import annotations

import logging
import operator
from pathlib import Path
from typing import Annotated, Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from .maven import classify_log, log_compilation_errors, maven_error_lines
from .patches import initialize_patch_folder
from .repairs import repair_compilation, repair_java_version, repair_test_failure, repair_werror

LOG = logging.getLogger("update_workflow.graph")

# Categories with a repair node behind them.
REPAIRABLE_CATEGORIES = {
    "JAVA_VERSION_FAILURE",
    "WERROR_FAILURE",
    "COMPILATION_FAILURE",
    "TEST_FAILURE",
}

# Categories the classifier recognises but nothing repairs yet. These are
# recorded once and the case stops; routing them to a no-op repair node made
# the graph spin until MAX_ATTEMPT and logged that many phantom failures.
UNIMPLEMENTED_CATEGORIES = {
    "DEPENDENCY_LOCK_FAILURE",
    "DEPENDENCY_RESOLUTION_FAILURE",
    "ENFORCER_FAILURE",
}

HANDLED_CATEGORIES = REPAIRABLE_CATEGORIES | UNIMPLEMENTED_CATEGORIES

# Categories that end the case. `ERROR_MODEL_RESPONSE` is the one with an
# exception: `route_after_repair` checks it *before* this set and sends the
# case back to the repair named by `rejectedFrom` while attempts remain, so
# one unusable reply does not decide a case on its own. It stays here
# because that is still where it lands with nothing to go back to.
TERMINAL_CATEGORIES = {
    "BUILD_SUCCESS",
    "NOT_REPAIRED",
    "ERROR_MODEL_RESPONSE",
    "UNKNOWN_FAILURE",
    "REPAIR_ERROR",
}

REPAIR_NODES: dict[str, str] = {
    "JAVA_VERSION_FAILURE": "repair_java_version",
    "WERROR_FAILURE": "repair_werror",
    "COMPILATION_FAILURE": "repair_compilation",
    "TEST_FAILURE": "repair_test_failure",
}


class AttemptInput(TypedDict):
    failureCategory: str
    mavenErrors: list[str]


class RepairState(TypedDict, total=False):
    # Static case configuration.
    pipeline: dict[str, Any]
    breakingUpdate: dict[str, Any]
    maxAttempts: int
    captureAttemptDetails: bool
    # How to rebuild. Keys absent from this schema are dropped by LangGraph,
    # so the build mode has to be declared here or every rebuild falls back
    # to Docker -- including the ones the local CLI starts.
    buildMode: str
    containerEngine: str
    mavenImage: str
    mavenExecutable: str
    mavenSettings: str | None
    # Evolving case state. dockerImage and logFilePath move with each repair,
    # so they are real state rather than keys buried in the pipeline dict.
    dockerImage: str
    logFilePath: str
    patchFolder: str
    mavenTestLocale: str
    originalFailureCategory: str
    failureCategory: str
    previousFailureCategory: str | None
    #: The category a repair was working on when its model reply was
    #: rejected, so the next attempt can go back to that repair rather than
    #: treating the rejection itself as the case's verdict.
    rejectedFrom: str | None
    attemptNumber: int
    attemptInput: AttemptInput
    repairNotes: list[str]
    attempts: Annotated[list[dict[str, Any]], operator.add]
    lastError: str


def classify(state: RepairState) -> dict[str, Any]:
    log_path = state["logFilePath"]
    LOG.debug("Reading initial Maven log at %s", log_path)
    category = classify_log(log_path)
    LOG.info("Initial Maven result: %s", category)
    if category == "COMPILATION_FAILURE":
        log_compilation_errors(log_path)
    return {
        "failureCategory": category,
        "originalFailureCategory": category,
        "attemptNumber": 1,
    }


def initialize(state: RepairState) -> dict[str, Any]:
    patch_folder = initialize_patch_folder(state)
    LOG.debug("Writing repair artifacts to %s", patch_folder)
    return {"patchFolder": patch_folder}


def _attempt_input(state: RepairState) -> AttemptInput:
    try:
        errors = maven_error_lines(Path(state["logFilePath"]))
    except OSError as error:
        LOG.debug("Could not read Maven input diagnostics: %s", error)
        errors = []
    return {"failureCategory": state["failureCategory"], "mavenErrors": errors}


def _guarded(name: str, repair: Callable[[RepairState], dict[str, Any]]):
    """Turn a crash into a terminal category instead of losing the case.

    Without this, an exception escapes invoke(), kills the subprocess, and the
    batch runner discards every attempt the case had already completed --
    results are only written once the graph returns.
    """

    def node(state: RepairState) -> dict[str, Any]:
        # Re-entered after a rejected reply: the category under repair is
        # the one that was rejected from, not the rejection. Restoring it
        # keeps the node, the recorded attempt input and the branch
        # bookkeeping all looking at the actual build failure.
        if state.get("failureCategory") == "ERROR_MODEL_RESPONSE" and state.get("rejectedFrom"):
            state = {**state, "failureCategory": state["rejectedFrom"]}
        LOG.info("Starting repair attempt %d/%d (%s)",
                 state.get("attemptNumber", 1), state.get("maxAttempts", 1),
                 state.get("failureCategory", name))
        # A rebuild can reuse the same log path, so capture the input first.
        details: dict[str, Any] = {}
        if state.get("captureAttemptDetails"):
            details = {"attemptInput": _attempt_input(state), "repairNotes": []}
        attempt_state = state
        try:
            if state.get("attemptNumber", 1) > 1:
                # Keep the previous build log and prompt available as evidence.
                attempt_state = {**state, **initialize(state)}
            delta = repair(attempt_state)
        except Exception as error:  # noqa: BLE001 - deliberately broad
            # The message is recorded on the attempt either way, so the
            # traceback is operator convenience, not data. Keep it off the
            # console unless asked for.
            LOG.warning("Repair node %s failed: %s", name, error)
            LOG.debug("Repair node %s traceback", name, exc_info=True)
            delta = {
                "failureCategory": "REPAIR_ERROR",
                "lastError": f"{name}: {type(error).__name__}: {error}",
            }
        if delta.get("failureCategory") == "ERROR_MODEL_RESPONSE":
            delta = {"rejectedFrom": state.get("failureCategory"), **delta}
        return {"patchFolder": attempt_state["patchFolder"],
                "rejectedFrom": None, **details, **delta}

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
    if input_details := state.get("attemptInput"):
        attempt["input"] = input_details
    if notes := state.get("repairNotes"):
        attempt["notes"] = notes
    if locale := state.get("mavenTestLocale"):
        attempt["mavenTestLocale"] = locale
    LOG.info("Repair attempt %d result: %s", attempt["index"], category)
    if category == "COMPILATION_FAILURE" and (log_path := state.get("logFilePath")):
        log_compilation_errors(log_path)
    return {"attempts": [attempt], "attemptNumber": state["attemptNumber"] + 1}


def record_initial_failure(state: RepairState) -> dict[str, Any]:
    """Record the one attempt for a case nothing can repair."""
    LOG.info("No repair step for %s", state["failureCategory"])
    attempt: dict[str, Any] = {
        "index": 1,
        "failureCategory": state["failureCategory"],
        "outputFolder": state["patchFolder"],
        "successful": False,
    }
    if state.get("captureAttemptDetails"):
        attempt["input"] = _attempt_input(state)
    return {"attempts": [attempt]}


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
    max_attempts = state.get("maxAttempts", 1)
    exhausted = state["attemptNumber"] > max_attempts

    if category == "ERROR_MODEL_RESPONSE":
        # A reply we could not use says nothing about whether the case is
        # repairable, and models are sampled. Going back to the repair that
        # was rejected is what the remaining budget is for; stopping here
        # ended the case on one bad reply with every attempt still unspent.
        retry = repair_node_for(state.get("rejectedFrom") or "")
        if retry is None or exhausted:
            return "finish"
        LOG.info("The model reply was rejected; asking again (attempt %d/%d)",
                 state["attemptNumber"], max_attempts)
        return retry
    if category in TERMINAL_CATEGORIES:
        return "finish"
    if exhausted:
        LOG.info("Stopping because the repair attempt limit (%d) was reached", max_attempts)
        return "finish"

    repair_node = repair_node_for(category)
    if repair_node is None:
        LOG.info("Stopping because there is no repair step for %s", category)
        return "finish"
    return repair_node


def build_graph(checkpointer: Any = None):
    graph = StateGraph(RepairState)
    graph.add_node("classify", classify)
    graph.add_node("initialize", initialize)
    graph.add_node("repair_java_version", _guarded("repair_java_version", repair_java_version))
    graph.add_node("repair_werror", _guarded("repair_werror", repair_werror))
    graph.add_node("repair_compilation", _guarded("repair_compilation", repair_compilation))
    graph.add_node("repair_test_failure", _guarded("repair_test_failure", repair_test_failure))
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
