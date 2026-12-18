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

## Repair behaviour

| Variable | Default | Effect |
| --- | --- | --- |
| `MAX_ATTEMPT` | `3` | Repair attempts per case; also the CLI's `--max-attempts` default |
| `MAVEN_SETTINGS` | *(unset)* | `settings.xml` for the CLI, equivalent to `--settings` |

Truthy values for booleans: `1`, `true`, `yes`, `on` (case-insensitive).
Anything else is false.

## Model

| Variable | Default | Effect |
| --- | --- | --- |
| `LLM` | *(required)* | LiteLLM model identifier in `provider/model` form. Also names the output folder and results file, with `/` → `-` |
| Provider credentials | | Set the provider's standard LiteLLM environment variable, such as `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY` |
| `MAX_TOKEN` | `4096` | Output token cap |
| `LLM_TEMP` | `0` | Temperature; omitted for OpenAI reasoning models that do not accept it |
| `TIMEOUT` | `600` in code, `120` in `.env.example` | Per-request timeout |

The project uses the LiteLLM Python SDK directly. Set `LLM` to the full
provider/model identifier and configure that provider's standard credentials
and endpoint variables. LiteLLM's per-call reported cost is saved when
available; otherwise the run still records token counts and is shown as
unpriced. The project does not keep its own model price table.

For example, to call an OpenAI model:

```ini
LLM=openai/gpt-6-luna
OPENAI_API_KEY=...
```

For a local Ollama model, use:

```ini
LLM=ollama/llama3.2
OLLAMA_API_BASE=http://localhost:11434
```

Empty strings are treated as unset for the numeric settings.

## Execution

| Variable | Default | Effect |
| --- | --- | --- |
| `COMMAND_TIMEOUT` | `3600` | Wall-clock ceiling in seconds for **any** child process — Maven, Docker, the LLM call |
| `LOG_LEVEL` | `INFO` (`ERROR` for the CLI) | Root log level |
| `PYTHON_EXECUTABLE` | `sys.executable` | Interpreter for child processes |
| `LLM_CLIENT_MODULE` | `update_workflow.llm.client` | Module `invoke.py` spawns per LLM call |
| `UPDATE_WORKFLOW_JAVA_CLASSPATH` | `<working dir>/target/SpoonJapicmpHelper.jar`, only if that file exists | Classpath for the Spoon/japicmp helper. Left unset when the jar is not built, so `spoon.py` can say so rather than the JVM failing to load a main class |

`PYTHON_EXECUTABLE` defaults to the running interpreter rather than a bare
`python3`, which is very likely a different environment without the provider
SDKs installed. The last three are overridable mainly for testing.

## Rebuilding on a newer JDK

| Variable | Default | Effect |
| --- | --- | --- |
| `JAVA_BASE_IMAGE` | *(unset)* | Image used when a dependency now needs a newer JDK than the build ran on |
| `JAVA_BASE_IMAGE_JAVA_17` | *(unset)* | Per-version override, selected when the repair targets Java 17 |

There is no default image. With neither set, the Java-version repair reports
that it has nowhere to rebuild rather than guessing at a tag.

`config.subprocess_env()` additionally prepends `<root>/src` to `PYTHONPATH`
for every child, so the package is importable from a plain checkout without
`pip install`.

## Where output goes

```
<output>/<model>/<case>/patches/patchN/   prompts, responses, diffs, logs
costs_<model>.json                     token/cost accounting (see below)
```

`<model>` is `LLM` with `/` replaced by `-`. The cost file uses the same
spelling and is written in `config.working_directory()`: the repository root
in a checkout, and the directory you invoked the tool from otherwise. The CLI
writes its patch folder into a temp workspace that is deleted when it exits,
so in normal use the cost file is the only thing left behind.

## Minimal working `.env`

```ini
LLM=openai/gpt-6-luna
OPENAI_API_KEY=sk-…
MAX_ATTEMPT=3
```

Enough for `update-workflow fix`.
