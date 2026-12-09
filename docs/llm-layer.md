# LLM layer

`src/update_workflow/llm/` — everything that talks to a model provider.

```
repairs/compilation.py
      |  request_model(prompt_path) -> str
      v
llm/invoke.py              runs the client as a child process
      |  python -m update_workflow.llm.client <prompt-file>
      v
llm/client.py              LLMType -> init_* -> provider class; cost accounting
      |                                              ^
      v                                              |
llm/providers/{openai,anthropic,gemini,openrouter}.py |
      |  .usage                                       |
      +-------------> llm/pricing.py -----------------+
                      (token counts -> cost record)
```

## The subprocess boundary

`invoke.request_model(prompt_path)`:

- defaults the interpreter to `sys.executable` rather than a bare `python3` —
  a bare `python3` is very likely a different environment without the provider
  SDKs installed. `PYTHON_EXECUTABLE` overrides it.
- runs `-m $LLM_CLIENT_MODULE` (default `update_workflow.llm.client`) from the
  repository root, with `config.subprocess_env()` so `src/` is importable.
- raises `RuntimeError` on a non-zero exit, with both streams in the message.
- returns the child's **entire stdout** as the model response.

That last point is the contract: the client prints the response and nothing
else. Anything else written to stdout ends up inside the "model reply" that
`extract_class` then parses.

The call is subject to `COMMAND_TIMEOUT` like every other child process, in
addition to any per-provider `TIMEOUT`.

## Dispatch

`client.LLMType` is an enum over the four supported providers, with the
environment variable `LLM_TYPE` holding the value:

| `LLM_TYPE` | Enum member | Key variable | Module |
| --- | --- | --- | --- |
| `openai` | `OPENAI` | `API_KEY` (+ optional `API_KEY_ORGANIZATION`) | `providers/openai.py` |
| `anthropic` | `ANTHROPIC` | `ANTHROPIC_API_KEY` | `providers/anthropic.py` |
| `google` | `GEMINI` | `GOOGLE_API_KEY` | `providers/gemini.py` |
| `openrouter` | `OPENROUTE` | `OPENROUTER_API_KEY` (+ optional `OPENROUTER_PROVIDER`) | `providers/openrouter.py` |

`LLM` holds the model name. An unrecognised `LLM_TYPE` exits with the list of
valid values rather than a `ValueError` traceback.

Provider modules are imported lazily inside the `init_*` functions, so a
missing or broken SDK for a provider you are not using cannot break the run.

The `providers/` modules deliberately shadow the SDK names they wrap
(`anthropic.py` imports `anthropic`). That is safe only because they are
imported as `update_workflow.llm.providers.*` and the directory is never placed
on `sys.path` directly.

## Provider notes

**OpenAI** (`OpenAiModel`) — streams by default and concatenates deltas. Uses
`max_completion_tokens`, not `max_tokens`: newer models reject the latter.
Models whose name starts with `o` get `reasoning_effort="high"` and a
non-streaming call. `gpt-5`/`gpt-6` names omit `temperature` because those
models reject it. The organization is passed to the client constructor —
setting it on the module only affects the legacy global API.

**Anthropic** (`AnthropicModel`) — `max_tokens` is clamped to 8192. The reply is
assembled by joining every block with `type == "text"`, rather than assuming
`content[0]` is one: with extended thinking the first block is a thinking
block, and indexing it blindly raises `AttributeError`.

**Gemini** (`GoogleModels`) — uses the legacy `google.generativeai` SDK.
`genai.configure()` runs before the model is constructed, not after. Response
text is dug out with `extract_text`.

**OpenRouter** (`OpenRouterModels`) — a plain `requests` POST. `OPENROUTER_PROVIDER`
pins the upstream provider with `allow_fallbacks: false`. An `error` key in the
response body raises. Unlike the OpenAI and Anthropic SDKs, which retry
429/5xx twice internally, `requests` retries nothing — so this provider does
its own: three attempts, honouring `Retry-After` when present and otherwise
backing off exponentially from two seconds, capped at a minute.

Empty-string handling is deliberate throughout: `int(os.getenv("MAX_TOKEN") or
4096)` rather than `os.getenv("MAX_TOKEN", "4096")`, because an unset *or
empty* variable both used to reach `int()` and raise a bare `TypeError`.

## Cost accounting

Every provider exposes the same `.usage` attribute after a call — a cost
record built by `pricing.usage_for` — and `client._record` is the single place
that writes it. A provider that could not report usage sets `None` and records
nothing, rather than a zeroed row that would read as a free call.

Each call appends to `costs_<model>_<pipeline>.json` in the working directory
(the repository root, since children run with `cwd=ROOT`). The path is computed
on demand by `_cost_file_path` — computing it in the class body made importing
the module raise `AttributeError` whenever `LLM` happened to be unset.

Structure:

```json
{
  "gpt-6-luna": {
    "prompt_tokens": 12044, "completion_tokens": 3310, "total_tokens": 15354,
    "prompt_cost": 0.001204, "completion_cost": 0.001655, "total_cost": 0.002859,
    "results": [ { "...one entry per call...", "file_path": "output/…_prompt.txt" } ]
  }
}
```

`update_costs` does the whole read-modify-write under an exclusive `flock`, and
re-reads the file *inside* the lock. A batch run starts `BATCH_WORKERS` copies
of the client concurrently, all writing the same file; previously each process
read, mutated and rewrote independently and concurrent updates were lost. The
file is opened `a+` so it is created if absent without truncating one a
concurrent worker is already writing.
`tests/test_cost_tracking.py` covers this with real concurrent writers.

### Pricing

`llm/pricing.py` holds the built-in rates for GPT-6 and newer OpenAI models.
Keys are matched as **prefixes**, so a dated release such as
`gpt-6-luna-2026-12-01` resolves to its family's rate.

Rates are standard list prices in USD per million tokens, refreshed on
2026-12-09. They can go stale, so there are two escape hatches:

- `LLM_PRICE_PROMPT` / `LLM_PRICE_COMPLETION` override the rate for whatever
  model the run uses. A malformed value falls back to the table rather than
  raising.
- An unlisted model reports its token counts with cost left at 0.0 rather than
  raising — an unknown model used to raise `KeyError` and kill the whole repair
  attempt. OpenRouter reports its per-request charge when the API provides it.
  `python -m evaluation.report` distinguishes an unpriced run from a genuinely free
  run by printing `unpriced`.

GPT-6 Luna's rate changes above 272k prompt tokens. These estimates use
standard rates and do not account for cached input discounts or special
processing modes.

### Why a streamed OpenAI call used to report nothing

A streamed completion carries no usage unless the caller asks for it. The
provider now sends `stream_options={"include_usage": True}` and reads the
final chunk, which has usage and no choices. Endpoints that reject the option
(OpenAI-compatible proxies) are retried once without it: losing the usage
record is acceptable, losing the repair is not.

## Running the client directly

```bash
python -m update_workflow.llm.client path/to/prompt.txt
```

Useful for checking credentials before spending a build on finding out, and for
reproducing a single prompt from a patch folder.

## Adding a provider

1. Write `llm/providers/<name>.py` with a class exposing `_generate_response()`
   that sets `self.usage` from `pricing.usage_for(model, prompt_tokens,
   completion_tokens)`, or leaves it `None` when the API reports no usage.
2. Add a member to `LLMType` and an `init_<name>` function in `client.py` that
   imports the module lazily, calls `_record(model.usage, file_path)`, and is
   registered in `LLMResolver.get_model`.
3. Add its models to `pricing.RATES`, or rely on the `LLM_PRICE_*` override.
4. Add the key variable to `PROVIDER_KEYS` in `cli/main.py` so
   `update-workflow fix` can pre-flight it.
5. Add the variable to `.env.example` and
   [configuration.md](configuration.md).
