"""Token accounting and pricing, in one place.

Every provider used to carry its own copy of the usage dict, its own price
table and its own rate lookup. Three consequences: the tables drifted apart,
two of the four providers never recorded anything at all, and the default
model (`gpt-4o-mini`) appeared in no table, so even a tracked run reported a
cost of zero.

Rates are **list prices in USD per million tokens**, correct to the best of
our knowledge when written and certain to go stale. They are a convenience,
not a billing source. Two escape hatches:

* `LLM_PRICE_PROMPT` / `LLM_PRICE_COMPLETION` override the rate for whatever
  model the run is using. Set them when the built-in number is wrong, or when
  you are on a model nobody has added here.
* An unknown model still reports its **token counts** with cost left at 0.0.
  Tokens are always known; prices are only known for the models listed below.
  Guessing a rate would be worse than reporting none.
"""

from __future__ import annotations

import os
from typing import Any

#: The six numbers every cost record carries.
COST_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens",
    "prompt_cost", "completion_cost", "total_cost",
)

#: model prefix -> {prompt, completion, [over_128k: {prompt, completion}]}
#:
#: Keys are matched as **prefixes**, longest first, so a dated or versioned
#: release (`claude-3-5-sonnet-20241022`, `gpt-4o-mini-2024-07-18`) picks up
#: its family's rate without needing its own entry.
RATES: dict[str, dict[str, Any]] = {
    # OpenAI
    "gpt-4o-mini": {"prompt": 0.15, "completion": 0.60},
    "gpt-4o": {"prompt": 2.50, "completion": 10.00},
    "gpt-4.1-mini": {"prompt": 0.40, "completion": 1.60},
    "gpt-4.1": {"prompt": 2.00, "completion": 8.00},
    "o3-mini": {"prompt": 1.10, "completion": 4.40},
    "o4-mini": {"prompt": 1.10, "completion": 4.40},

    # Anthropic
    "claude-3-5-haiku": {"prompt": 0.80, "completion": 4.00},
    "claude-3-5-sonnet": {"prompt": 3.00, "completion": 15.00},
    "claude-3-7-sonnet": {"prompt": 3.00, "completion": 15.00},
    "claude-haiku-4": {"prompt": 1.00, "completion": 5.00},
    "claude-sonnet-4": {"prompt": 3.00, "completion": 15.00},
    "claude-opus-4": {"prompt": 15.00, "completion": 75.00},

    # Google
    "gemini-1.5-pro-001": {
        "prompt": 3.50, "completion": 10.50,
        "over_128k": {"prompt": 7.00, "completion": 21.00},
    },
    "gemini-1.5-pro-002": {
        "prompt": 1.25, "completion": 5.00,
        "over_128k": {"prompt": 2.50, "completion": 10.00},
    },
    "gemini-2.0-flash-001": {"prompt": 0.1, "completion": 0.4},

    # OpenRouter
    "deepseek-v2.5": {"prompt": 2.00, "completion": 2.00},
    "deepseek-v3": {"prompt": 0.14, "completion": 0.28},
    "deepseek/deepseek-chat": {"prompt": 0.14, "completion": 0.28},
    "deepseek/deepseek-chat:free": {"prompt": 0.14, "completion": 0.28},
    "qwen/qwen2.5-32b-instruct": {"prompt": 0.79, "completion": 0.79},
}

#: Google charges a higher rate above this prompt size for some models.
LONG_CONTEXT_THRESHOLD = 128_000


def empty_usage() -> dict[str, Any]:
    """A zeroed cost record. Token fields are ints, cost fields are floats."""
    return {field: 0 if field.endswith("tokens") else 0.0 for field in COST_FIELDS}


def _environment_rates() -> dict[str, float] | None:
    """Per-run rate override, or None when it is unset or unusable."""
    prompt = os.getenv("LLM_PRICE_PROMPT")
    completion = os.getenv("LLM_PRICE_COMPLETION")
    if not prompt and not completion:
        return None
    try:
        # A missing half means "this side is free", which is a real pricing
        # shape (cached input, some free tiers) and not worth rejecting.
        return {"prompt": float(prompt or 0.0), "completion": float(completion or 0.0)}
    except ValueError:
        # A malformed override must not take down a repair attempt; fall
        # through to the table and report tokens either way.
        return None


def rates_for(model_name: str | None, prompt_tokens: int = 0) -> dict[str, float] | None:
    """Rate card for a model, or None when nobody has priced it.

    The environment override wins. Otherwise the longest matching prefix in
    `RATES` wins, so `gpt-4o-mini-2024-07-18` resolves to the `gpt-4o-mini`
    entry rather than the shorter `gpt-4o` one.
    """
    override = _environment_rates()
    if override is not None:
        return override
    if not model_name:
        return None
    matches = [key for key in RATES if model_name.startswith(key)]
    if not matches:
        return None
    entry = RATES[max(matches, key=len)]
    if prompt_tokens > LONG_CONTEXT_THRESHOLD and "over_128k" in entry:
        return entry["over_128k"]
    return {"prompt": entry["prompt"], "completion": entry["completion"]}


def usage_for(model_name: str | None, prompt_tokens: int,
              completion_tokens: int) -> dict[str, Any]:
    """Build one cost record from a call's token counts."""
    usage = empty_usage()
    usage["prompt_tokens"] = int(prompt_tokens or 0)
    usage["completion_tokens"] = int(completion_tokens or 0)
    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]

    rates = rates_for(model_name, usage["prompt_tokens"])
    if rates is not None:
        usage["prompt_cost"] = rates["prompt"] * usage["prompt_tokens"] / 1_000_000
        usage["completion_cost"] = rates["completion"] * usage["completion_tokens"] / 1_000_000
        usage["total_cost"] = usage["prompt_cost"] + usage["completion_cost"]
    return usage
