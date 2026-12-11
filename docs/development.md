# Development

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env            # then set LLM=provider/model and its credentials
mvn package                     # target/SpoonJapicmpHelper.jar
```

Requirements: Python 3.11+, Java 21+ and Maven (for the helper), Git and
Docker CLIs with daemon access, an API key for the chosen provider.

Only the API-diff pipelines need the helper jar at runtime, and only the batch
runner and the Java-version repair need Docker. A baseline
`update-workflow fix` needs neither.

Entry points (`pyproject.toml`):

| Command | Target |
| --- | --- |
| `update-workflow` | `update_workflow.cli.main:main` |

## Tests

```bash
pytest
```

`pythonpath = ["src"]` is set in `pyproject.toml`, so the suite runs against a
plain checkout too. CI (`.github/workflows/tests.yml`) runs it on Python 3.11,
3.12 and 3.13, and separately builds the Java helper on JDK 21 and checks the
jar is runnable by main class.

The suite covers the parts that run without Docker or a real LLM:

| File | Covers |
| --- | --- |
| `test_classify.py` | Each failure pattern, pattern precedence (`JAVA_VERSION_FAILURE` beats `BUILD_SUCCESS`), undecodable log bytes |
| `test_maven_errors.py` | Error grouping by file, the `store_errors` → batch-reader round trip, same-named classes in different packages, artifact-name length |
| `test_graph_routing.py` | The routing predicates in isolation: every repairable category has a node, unimplemented ones record once and do not spin, terminal categories and the attempt limit stop the loop, `maxAttempts=0` |
| `test_graph_execution.py` | The compiled graph with stubbed repairs: a crash is recorded and earlier attempts survive, success stops immediately, exhaustion, checkpoint reuse |
| `test_repairs.py` | `repair_compilation` with the model and the build stubbed and everything else real: patch applied and rebuilt, prompt contents, no code block, unchanged patch, empty log, artifacts written, same-named classes, the Git branch and the recoverable original, no half-applied patch when one file aborts; the whole failing set in one call, edits routed to the file each names, a path that was not offered refused, a whole-class reply refused as ambiguous when several files are in play, the caller map reaching the prompt with project-relative paths and capped, a helper with no caller map at all; plus the Java-version repair refusing local build mode |
| `test_batch_results.py` | What reaches the results file: verdicts recorded, infrastructure failures parked as incomplete and retried, a late error discarding the case, and the `select_cases` rules |
| `test_report.py` | Repaired/unrepaired counts, summed error metrics, incomplete reported separately, unpriced runs, multi-model discovery |
| `test_prompts.py` | What reaches the model: no API section without API data, no empty promise of one, API-line de-duplication, the whole failing set in one prompt with each file's errors attributed to it, and the caller map with its compatibility constraint |
| `test_cli.py` | Bump detection end to end (uncommitted, committed, none, several), changed-file collection |
| `test_detect.py` | Version resolution: properties, dependencyManagement, imported BOMs, remote parents, multi-module, one property moving several artifacts, and what must *not* count (plugin dependencies, unused managed entries) |
| `test_cost_tracking.py` | Concurrent writers do not lose updates, cost-file naming without env, LiteLLM-reported cost and unpriced token usage |
| `test_config_discovery.py` | `.env` found in the project and in a parent, the environment winning over the file, the checkout fallback, checkout detection, and the helper-jar default |
| `test_edits.py` | Search/replace: parsing blocks out of prose and fences, the path above a block and the run of blocks that inherits it, exact and indentation-tolerant matching, ambiguous and unmatched sections rejected rather than guessed, sequential edits, and elision detection |
| `test_extract_class.py` | Which fenced block is the patch: a plan that quotes a snippet first, before/after replies, every Java type declaration, and the fallback when none declares one |
| `test_werror.py` | The POM rewrite: every occurrence relaxed, comments and the default namespace preserved, no backup file, an unparseable POM survived |

**Not covered:** the Java-version and Werror repairs, Docker handling, live
LiteLLM provider calls, and the Java helper's analysis. Changes there need manual
verification — the single-case script is the cheapest route:

```bash
./evaluation/run-bump-case.sh <40-char-commit>.json
```

## Extending

### A new failure category

1. Add the pattern to `maven.FAILURE_PATTERNS`, minding **order** — the first
   match wins, so put a specific pattern above a general one.
2. Decide its fate: `graph.REPAIRABLE_CATEGORIES` +
   `graph.REPAIR_NODES` + a module under `repairs/`, or
   `graph.UNIMPLEMENTED_CATEGORIES` (recorded once, then stop), or
   `graph.TERMINAL_CATEGORIES`.
3. Register the node in `build_graph` and add the edge to `record_attempt`.
4. Add cases to `test_classify.py` and `test_graph_routing.py`.

### A new repair

Write `repairs/<name>.py` with one function taking the state and returning a
delta. It should:

- call `_common.prepare(state)` first;
- create a branch via `git.new_branch` (guarding on `previousFailureCategory`
  if consecutive attempts should share one branch);
- build through `builders.builder_for(state)` rather than calling Docker or
  Maven directly, so it works under both front ends;
- return `failureCategory` from `classify_log` of the **new** log, plus
  `logFilePath`, plus `dockerImage` if the build produced one;
- omit keys it did not change — the delta is merged into the state.

Export it from `repairs/__init__.py`. The graph's `_guarded` wrapper handles
exceptions, so a repair may raise rather than inventing an error category.

### A new pipeline

See [pipelines-and-prompts.md](pipelines-and-prompts.md#adding-a-pipeline).

### A different provider or model

Set `LLM` to a LiteLLM `provider/model` identifier and add that provider's
standard credentials or endpoint settings to the environment. See
[LLM configuration](configuration.md#model).

## Conventions

- **Shell out through `process.run`.** It is the single place the package calls
  `subprocess.run`, and the only way `COMMAND_TIMEOUT` is applied
  consistently. `evaluation/batch.py` is the exception: it has its own
  `_command`, which reads `COMMAND_TIMEOUT` from the environment directly.
- **Everything in the state must be JSON-serialisable.** It is checkpointed to
  SQLite and shipped through a temp file to a subprocess. Derive objects from
  the state (as `builder_for` does) instead of storing them.
- **Declare state keys in `RepairState`.** LangGraph silently drops the rest.
- **Keep stdout clean in child processes.** The graph, the LLM client and the
  Java helper all have callers parsing their stdout. Log to stderr.
- **Modules are small and single-purpose.** Classification lives in
  `maven.py`, Git in `git.py`, Docker in `docker.py`; a repair composes them
  rather than reimplementing them.

## Layout

```
src/update_workflow/
  graph.py                LangGraph state machine
  config.py               .env discovery, subprocess env, timeout
  process.py              the single subprocess wrapper
  maven.py                classification, error parsing, source resolution
  builders.py             Local vs Docker build strategies
  docker.py  git.py       image/container and checkout operations
  prompts.py  patches.py  prompt building, patch-folder bookkeeping
  edits.py                search/replace blocks: parse, apply, report failures
  spoon.py                bridge to the Java helper
  repairs/                one module per repairable category
  llm/client.py           LiteLLM dispatch and cost accounting
  llm/invoke.py           runs the client as a child process
  cli/                    `update-workflow fix`

java/src/main/java/       Spoon/japicmp helper
tests/                    pytest suite for the package
evaluation/               the benchmark harness -- not installed, not
                          importable from the package; see its README
```
