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
- raises `RuntimeError` on a non-zero exit, with both streams in the message.
- returns the child's entire stdout as the model response. The client prints
  only the generated text, so logs cannot contaminate the repair response.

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
cost for a model, the token counts remain available and the evaluation report
shows the run as unpriced.

Each entry includes the prompt file path. The read-modify-write is protected by
an exclusive `flock`, so parallel benchmark workers do not overwrite each
other's usage records. See [configuration](configuration.md#model) for the
environment variables and [LiteLLM's cost documentation](https://docs.litellm.ai/docs/completion/token_usage)
for how LiteLLM calculates and returns call costs.
