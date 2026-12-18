# LLM layer

`src/update_workflow/llm/` — the subprocess boundary and LiteLLM adapter used
for every model call. This uses the [LiteLLM Python SDK](https://docs.litellm.ai/docs/python_sdk),
not a separately hosted LiteLLM proxy.

```
repairs/compilation.py
      |  request_model(prompt_path) -> str
      v
llm/invoke.py              runs the client as a child process
      |  python -m update_workflow.llm.client <prompt-file>
      v
llm/client.py              sends the LiteLLM request,
      |                      records normalized usage and returns text
      v
costs_<model>.json         per-call token counts and reported cost
```

## The subprocess boundary

`invoke.request_model(prompt_path)`:

- defaults the interpreter to `sys.executable`; `PYTHON_EXECUTABLE` overrides
  it.
- runs `-m $LLM_CLIENT_MODULE` (default `update_workflow.llm.client`) from the
  repository root, with `config.subprocess_env()` so `src/` is importable.
- raises `RuntimeError` on a non-zero exit, with the tail of both streams in
  the message (`process.MAX_ERROR_OUTPUT_CHARS` each — the message ends up in
  `lastError` and in the harness's results JSON).
- reads the reply off the last `UPDATE_WORKFLOW_LLM_RESULT=` line, which
  carries the generated text JSON-encoded onto one line, the way the
  [Java helper](java-helper.md) frames its own result.

The framing matters. The reply used to be the child's *entire* stdout, on the
reasoning that the client prints only the generated text — but it shares a
process with LiteLLM and the provider SDKs, and one line from any of them
ends up inside the model's answer. That is not cosmetic: the test repair
reads `TEST_LOCALE=` off the **first** line of a reply and `REPAIR_NOTE=` off
the **last**, so a single stray line silently disables either.

A custom `LLM_CLIENT_MODULE` that simply prints the reply still works: with no
framed line, the child's stdout is used as before.

The child process keeps LiteLLM out of the graph process. The call is subject
to `COMMAND_TIMEOUT` and the per-request `TIMEOUT` setting.

## Provider and model selection

Set `LLM` to the full LiteLLM `provider/model` identifier, for example
`openai/gpt-6-luna`, `anthropic/claude-sonnet-5`, or `ollama/llama3.2`. Set
credentials and endpoint settings using the provider's standard LiteLLM
environment variables. There is no separate provider selector or project
specific API-key mapping.

LiteLLM normalizes the chat completion interface and token usage across
providers. OpenAI reasoning models (`o*`, `gpt-5*`, and `gpt-6*`) use
`max_completion_tokens`; other models use `max_tokens`. OpenAI reasoning
models omit temperature, and `o*` models use high reasoning effort. The
`MAX_TOKEN`, `LLM_TEMP`, `TIMEOUT`, and retry settings apply in the adapter.

## Cost accounting

The adapter records normalized input/output token counts and the per-call
`response_cost` reported by LiteLLM in `costs_<model>.json`. It does not
estimate prices or maintain a project price table. If LiteLLM cannot report a
cost for a model, the token counts remain available and the run is recorded
as unpriced.

Each entry includes the prompt file path. The read-modify-write is protected by
an exclusive `flock`, so concurrent runs sharing a working directory do not
overwrite each other's usage records.

Accounting never destroys what it is accounting for. Recording happens *after*
the provider has answered and billed, so a cost file that cannot be written or
parsed is logged and skipped rather than raised — letting it propagate threw
away a reply that had already been paid for. A cost file that is not valid
JSON, which is what a killed worker leaves behind, is moved aside as
`costs_<model>.json.corrupt` and a fresh one started.

See [configuration](configuration.md#model) for the
environment variables and [LiteLLM's cost documentation](https://docs.litellm.ai/docs/completion/token_usage)
for how LiteLLM calculates and returns call costs.
