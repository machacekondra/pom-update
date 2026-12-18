# Architecture

## What the system does

A dependency version is bumped. The Maven build that used to pass now fails.
update-workflow reads the build log, decides *why* it failed, applies a repair
for that reason — for a compilation failure, that means asking an LLM for a
patched source file — rebuilds, and repeats until the build passes or the
attempt budget runs out.

**`update-workflow fix`** ([CLI](cli.md)) repairs a developer's project in a
sandbox and applies the patch with their approval. The default build uses a
Maven container selected from the project's JDK configuration.

The CLI is a thin front end: it supplies the build configuration, prepares the
project directory, and drives the same LangGraph state machine that any other
caller of `build_graph()` would.

## Component map

```
                             update-workflow fix
                             (cli/main.py)
                                         |
                                         |  in-process invoke()
                                         |
                                   graph.py  (LangGraph state machine)
                                         |
          +------------------+-----------+-----------+------------------+
          |                  |                       |                  |
   repairs/java_version  repairs/werror       repairs/compilation    patches.py
          |                  |                       |              (patch folders,
          |                  |            +----------+--------+      error snapshots)
          |                  |            |          |        |
          |                  |       prompts.py   spoon.py   llm/invoke.py
          |                  |      (prompt text) (Java      (subprocess)
          |                  |                     helper)       |
          |                  |                       |      llm/client.py
          +---------+--------+-----------+-----------+       (LiteLLM dispatch,
                    |                    |                    cost accounting)
               builders.py          docker.py / git.py             |
          (Local vs Docker build)   (images, checkouts)     LiteLLM SDK
```

Leaf modules deliberately stay small and single-purpose:

| Module | Responsibility |
| --- | --- |
| `config.py` | `.env` discovery, checkout detection, child-process environment, timeout |
| `edits.py` | Parsing and applying the model's search/replace blocks |
| `process.py` | The only place the package calls `subprocess.run` |
| `maven.py` | Log classification, error extraction, source-path resolution, `--settings` flags |
| `git.py` | Branch/commit bookkeeping on the checkout being repaired |
| `docker.py` | Image pulls, committing patched sources into an image, running build containers |
| `builders.py` | The seam between "build in Docker" and "build with local Maven" |
| `patches.py` | Numbered patch folders and the prefix/postfix error snapshots the metrics read |

## Process boundaries

Two places in the system cross a process boundary, each with its own
line-prefixed stdout protocol so logging can never corrupt the result.

| Boundary | Invoked by | Protocol |
| --- | --- | --- |
| Repair → LLM | `llm/invoke.py` | `python -m update_workflow.llm.client <prompt-file>`; the response is the child's whole stdout |
| Repair → Spoon/japicmp | `spoon.py` | Request JSON on stdin; the helper prints `UPDATE_WORKFLOW_SPOON_RESULT=<json>` on stdout, logs to stderr |

Each boundary exists for a reason:

- **LLM client as a subprocess.** The client runs LiteLLM outside the graph
  process and keeps cost-file writes in the existing cross-process accounting
  path.
- **Spoon helper as a process.** Spoon and japicmp are Java-only libraries.
  Nothing else about the workflow needs a JVM, so the Java side was reduced to
  one stateless analysis call. See [Java helper](java-helper.md).

Child processes get their environment from `config.subprocess_env()`, which
prepends `src/` to `PYTHONPATH` so a plain checkout works without installing.

## The path of one case

1. **Prepare the project.** `shutil.copytree` the user's project into a temp
   sandbox, excluding `.git` and `target`.
2. **Get a failure log.** Run `mvn test` and capture it.
3. **Classify** (`maven.classify_log`) — first matching regex in
   `FAILURE_PATTERNS` wins. See [failure categories](workflow-graph.md#failure-categories).
4. **Initialize** a numbered patch folder under
   `output/<model>/<commit>/patches/patchN`.
5. **Route** to the repair node for the category, or record one attempt and
   stop if nothing handles it.
6. **Repair.** For compilation: extract per-file errors, build a prompt, call
   the model, extract the class from the response, write it to disk, commit on
   a repair branch, rebuild.
7. **Record the attempt** and re-route on the *new* category. A repair may
   reclassify a case — a compilation fix can surface a Java-version problem and
   hand off to that node.
8. **Finish** on success, a terminal category, or exhausting `maxAttempts`.
9. **Report.** Diff the sandbox against the real project and offer to apply.

## Design decisions worth knowing

**One graph node per repairable category.** The nodes are not a generic
dispatcher; `REPAIR_NODES` maps each category to its own node, so the compiled
graph is an honest picture of what can run. Categories with no repair
(`ENFORCER_FAILURE` and dependency failures) are recorded once and
stop — routing them through a no-op node used to spin until `MAX_ATTEMPT` and
log that many phantom failures.

**Repair nodes are wrapped.** `graph._guarded` turns an exception into the
terminal category `REPAIR_ERROR` with the message attached to the attempt.
Without it an exception escapes `invoke()` and every attempt the case had
already completed is lost — results are only readable once the graph returns.

**The builder is chosen from state, never stored in it.** `builders.builder_for`
reads the build mode and its settings from the JSON-serialisable state. A
`Builder` object in the state would break checkpointing.

**State keys must be declared.** LangGraph drops keys absent from
`RepairState`, so `buildMode` has to be in the schema — otherwise every rebuild
silently falls back to Docker, including the ones the local CLI starts.

**Git is used as scratch bookkeeping.** Repairs commit to branches
(`repair_direct_compilation_failure_N`, `repair_werror`,
`repair_java_version_incompatibility`) in the project being repaired. That is
fine against a disposable snapshot and intolerable against somebody's working
tree; it is why the CLI runs everything on a copy.
