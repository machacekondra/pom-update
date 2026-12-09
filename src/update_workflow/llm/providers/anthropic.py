from ...config import load_config
from typing import Any

import os
import anthropic

from ..pricing import usage_for


class AnthropicModel:
    def __init__(self, model_name: str, prompt) -> None:
        self.model_name = model_name
        self.prompt = prompt
        #: Token usage for the last call, or None if the API did not report
        #: any. Read by the client to write the cost file.
        self.usage = None

        load_config()
        # `or` rather than a getenv default: an unset *or empty* value both
        # used to reach int() and raise a bare TypeError/ValueError.
        self.max_tokens = min(int(os.getenv("MAX_TOKEN") or 4096), 8192)
        self.temperature = float(os.getenv("LLM_TEMP") or 0.0)

        self.client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

    def _generate_response(self) -> Any:
        result = ""

        completion = self.client.messages.create(
            model=self.model_name,
            max_tokens=self.max_tokens,
            messages=[{"role": "user", "content": self.prompt}],
            temperature=self.temperature,
        )
        if not completion:
            return result

        usage = getattr(completion, "usage", None)
        if usage is not None:
            self.usage = usage_for(
                self.model_name,
                getattr(usage, "input_tokens", 0),
                getattr(usage, "output_tokens", 0),
            )

        # Join the text blocks rather than assuming content[0] is one. With
        # extended thinking the first block is a thinking block, and indexing
        # it blindly raises AttributeError.
        return "".join(
            block.text for block in completion.content
            if getattr(block, "type", None) == "text"
        )
