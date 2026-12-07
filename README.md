# LangGraph

The Python graph owns per-case classification, failure routing, attempt state, retry limits, Git operations, Docker builds, prompt generation, LLM calls, and patch application. A small Java helper is called only when an API-diff repair needs Spoon and japicmp.

## Requirements

- Java 21 and Maven (only needed to build the Spoon/japicmp helper)
- Python 3 with pip
- Git and Docker command-line tools, with Docker daemon access
- An LLM API key for the selected provider
- BUMP benchmark JSON records and any Docker images referenced by those records

## Setup

From this directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
mvn -pl core -am package
```

Edit `.env` with the benchmark path, model/provider, and API key. Start the Python batch runner:

```bash
python core/src/main/python/update_batch.py
```

Set `SPECIFIC_FILE` to a breaking commit hash to process selected case(s). The default `benchmark/` directory is intentionally empty because the BUMP dataset is not part of this source project. Put its JSON case records there or point `BENCHMARK_PATH` at the dataset location.

`RESTART` controls whether existing project/output folders are cleared. `MAX_ATTEMPT` sets the graph retry limit, and `BATCH_WORKERS` sets batch parallelism (default `4`). Results are stored in the model-specific output directory as `result_repair_<model>.json`.

The batch runner uses `core/src/main/python/update_graph.py` for each case. Override it with `LANGGRAPH_SCRIPT`; use `PYTHON_EXECUTABLE` to select the Python environment that has LangGraph and the provider packages installed. API-diff pipelines use `UPDATE_WORKFLOW_JAVA_CLASSPATH`, which defaults to the built `core/target/SpoonJapicmpHelper.jar`. Baseline repair does not need Java at runtime.

## Graph flow

`classify` reads the case's Maven log, then `initialize` creates the patch output folder. Conditional edges route to Java-version, Werror, compilation, or currently unimplemented-category Python actions. Each action returns the next failure category; `record_attempt` stores the result and routes again until the build succeeds, a terminal failure occurs, or `MAX_ATTEMPT` is reached. The API-diff compilation path invokes the Java helper to analyze API changes and source constructs; it does not dispatch repairs to Java.

The LangGraph guide used for this implementation is [Thinking in the Graph API](https://docs.langchain.com/oss/python/langgraph/thinking-in-graph-api).

## Project layout

- `core/src/main/python/update_graph.py` — LangGraph state machine
- `core/src/main/python/update_batch.py` — Python replacement for the former Java `Bump` batch runner
- `core/src/main/python/update_actions.py` — Python classifier, Git/Docker actions, prompts, and patch handling
- `core/src/main/java/se/kth/SpoonJapicmpHelper.java` — JSON bridge for Spoon/japicmp analysis
- `llm/` — Python model provider clients
- `analysis/` — API-diff and Java-version exclusion lists

This project is self-contained with respect to source code and build modules. Benchmark case records, Docker images, Docker itself, and model credentials remain external inputs.
