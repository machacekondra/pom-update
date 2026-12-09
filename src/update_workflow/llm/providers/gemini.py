from ...config import load_config
from typing import Any

import os
import google.generativeai as genai

from ..pricing import usage_for


def extract_text(response) -> str:
    return response['candidates'][0]['content']['parts'][0]['text']


class GoogleModels:
    def __init__(self, model_name: str, prompt: str) -> None:
        load_config()

        self.model_name = model_name
        self.prompt = prompt
        self.temperature = float(os.getenv("LLM_TEMP") or 0.0)
        self.api_key = os.getenv("GOOGLE_API_KEY")
        #: Token usage for the last call, or None if none was reported.
        self.usage = None

        # configure() has to run before the model is constructed, not after.
        genai.configure(api_key=self.api_key)
        self.model = genai.GenerativeModel(self.model_name)

    def __get_config(self):
        return genai.types.GenerationConfig(
            temperature=self.temperature,
        )

    def _generate_response(self):
        completion = self.model.generate_content(
            self.prompt, generation_config=self.__get_config()
        )
        payload = completion.to_dict()
        # No usage metadata means the call cannot be costed. Record nothing
        # rather than a zeroed row, which would read as a free call.
        if payload.get("usage_metadata"):
            self.usage = self.token_cost(payload, self.model_name)
        return payload

    @staticmethod
    def token_cost(response: dict, model_name: str) -> Any:
        """Cost record for one call, from the shared price table.

        `usage_for` applies the model's configured long-context tier when one
        is listed in the shared pricing table.
        """
        metadata = response.get("usage_metadata") or {}
        return usage_for(
            model_name,
            metadata.get("prompt_token_count", 0),
            metadata.get("candidates_token_count", 0),
        )
