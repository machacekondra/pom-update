"""Token accounting and pricing, in one place.

Every provider used to carry its own copy of the usage dict, its own price
table and its own rate lookup. Three consequences: the tables drifted apart,
two of the four providers never recorded anything at all, and the configured
default (`gpt-6-luna`) was absent from the old table, so tracked runs reported
a cost of zero.

Rates are standard **list prices in USD per million tokens**, refreshed on
2026-12-09 from OpenAI's public API price list. They can still go stale,
and do not include cache discounts, free-tier allowances, or special
processing modes. OpenRouter reports the actual per-request charge, so its
cost is read from the response instead of being estimated from this table.
Two escape hatches:

* `LLM_PRICE_PROMPT` / `LLM_PRICE_COMPLETION` override the rate for whatever
  model the run is using. Set them when the built-in number is wrong, or when
  you are on a model nobody has added here.
* Models without a built-in price still report their **token counts** with
  cost left at 0.0. The built-in table intentionally contains GPT-6 and newer
  OpenAI models only. Guessing a rate would be worse than reporting none.
"""

from __future__ import annotations

import os
from typing import Any

#: The six numbers every cost record carries.
COST_FIELDS = (
    "prompt_tokens", "completion_tokens", "total_tokens",
    "prompt_cost", "completion_cost", "total_cost",
)

#: model prefix -> {prompt, completion, [over_context: threshold + rates]}
#:
#: Keys are matched as **prefixes**, longest first, so a dated or versioned
#: release (`gpt-6-luna-2026-12-01`) picks up its family's rate without needing
#: its own entry.
RATES: dict[str, dict[str, Any]] = {
    # OpenAI
    "gpt-6.2-astra": {"prompt": 8.00, "completion": 40.00},
    "gpt-6.2-sol": {"prompt": 2.00, "completion": 10.00},
    "gpt-6.1-terra": {"prompt": 1.00, "completion": 5.00},
    "gpt-6.1-sol": {"prompt": 2.00, "completion": 10.00},
    "gpt-6-astra": {"prompt": 10.00, "completion": 50.00},
    "gpt-6-sol": {"prompt": 2.00, "completion": 10.00},
    "gpt-6-luna": {
        "prompt": 0.10, "completion": 0.50,
        "over_context": {
            "threshold": 272_000, "prompt": 0.20, "completion": 0.75,
        },
    },
}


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
    `RATES` wins, so a dated model ID resolves to its family entry. Entries
    Entries with `over_context` rates switch above that model's threshold.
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
    long_context = entry.get("over_context")
    if long_context and prompt_tokens > long_context["threshold"]:
        return {
            "prompt": long_context["prompt"],
            "completion": long_context["completion"],
        }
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
