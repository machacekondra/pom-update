import os
import time
from typing import Any

import requests
import json

from ...config import load_config

from ..pricing import usage_for

#: Unlike the OpenAI and Anthropic SDKs, a bare `requests` call retries
#: nothing. A rate limit on one worker would end the whole repair attempt.
MAX_ATTEMPTS = 3
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504}


class OpenRouterModels:
    def __init__(self, model_name, prompt):
        self.model_name = model_name
        self.prompt = prompt
        self.include_reasoning = True
        #: Token usage for the last call, or None if none was reported.
        self.usage = None

        load_config()
        self.provider = os.getenv("OPENROUTER_PROVIDER", None)
        self.provider_args = {
            "allow_fallbacks": False,
        }
        if self.provider:
            self.provider_args["order"] = [self.provider]
        self.temperature = float(os.getenv("LLM_TEMP", 0.0))
        self.openrouter_api_key = os.getenv("OPENROUTER_API_KEY")
        # Same knob the other providers read, rather than a hardcoded 1000s.
        self.timeout = float(os.getenv("TIMEOUT") or 600)

    def _generate_response(self):
        model_client = {
            "model": self.model_name,
            "messages": [{"role": "user", "content": self.prompt}],
            "temperature": self.temperature,
            "include_reasoning": self.include_reasoning,
            "provider": self.provider_args,
            "usage": {"include": True},
        }

        for attempt in range(1, MAX_ATTEMPTS + 1):
            response = requests.post(
                url="https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.openrouter_api_key}",
                    # Shows in rankings on openrouter.ai.
                    "X-Title": "Update Workflow",
                },
                timeout=self.timeout,
                data=json.dumps(model_client),
            )
            if response.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                # Honour Retry-After when the service sends one; otherwise
                # back off exponentially from two seconds.
                delay = response.headers.get("Retry-After")
                try:
                    pause = float(delay) if delay else 2.0 ** attempt
                except ValueError:
                    pause = 2.0 ** attempt
                time.sleep(min(pause, 60.0))
                continue
            break

        payload = response.json()

        if "error" in payload:
            raise Exception(payload["error"])

        # No usage block means the call cannot be costed. Record nothing
        # rather than a zeroed row, which would read as a free call.
        if payload.get("usage"):
            self.usage = self.token_cost(payload, self.model_name)
        return payload

    @staticmethod
    def token_cost(response: Any, model_name: str):
        """Use OpenRouter's reported charge; fall back to token rates if absent."""
        usage = response.get("usage") or {}
        record = usage_for(
            model_name,
            usage.get("prompt_tokens", 0),
            usage.get("completion_tokens", 0),
        )
        reported_cost = usage.get("cost")
        if reported_cost is not None:
            # OpenRouter reports an exact total but not the split by token type.
            record["prompt_cost"] = 0.0
            record["completion_cost"] = 0.0
            record["total_cost"] = float(reported_cost)
        return record
