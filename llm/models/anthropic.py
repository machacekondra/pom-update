from dotenv import load_dotenv
from typing import Any, List

import os
import anthropic


class AnthropicModel:
    def __init__(self, model_name: str, prompt) -> None:
        self.model_name = model_name
        self.prompt = prompt

        load_dotenv()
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

        # Join the text blocks rather than assuming content[0] is one. With
        # extended thinking the first block is a thinking block, and indexing
        # it blindly raises AttributeError.
        return "".join(
            block.text for block in completion.content
            if getattr(block, "type", None) == "text"
        )
