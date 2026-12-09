# Configuration

Everything is configured through the environment. `config.load_config(start)`
searches for `.env` from `start` upwards -- the project being repaired, for
`update-workflow fix` -- and falls back to the repository's own `.env` when
running from a checkout. It loads with `override=False`, so a real environment
variable always wins over the file. Copy `.env.example` to `.env` to start.

The search matters for an installed package: your `.env` lives in the project
you are repairing, not beside the wheel. Anchoring on the repository root, as
this used to, meant a pip-installed run read no `.env` at all.

`.env` and `.env.*` are gitignored (`.env.example` is re-admitted); so are
`projects/`, `output/` and `costs_*.json`.

## Paths

| Variable | Default | Read by | Effect |
| --- | --- | --- | --- |
| `BENCHMARK_PATH` | `evaluation/benchmark` | `evaluation/batch.py` | Directory of BUMP case JSON records |
| `PROJECTS_PATH` | `projects` | `evaluation/batch.py` | Where per-case project snapshots are written |
| `OUTPUT_PATH` | `output` | `evaluation/batch.py` | Root of the output tree; results land in `<OUTPUT_PATH>/<model>/` |
| `APIDIFF_FILE` | `evaluation/data/api_diff.txt` | `evaluation/batch.py` | Case list used when `SPECIFIC_FILE` is unset |
| `JAVA_VERSION_INCOMPATIBILITY_FILE` | `evaluation/data/java_version_incompatibility.txt` | `evaluation/batch.py` | Commits to exclude from every run |

Relative values are resolved against the repository root, not the working
directory. `~` is expanded.

## Case selection

| Variable | Default | Effect |
| --- | --- | --- |
| `SPECIFIC_FILE` | *(empty)* | Comma-separated breaking commits to process; when set, `APIDIFF_FILE` is ignored |
| `RESTART` | `false` | Clears `projects/` and `output/` — **including results and checkpoints** — before the run |

⚠ With `SPECIFIC_FILE` **and** `APIDIFF_FILE` both empty, no case is selected
and the run is a no-op. See
[case selection](../evaluation/README.md#case-selection).

## Repair behaviour

| Variable | Default | Effect |
| --- | --- | --- |
| `PIPELINE` | `BASELINE` | Prompting strategy; see [the full list](pipelines-and-prompts.md#pipelineflags). An unrecognised value raises |
| `MAX_ATTEMPT` | `3` | Repair attempts per case; also the CLI's `--max-attempts` default |
| `CHECKPOINT` | `true` | Resume cases from `output/<model>/<commit>/checkpoint.sqlite` |
| `MAVEN_SETTINGS` | *(unset)* | `settings.xml` for the CLI, equivalent to `--settings` |

Truthy values for booleans: `1`, `true`, `yes`, `on` (case-insensitive).
Anything else is false.

## Model

| Variable | Default | Effect |
| --- | --- | --- |
| `LLM_TYPE` | *(required)* | `openai`, `anthropic`, `google`, or `openrouter` |
| `LLM` | *(required)* | Model name; also names the output folder and results file, with `/` → `-` |
| `API_KEY` | | OpenAI key |
| `API_KEY_ORGANIZATION` | | OpenAI organization, optional |
| `ANTHROPIC_API_KEY` | | Anthropic key |
| `GOOGLE_API_KEY` | | Gemini key |
| `OPENROUTER_API_KEY` | | OpenRouter key |
| `OPENROUTER_PROVIDER` | | Pin one upstream provider, with fallbacks disabled |
| `MAX_TOKEN` | `4096` | Output token cap; Anthropic clamps it to 8192 |
| `LLM_TEMP` | `0` | Temperature; ignored by `gpt-5`/`gpt-6` and `o*` models |
| `TIMEOUT` | `600` in code, `120` in `.env.example` | Per-request timeout, OpenAI only |
| `LLM_PRICE_PROMPT` | *(table)* | Override the prompt rate, USD per million tokens |
| `LLM_PRICE_COMPLETION` | *(table)* | Override the completion rate, USD per million tokens |

The two price overrides exist because `llm/pricing.py` carries list prices
that go stale. Set them when the built-in number is wrong or your model is not
listed; an unlisted model still reports token counts, with cost left at 0.0.

Empty strings are treated as unset for the numeric settings.

## Execution

| Variable | Default | Effect |
| --- | --- | --- |
| `BATCH_WORKERS` | `4` | Cases processed in parallel; each drives its own Docker build |
| `COMMAND_TIMEOUT` | `3600` | Wall-clock ceiling in seconds for **any** child process — Maven, Docker, the LLM call, a case graph |
| `LOG_LEVEL` | `INFO` (`ERROR` for the CLI) | Root log level |
| `PYTHON_EXECUTABLE` | `sys.executable` | Interpreter for child processes |
| `CASE_RUNNER_MODULE` | `evaluation.case_runner` | Module the batch runner spawns per case |
| `LLM_CLIENT_MODULE` | `update_workflow.llm.client` | Module `invoke.py` spawns per LLM call |
| `UPDATE_WORKFLOW_JAVA_CLASSPATH` | `<working dir>/target/SpoonJapicmpHelper.jar`, only if that file exists | Classpath for the Spoon/japicmp helper. Left unset when the jar is not built, so `spoon.py` can say so rather than the JVM failing to load a main class |

`PYTHON_EXECUTABLE` defaults to the running interpreter rather than a bare
`python3`, which is very likely a different environment without the provider
SDKs installed. The last three are overridable mainly for testing.

`config.subprocess_env()` additionally prepends `<root>/src` to `PYTHONPATH`
for every child, so the package is importable from a plain checkout without
`pip install`.

## Where output goes

```
projects/<commit>/                          snapshot + jars (batch only)
output/<model>/result_repair_<model>.json   results, keyed by breaking commit
output/<model>/incomplete_<model>.json      cases that reached no verdict
output/<model>/<commit>/checkpoint.sqlite   LangGraph checkpoint
output/<model>/<commit>/patches/patchN/     prompts, responses, diffs, logs
costs_<model>_<pipeline>.json               token/cost accounting (see below)
```

Read the first two with `python -m evaluation.report`.

`<model>` is `LLM` with `/` replaced by `-`; the cost file replaces it with
`_`. The cost file is written in `config.working_directory()`: the repository
root in a checkout -- which is where `python -m evaluation.report` looks for
it -- and the directory you invoked the tool from otherwise. The CLI writes
its patch folder into a temp workspace that is deleted when it exits.

## Minimal working `.env`

```ini
LLM_TYPE=openai
LLM=gpt-6-luna
API_KEY=sk-…
PIPELINE=BASELINE
MAX_ATTEMPT=3
```

Enough for `update-workflow fix`. A batch run additionally needs
`BENCHMARK_PATH` populated and either `SPECIFIC_FILE` or `APIDIFF_FILE` set.
