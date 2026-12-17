# Workflow graph

`src/update_workflow/graph.py` — the LangGraph state machine that drives one
repair case.

## Shape

```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	classify(classify)
	initialize(initialize)
	repair_java_version(repair_java_version)
	repair_werror(repair_werror)
	repair_compilation(repair_compilation)
	repair_test_failure(repair_test_failure)
	record_attempt(record_attempt)
	record_initial_failure(record_initial_failure)
	__end__([<p>__end__</p>]):::last
	__start__ --> classify;
	classify --> initialize;
	initialize -. &nbsp;finish&nbsp; .-> __end__;
	initialize -. &nbsp;record_initial&nbsp; .-> record_initial_failure;
	initialize -.-> repair_compilation;
	initialize -.-> repair_java_version;
	initialize -.-> repair_test_failure;
	initialize -.-> repair_werror;
	record_attempt -. &nbsp;finish&nbsp; .-> __end__;
	record_attempt -.-> repair_compilation;
	record_attempt -.-> repair_java_version;
	record_attempt -.-> repair_test_failure;
	record_attempt -.-> repair_werror;
	repair_compilation --> record_attempt;
	repair_java_version --> record_attempt;
	repair_test_failure --> record_attempt;
	repair_werror --> record_attempt;
	record_initial_failure --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

Dotted arrows show conditional routes. See [routing rules](#routing-rules)
for the conditions that select each path.

`build_graph(checkpointer=None)` compiles and returns this. Both front ends
call it; only the batch path passes a checkpointer.

### Generate the diagram

In Jupyter, select the project's `.venv` as the Python kernel if you installed
the package there. If the active kernel raises `ModuleNotFoundError` for
`update_workflow`, install the checkout in that kernel with this cell.

```python
%pip install -e .
```

Run the install cell from the repository root, or substitute the absolute
path to the checkout for `.`. Restart the kernel after installing, then run
the display cell.

```python
from IPython.display import Image, display

from update_workflow.graph import build_graph

graph = build_graph()
display(Image(data=graph.get_graph().draw_mermaid_png()))
```

From the repository root, you can also print the Mermaid source with the
project's Python environment.

```bash
.venv/bin/python -c 'from update_workflow.graph import build_graph; print(build_graph().get_graph().draw_mermaid())'
```

The PNG method uses Mermaid Ink by default. See the
[LangGraph visualization guide](https://docs.langchain.com/oss/python/langgraph/graph-api-visualize#png).

## State schema

`RepairState` is a `TypedDict(total=False)`. **LangGraph drops any key not
declared here**, so adding a field to the state means adding it to the schema.

### Static case configuration

| Key | Type | Notes |
| --- | --- | --- |
| `pipeline` | `dict` | Per-case paths and dependency coordinates (see below) |
| `breakingUpdate` | `dict` | The BUMP record, or a synthetic one for the CLI |
| `maxAttempts` | `int` | Repair attempts before giving up |

### Build mode

| Key | Type | Notes |
| --- | --- | --- |
| `buildMode` | `str` | `"docker"` (batch default), `"container"` (CLI default), or `"local"` (`--local-maven`) |
| `containerEngine`, `mavenImage` | `str` | Container-mode engine and Maven/JDK image |
| `mavenExecutable` | `str` | Local builds only; defaults to `mvn` |
| `mavenSettings` | `str \| None` | Path to a `settings.xml` |

### Evolving state

| Key | Type | Notes |
| --- | --- | --- |
| `dockerImage` | `str` | Moves with each repair — a rebuild commits a new image |
| `logFilePath` | `str` | Moves with each repair — each rebuild writes a new log |
| `patchFolder` | `str` | `.../patches/patchN` for this run |
| `mavenTestLocale` | `str` | Locale requested by the test repair and applied to later Maven rebuilds |
| `originalFailureCategory` | `str` | What `classify` saw; never changes |
| `failureCategory` | `str` | Current category; repairs return a new one |
| `previousFailureCategory` | `str \| None` | Drives branch creation in repairs |
| `rejectedFrom` | `str \| None` | Category under repair when a reply was rejected; lets the next attempt go back to that repair |
| `attemptNumber` | `int` | 1-based; incremented by `record_attempt` |
| `attempts` | `list[dict]` | `Annotated[..., operator.add]` — nodes append |
| `lastError` | `str` | Set by `_guarded` when a repair raises |

`dockerImage` and `logFilePath` are real state rather than keys inside the
`pipeline` dict precisely because they move; the `pipeline` dict does not.

### The `pipeline` dict

Built by the caller, not by the graph:

| Key | Meaning |
| --- | --- |
| `clientFolder` | The project directory being repaired |
| `outPutPatchFolder` | Root for patch folders and checkpoints |
| `logFilePath` | Initial failure log (copied into state by `_initial_state`) |
| `dockerImage` | Initial image (copied into state by `_initial_state`) |
| `libraryName`, `baseVersion`, `newVersion` | Written by the evaluation harness as provenance; the graph does not read them |
| `m2FolderPath`, `branch` | Batch runner only |

## Nodes

| Node | Returns |
| --- | --- |
| `classify` | `failureCategory`, `originalFailureCategory`, `attemptNumber=1` |
| `initialize` | `patchFolder` from `patches.initialize_patch_folder` |
| `repair_java_version` | See [repairs](repairs.md#java-version-failure) |
| `repair_werror` | See [repairs](repairs.md#werror-failure) |
| `repair_compilation` | See [repairs](repairs.md#compilation-failure) |
| `record_attempt` | Appends one attempt; increments `attemptNumber` |
| `record_initial_failure` | Appends a single failed attempt; goes straight to END |

Each repair node is wrapped by `_guarded(name, fn)`, which catches any
exception and returns `{"failureCategory": "REPAIR_ERROR", "lastError": ...}`.
The message is recorded on the attempt; the traceback goes to `LOG.debug` only.

An attempt record looks like:

```json
{
  "index": 1,
  "failureCategory": "BUILD_SUCCESS",
  "outputFolder": "/…/output/gpt-6-luna/<commit>/patches/patch1",
  "successful": true,
  "error": "repair_compilation: RuntimeError: …"
}
```

`error` is present only when the repair raised. The batch runner adds file and
error metrics to each attempt afterwards — see
[evaluation harness](../evaluation/README.md#result-metrics).

## Failure categories

Produced by `maven.classify_log`, which scans the log for the **first** match in
`FAILURE_PATTERNS` — order matters. `JAVA_VERSION_FAILURE` is checked before
`BUILD_SUCCESS` deliberately: a log can contain both.

### Repairable — have a node

| Category | Detected by |
| --- | --- |
| `JAVA_VERSION_FAILURE` | `class file has wrong version X, should be Y` |
| `WERROR_FAILURE` | `warnings found and -Werror specified` |
| `COMPILATION_FAILURE` | `COMPILATION ERROR`, takari compile goal, `Exit code: COMPILATION_ERROR` |
| `TEST_FAILURE` | Maven reports failed tests or a Surefire goal failure |

### Unimplemented — recorded once, then stop

`DEPENDENCY_LOCK_FAILURE`, `DEPENDENCY_RESOLUTION_FAILURE`, `ENFORCER_FAILURE`.

### Terminal — stop the loop immediately

| Category | Meaning |
| --- | --- |
| `BUILD_SUCCESS` | The rebuild passed |
| `NOT_REPAIRED` | No errors to work on, or the model's patch was identical to the original |
| `UNKNOWN_FAILURE` | No pattern matched the log |
| `REPAIR_ERROR` | A repair node raised |

### Retried — `ERROR_MODEL_RESPONSE`

The repair rejected the model's reply: no usable edits, blocks that match
nothing, or a POM change outside what the repair may touch. This is not a
verdict on the case — models are sampled, and the same prompt can come back
usable. The attempt is recorded with `lastError` explaining the rejection,
and the next one goes back to the repair named by `rejectedFrom`, within the
usual `maxAttempts`. With no `rejectedFrom`, or a budget already spent, it
ends the case.

A patch that *applied* but left more compiler errors than it found is treated
the same way, by the compilation repair rather than by the router: the commit
is reverted with `git reset --hard HEAD~1`, `lastError` records both counts,
and the attempt keeps its original category so the loop asks again from the
tree the attempt started on. Returning `NOT_REPAIRED` there would be terminal
and would spend the whole remaining budget on one bad sample.

## Routing rules

`route_after_initialization`:
1. `BUILD_SUCCESS` → END (nothing to repair).
2. `maxAttempts < 1` → END.
3. A repair node exists for the category → that node.
4. Otherwise → `record_initial_failure` → END.

`route_after_repair`:
1. `ERROR_MODEL_RESPONSE` → the repair node for `rejectedFrom`, unless the
   attempt budget is spent or there is no such node → END.
2. Category is terminal → END.
3. `attemptNumber > maxAttempts` → END.
4. A repair node exists → that node (possibly a *different* one than last
   time; repairs may reclassify).
5. Otherwise → END.

Re-entering a repair after a rejection restores `failureCategory` from
`rejectedFrom` first, so the node, the recorded attempt input and the branch
bookkeeping all see the build failure rather than the rejection.

Because `record_attempt` increments `attemptNumber` after appending, a
`maxAttempts` of 3 yields at most three repair attempts.
Each attempt has its own patch folder. The next attempt starts from the
previous patch and uses the latest Maven log.

The recursion limit is set to `max(25, 2 * maxAttempts + 10)` — each attempt
costs two node visits (repair + record), plus headroom for `classify` and
`initialize`.

## Checkpointing

Batch runs only, controlled by `CHECKPOINT` (default on).

Each case gets `output/<model>/<commit>/checkpoint.sqlite`, with the breaking
commit as the LangGraph `thread_id`. `_run` then has three cases:

- `snapshot.next` is set → the run died part way through; resume with
  `invoke(None, config)`.
- `snapshot.values` is set and `next` is empty → the case already finished;
  return the stored state without re-running.
- Neither → fresh run from `_initial_state(request)`.

This matters because one attempt costs an LLM call plus a full Maven build in
Docker. Note that `RESTART=true` deletes the output tree, checkpoints included.

The local CLI passes no checkpointer: it runs one case against a temp sandbox
that is deleted at the end, so there is nothing to resume into.

## Running the graph standalone

`graph.py` is a library: it exports `build_graph` and nothing else — no
`main`, no argument parsing, no stdout protocol. Calling it yourself is two
lines:

```python
from update_workflow.graph import build_graph

result = build_graph().invoke(state, config={"recursion_limit": 100})
```

The evaluation harness wraps that in a command-line entry point, because it
runs each case in its own process:

```bash
python -m evaluation.case_runner case-request.json
```

The argument is a JSON file holding `{pipeline, breakingUpdate, maxAttempts}`.
The result is printed as a single `UPDATE_WORKFLOW_GRAPH_RESULT=<json>` line on
stdout; all logging goes to stderr so it cannot corrupt that line. The response
carries `result.originalFailureCategory`, `result.attempts`, and the pipeline
dict with the final `dockerImage` and `logFilePath` merged in. See
[`evaluation/README.md`](../evaluation/README.md).

## Reference

The implementation follows
[Thinking in the Graph API](https://docs.langchain.com/oss/python/langgraph/thinking-in-graph-api).
