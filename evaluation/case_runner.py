"""Run one benchmark case as its own process.

This used to be `main()` inside `update_workflow.graph`, which meant the
installed product carried a JSON stdout protocol, a SQLite checkpointer and
a `CHECKPOINT` environment variable that only the batch runner ever used.
The graph itself is the product; running cases in bulk is not.

Three things live here rather than in the package:

* **Process isolation.** The batch runner drives Docker, Maven and an LLM per
  case on a thread pool. A case in its own process can be killed by
  `COMMAND_TIMEOUT` and cannot take the run down with it. The local CLI has
  one case and calls `build_graph().invoke(...)` directly.
* **The result protocol.** The last `UPDATE_WORKFLOW_GRAPH_RESULT=` line on
  stdout is the answer; logging goes to stderr so it cannot corrupt it.
* **Checkpointing.** An attempt costs an LLM call plus a full Maven build in
  Docker, so a run that dies part way through resumes from the last completed
  node instead of starting over, and a case that already finished is returned
  from its checkpoint without re-running.

    python -m evaluation.case_runner <case-request.json>
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver

from update_workflow.config import PipelineFlags
from update_workflow.graph import build_graph

GRAPH_RESULT_PREFIX = "UPDATE_WORKFLOW_GRAPH_RESULT="

LOG = logging.getLogger("evaluation.case_runner")


def initial_state(request: dict[str, Any]) -> dict[str, Any]:
    pipeline = request["pipeline"]
    return {
        **request,
        "dockerImage": pipeline["dockerImage"],
        "logFilePath": pipeline["logFilePath"],
        # Resolve the strategy once, here, so every node downstream reads the
        # same one from the state instead of re-deriving it from $PIPELINE.
        "pipelineName": PipelineFlags.from_env().name,
        "attemptNumber": 1,
        "attempts": [],
    }


def run(request: dict[str, Any], checkpointer: Any) -> dict[str, Any]:
    graph = build_graph(checkpointer)
    max_attempts = int(request.get("maxAttempts", 3))
    config: dict[str, Any] = {
        # Two node visits per attempt -- repair then record -- plus headroom
        # for classify and initialize.
        "recursion_limit": max(25, 2 * max_attempts + 10),
    }
    if checkpointer is None:
        return graph.invoke(initial_state(request), config=config)

    commit = str(request["breakingUpdate"]["breakingCommit"])
    config["configurable"] = {"thread_id": commit}
    snapshot = graph.get_state(config)
    if snapshot.next:
        LOG.info("Resuming case %s from checkpoint at %s", commit, snapshot.next)
        return graph.invoke(None, config=config)
    if snapshot.values:
        LOG.info("Case %s already completed; reusing checkpointed result", commit)
        return snapshot.values
    return graph.invoke(initial_state(request), config=config)


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
        # stdout carries the result protocol line; logs must not touch it.
        stream=sys.stderr,
    )
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m evaluation.case_runner <case-request.json>")

    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

    if os.getenv("CHECKPOINT", "true").strip().lower() in {"1", "true", "yes", "on"}:
        commit = str(request["breakingUpdate"]["breakingCommit"])
        checkpoint_dir = Path(request["pipeline"]["outPutPatchFolder"]) / commit
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        with SqliteSaver.from_conn_string(str(checkpoint_dir / "checkpoint.sqlite")) as saver:
            final_state = run(request, saver)
    else:
        final_state = run(request, None)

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
