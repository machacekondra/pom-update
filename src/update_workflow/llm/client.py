"""LiteLLM-backed model client and usage accounting."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import math
import os
import re
from typing import Any

from . import RESULT_PREFIX
from ..config import load_config

LOG = logging.getLogger(__name__)


# Token counts and costs saved for each LiteLLM request.
COST_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens",
    "prompt_cost", "completion_cost", "total_cost",
)


def _empty_usage() -> dict[str, Any]:
    """A zeroed usage record. Token fields are ints, cost fields are floats."""
    return {field: 0 if field.endswith("tokens") else 0.0 for field in COST_FIELDS}


def _value(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _model_name() -> str:
    """Return the configured LiteLLM provider/model identifier."""
    model = (os.getenv("LLM") or "").strip()
    provider, separator, model_id = model.partition("/")
    if not separator or not provider.strip() or not model_id.strip():
        raise ValueError(
            "LLM must use LiteLLM provider/model form, "
            "for example LLM=openai/gpt-6-luna."
        )
    return model


def usage_from_litellm_response(response: Any) -> dict[str, Any] | None:
    """Convert LiteLLM token usage and reported cost to our record format.

    Costs are taken only from the LiteLLM response. If LiteLLM cannot report a
    positive ``response_cost``, token counts are kept and the cost remains
    unpriced; this project does not maintain its own model price table.
    """
    response_usage = _value(response, "usage")
    if response_usage is None:
        return None

    prompt_tokens = _value(response_usage, "prompt_tokens")
    if prompt_tokens is None:
        prompt_tokens = _value(response_usage, "input_tokens", 0)
    completion_tokens = _value(response_usage, "completion_tokens")
    if completion_tokens is None:
        completion_tokens = _value(response_usage, "output_tokens", 0)

    prompt_tokens = int(prompt_tokens or 0)
    completion_tokens = int(completion_tokens or 0)
    record = _empty_usage()
    record["prompt_tokens"] = prompt_tokens
    record["completion_tokens"] = completion_tokens
    total_tokens = _value(response_usage, "total_tokens")
    if total_tokens is None:
        total_tokens = prompt_tokens + completion_tokens
    record["total_tokens"] = int(total_tokens or 0)
    record["cost_known"] = False

    # Some compatible providers put their charge directly on usage. LiteLLM's
    # own SDK reports its calculated per-call amount in _hidden_params.
    reported_cost = _value(response_usage, "cost")
    authoritative = reported_cost is not None
    if reported_cost is None:
        hidden = _value(response, "_hidden_params", {}) or {}
        reported_cost = _value(hidden, "response_cost")
        # LiteLLM uses 0.0 for models it cannot price, so only a positive
        # calculated charge distinguishes a priced call from an unknown one.
        authoritative = False

    try:
        cost = float(reported_cost)
    except (TypeError, ValueError):
        cost = math.nan
    if math.isfinite(cost) and cost >= 0 and (authoritative or cost > 0):
        # LiteLLM reports a total, not a reliable input/output split for every
        # provider. Keep the split at zero and preserve its reported total.
        record["total_cost"] = cost
        record["cost_known"] = True

    return record


def _record(usage: dict[str, Any] | None, file_path: str) -> None:
    """Persist one call's token usage and reported cost.

    Never lets an accounting problem destroy the thing being accounted for.
    This runs *after* the provider has answered and billed, so letting an
    unwritable or corrupt cost file raise here threw away a reply that had
    already been paid for.
    """
    if not usage:
        return
    entry = dict(usage)
    entry["file_path"] = file_path
    try:
        update_costs(LLMResolver(), os.getenv("LLM"), entry)
    except (OSError, ValueError, TypeError) as error:
        LOG.warning("Could not record LLM usage: %s", error)


def _completion_args(model_name: str) -> dict[str, Any]:
    """Build the LiteLLM request from the shared project settings."""
    provider, _, model_id = model_name.partition("/")
    max_tokens = int(os.getenv("MAX_TOKEN") or 4096)
    temperature = float(os.getenv("LLM_TEMP") or 0.0)

    args: dict[str, Any] = {
        "model": model_name,
        "timeout": float(os.getenv("TIMEOUT") or 600),
        "num_retries": 2,
    }

    # OpenAI reasoning models require the newer output limit field and reject
    # temperature. LiteLLM still handles the provider request and credentials.
    # Azure serves the same models, so it needs the same treatment; and the
    # o-series is `o1`/`o3`/`o4`, not every model whose name starts with "o".
    reasoning_series = bool(re.fullmatch(r"o\d+(?:-.*)?", model_id))
    advanced_openai = provider in {"openai", "azure"} and (
        reasoning_series or model_id.startswith(("gpt-5", "gpt-6"))
    )
    if advanced_openai:
        args["max_completion_tokens"] = max_tokens
        if reasoning_series:
            args["reasoning_effort"] = "high"
    else:
        args["max_tokens"] = max_tokens
        args["temperature"] = temperature

    return args


def _response_text(response: Any) -> str:
    choices = _value(response, "choices", []) or []
    if not choices:
        return ""
    message = _value(choices[0], "message")
    content = _value(message, "content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            _value(part, "text", "") or ""
            for part in content
            if _value(part, "type", "text") == "text"
        )
    return ""


def get_llm_response(prompt: str, file_path: str = "") -> str:
    """Call the configured LiteLLM model and return its generated text."""
    load_config()
    model_name = _model_name()
    args = _completion_args(model_name)
    args["messages"] = [{"role": "user", "content": prompt}]

    # Import lazily so configuration errors can be reported without importing
    # the SDK, and so the graph process itself stays independent of LiteLLM.
    import litellm

    litellm.suppress_debug_info = True
    response = litellm.completion(**args)
    _record(usage_from_litellm_response(response), file_path)
    return _response_text(response)


def _cost_file_path() -> str:
    """Path of the per-model cost file."""
    model = (os.getenv("LLM") or "unknown-model").replace("/", "-")
    return f"costs_{model}.json"


def _empty_costs() -> dict[str, Any]:
    return _empty_usage() | {"cost_known": False, "results": []}


def _keep_damaged(path: str, content: str) -> None:
    """Park unreadable cost data beside the file instead of dropping it."""
    try:
        with open(f"{path}.corrupt", "w", encoding="utf-8") as damaged:
            damaged.write(content)
    except OSError:
        LOG.debug("Could not preserve the damaged cost file", exc_info=True)


def update_costs(resolver: "LLMResolver", model_name: str | None,
                 new_cost_data: dict[str, Any]) -> None:
    """Merge one call's usage under a lock shared by parallel benchmark workers.

    Re-read inside the lock so concurrent workers do not overwrite each
    other's updates. Flush before releasing it so the next worker sees the
    completed write.
    """
    # Append mode creates an empty file without truncating one being written.
    with open(resolver.file_path, "a+", encoding="utf-8") as cost_file:
        fcntl.flock(cost_file.fileno(), fcntl.LOCK_EX)
        try:
            cost_file.seek(0)
            content = cost_file.read().strip()
            try:
                cost_data = json.loads(content) if content else {}
            except json.JSONDecodeError:
                # A half-written file from a killed worker must not stop the
                # run. Keep the damaged text beside it and start again.
                LOG.warning("Cost file %s is not valid JSON; starting a new one",
                            resolver.file_path)
                _keep_damaged(resolver.file_path, content)
                cost_data = {}
            if not isinstance(cost_data, dict):
                cost_data = {}

            model_costs = cost_data.setdefault(model_name, _empty_costs())
            # Files written before the explicit flag can still be extended.
            model_costs.setdefault("cost_known", model_costs.get("total_cost", 0) > 0)
            for field in COST_FIELDS:
                model_costs[field] += new_cost_data.get(field, 0)
            model_costs["cost_known"] = (
                model_costs["cost_known"] or new_cost_data.get("cost_known", False)
            )
            model_costs["results"].append(new_cost_data)

            cost_file.seek(0)
            cost_file.truncate()
            json.dump(cost_data, cost_file, indent=4)
            cost_file.flush()
            os.fsync(cost_file.fileno())
        finally:
            fcntl.flock(cost_file.fileno(), fcntl.LOCK_UN)

    resolver.cost_data = cost_data


class LLMResolver:
    def __init__(self, file_path: str | None = None):
        self.file_path = file_path or _cost_file_path()
        self.cost_data: dict[str, Any] = {}

    @staticmethod
    def get_model(prompt: str, file_path: str = "") -> str:
        return get_llm_response(prompt, file_path)


if __name__ == "__main__":
    load_config()
    parser = argparse.ArgumentParser(description="Get a model response via LiteLLM.")
    parser.add_argument("prompt", type=str, help="The prompt to send to the model.")
    args = parser.parse_args()

    file_prompt_path = os.path.relpath(args.prompt, start=os.getcwd())
    with open(args.prompt, "r", encoding="utf-8") as prompt_file:
        prompt_text = prompt_file.read()
    # Framed, not printed bare: see RESULT_PREFIX for why the caller cannot
    # just read our stdout.
    print(RESULT_PREFIX + json.dumps(get_llm_response(prompt_text, file_prompt_path)))
