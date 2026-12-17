# Update Workflow

A LangGraph repair runner for breaking Maven dependency updates. Given a BUMP
benchmark case whose build fails after a dependency bump, it classifies the
failure, asks an LLM for a patch, applies it, and rebuilds in Docker until the
build succeeds or the attempt limit is reached.

The Python package owns the workflow: per-case classification, failure routing,
attempt state, retry limits, Git operations, Docker builds, prompt generation,
LLM calls and patch application. A single Java helper is invoked only when an
API-diff repair needs Spoon and japicmp.

Technical documentation lives in [`docs/`](docs/README.md): architecture, the
workflow graph, repair strategies, the prompt, the LLM layer, the Java
helper, the benchmark runner, the CLI, configuration and development notes.

## Requirements

- Python 3.11+
- Java 21+ and Maven, to build the Spoon/japicmp helper
- Git and a running Podman or Docker engine for CLI container builds
- An LLM API key for the selected provider
- Docker and the BUMP records and images for benchmark runs

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .          # add ".[dev]" for the test dependencies
cp .env.example .env
mvn package               # produces target/SpoonJapicmpHelper.jar
```

Edit `.env` with `LLM=provider/model` and that provider's standard API key
variable, such as `OPENAI_API_KEY`.

### Fixing a project (CLI)

Run it in a repository whose build broke after a dependency bump:

```bash
update-workflow fix
```

It works out which dependency moved (from the working tree, or the last
commit), selects a Maven container based on the project's JDK, repairs the
failure, and shows the diff for approval. Choose a different image with
`--maven-image` or use your installed Maven with `--local-maven`.
[Container build options](docs/cli.md#build-with-a-maven-container)

Detection resolves versions the way Maven does, so it sees the shapes real
projects use: `${property}` versions, dependencies managed by
`<dependencyManagement>` with no `<version>` of their own, and every module of
a multi-module build. When the versions live in a remote parent or an imported
BOM, the move of that parent or BOM is reported instead — it is the thing that
actually changed.

```
$ update-workflow fix
Selected Java 17 from pom.xml: docker.io/library/maven:3.9.11-eclipse-temurin-17
detected: org.apache.commons:commons-lang3 3.12.0 -> 3.17.0
Checking the container's Maven runtime...
building with podman using docker.io/library/maven:3.9.11-eclipse-temurin-17... COMPILATION_FAILURE
repairing...

--- src/main/java/demo/Client.java
+++ src/main/java/demo/Client.java
@@ -2,5 +2,5 @@
...
1 file(s) changed; build passes

Apply? [y/N]
```

The repair runs on a **copy** of your project, so nothing in your working
tree or Git history changes until you approve. Useful flags: `--dry-run`,
`--yes`, `--dependency GROUP:ARTIFACT --from X --to Y` to skip detection,
`--max-attempts N`, `-v` for tracebacks.

Behind a mirror, proxy or private repository, point Maven at your own
settings file with `-s/--settings` (or `MAVEN_SETTINGS` in the environment or
`.env`). It is passed to every Maven call the run makes -- the build, the
rebuild after each repair attempt, and the jar downloads for the API diff:

```bash
update-workflow fix --settings ~/.m2/corp-settings.xml
```

Java is optional at runtime: with the helper jar built, the repair prompt
carries a Spoon/japicmp diff of the dependency's API; without it, the repair
runs on the Maven errors alone.

### Measuring it

The benchmark harness lives in [`evaluation/`](evaluation/README.md). It is
not part of the installed package — it is a checkout-only tool that drives the
installed package over BUMP benchmark cases and scores the result, so a prompt
or model change can be shown to help rather than asserted to:

```bash
pip install -e ".[evaluation]"
python -m evaluation.batch      # run the cases
python -m evaluation.report     # summarise what the run produced
```

The report reads every `output/<model>/result_repair_<model>.json` and prints
repaired/unrepaired counts, failure-category breakdowns, attempts per fix,
error deltas and cost — with a side-by-side comparison when more than one
model has been run. `--json` for machine-readable output.

## Layout

```
src/update_workflow/      the workflow package
  graph.py                LangGraph state machine
  cli/                    `update-workflow fix` for a local checkout
  builders.py             local Maven vs Docker build strategies
  config.py               environment, .env discovery, subprocess env
  maven.py                log classification and error extraction
  docker.py  git.py       image/container and checkout operations
  prompts.py  patches.py  prompt building, patch-folder bookkeeping
  edits.py                search/replace blocks from the model
  spoon.py                bridge to the Java helper
  repairs/                one module per repairable category
  llm/client.py           LiteLLM dispatch and cost accounting
java/src/main/java/       Spoon/japicmp helper (io.github.projectlightpath.SpoonJapicmpHelper)
tests/                    pytest suite for the package
docs/                     technical documentation
evaluation/               benchmark harness -- not installed, not importable
                          from the package; case lists, batch runner, report
```

The helper is a separate process, not a library: the workflow writes a JSON
request to its stdin and reads a single `UPDATE_WORKFLOW_SPOON_RESULT=` line
back from its stdout. Everything the helper logs goes to stderr so it cannot
corrupt that channel.

## Graph flow

`classify` reads the case's Maven log, then `initialize` creates the patch
output folder. Conditional edges route to a repair node for Java version,
Werror, compilation, or test failures. Each node returns the next failure
category. `record_attempt` stores the result and
routes again until the build succeeds, a terminal category is reached, or
`MAX_ATTEMPT` is exhausted. A repair may reclassify the case into a different
category, so a compilation fix can hand off to the test failure node.

Categories without repair nodes, including enforcer and dependency resolution
failures, are recorded once and stop.

If a repair node raises, the case ends with category `REPAIR_ERROR` and the
message on that attempt, rather than taking down the whole run — attempts
already completed are still reported.

The API-diff compilation path invokes the Java helper to analyse API changes
and source constructs; it does not dispatch repairs to Java.

### Checkpointing

Each case is checkpointed to `output/<model>/<commit>/checkpoint.sqlite`,
keyed on the breaking commit. An attempt costs an LLM call plus a full Maven
build, so a run that dies part way through resumes from the last completed
node instead of starting over, and a case that already finished is returned
from its checkpoint without re-running. Set `CHECKPOINT=false` to disable.
Note that `RESTART=true` deletes the output tree, checkpoints included.

The LangGraph guide used for this implementation is
[Thinking in the Graph API](https://docs.langchain.com/oss/python/langgraph/thinking-in-graph-api).

## Configuration

All settings come from `.env`; see `.env.example` for the full list.

| Variable | Default | Purpose |
| --- | --- | --- |
| `BENCHMARK_PATH` | `benchmark` | Directory of BUMP case JSON records |
| `SPECIFIC_FILE` | *(empty)* | Comma-separated breaking commits to process |
| `APIDIFF_FILE` | *(empty)* | Case list used when `SPECIFIC_FILE` is unset |
| `MAX_ATTEMPT` | `3` | Repair attempts per case |
| `BATCH_WORKERS` | `4` | Cases processed in parallel |
| `COMMAND_TIMEOUT` | `3600` | Per-child-process ceiling, in seconds |
| `RESTART` | `false` | Clears `projects/` and `output/`, including results |

Results land in `output/<model>/result_repair_<model>.json`. Cases that ended
without a verdict — a rate limit, a timeout, anything that produced
`REPAIR_ERROR` — are parked in `output/<model>/incomplete_<model>.json`
instead, so a transient failure is not recorded as "the model could not fix
this" and the next run retries the case.

Two selection details worth knowing: with `SPECIFIC_FILE` unset, only commits
listed in `APIDIFF_FILE` are selected, so leaving both empty processes nothing.
The batch runner accepts records whose initial `failureCategory` is
`COMPILATION_FAILURE` or `TEST_FAILURE`.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The suite covers the parts that run without Docker or an LLM: failure
classification, Maven error-log parsing, graph routing, and cost accounting
including concurrent writers. The repair actions themselves are not covered.

## Benchmark data

`benchmark/` is intentionally empty; the BUMP dataset is not part of this
repository. Put its JSON case records there or point `BENCHMARK_PATH` at the
dataset. `data/` holds the case lists used for selection.
