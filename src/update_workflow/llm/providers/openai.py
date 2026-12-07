import os
from dotenv import load_dotenv

import openai


class OpenAiModel:
    def __init__(self, model_name, prompt):

        self.model_name = model_name
        self.prompt = prompt

        load_dotenv()

        self.temperature = float(os.getenv("LLM_TEMP") or 0.0)
        # `or None` so an unset/empty value falls back to the SDK default
        # instead of reaching int() and raising a bare TypeError.
        self.max_tokens = int(os.getenv("MAX_TOKEN") or 4096)
        self.timeout = float(os.getenv("TIMEOUT") or 600)
        self.reasoning_effort = "high"
        # Pass the organization to the client; setting it on the module only
        # affects the legacy global API, which this class does not use.
        self.client = openai.OpenAI(
            api_key=os.getenv("API_KEY"),
            organization=os.getenv("API_KEY_ORGANIZATION") or None,
        )

    def _generate_response(self):
        response_text = ""

        if self.model_name.startswith("o"):
            completion = self.client.chat.completions.create(
                model=self.model_name,
                messages=[{"role": "user", "content": self.prompt}],
                reasoning_effort=self.reasoning_effort,
                timeout=self.timeout,
            )
            response_text = completion.choices[0].message.content or ""
        else:
            stream = self.client.chat.completions.create(
                model=self.model_name,
                messages=[{"role": "user", "content": self.prompt}],
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                timeout=self.timeout,
                stream=True,  # Streaming activado
            )

            for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    response_text += chunk.choices[0].delta.content

        return response_text
