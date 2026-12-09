import os
from ...config import load_config

import openai

from ..pricing import usage_for


class OpenAiModel:
    def __init__(self, model_name, prompt):

        self.model_name = model_name
        self.prompt = prompt
        #: Token usage for the last call, or None if the API did not report
        #: any. Read by the client to write the cost file.
        self.usage = None

        load_config()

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

        request = {
            "model": self.model_name,
            "messages": [{"role": "user", "content": self.prompt}],
            # Newer OpenAI models reject `max_tokens`; the API directs callers
            # to use `max_completion_tokens` instead.
            "max_completion_tokens": self.max_tokens,
            "timeout": self.timeout,
        }

        if self.model_name.startswith("o"):
            request["reasoning_effort"] = self.reasoning_effort
            completion = self.client.chat.completions.create(**request)
            response_text = completion.choices[0].message.content or ""
            self._record_usage(completion)
            return response_text

        # GPT-5/GPT-6 chat models do not accept temperature. Older chat models
        # still use the configured value.
        if not self.model_name.startswith(("gpt-5", "gpt-6")):
            request["temperature"] = self.temperature
        request["stream"] = True
        # A streamed completion carries no usage unless it is asked for, which
        # is why this provider reported no cost at all. The usage arrives in a
        # final chunk that has no choices.
        request["stream_options"] = {"include_usage": True}
        try:
            stream = self.client.chat.completions.create(**request)
        except openai.BadRequestError:
            # OpenAI-compatible endpoints do not all implement stream_options.
            # Losing the usage record is acceptable; losing the repair is not.
            request.pop("stream_options")
            stream = self.client.chat.completions.create(**request)

        for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                response_text += chunk.choices[0].delta.content
            if getattr(chunk, "usage", None):
                self._record_usage(chunk)

        return response_text

    def _record_usage(self, completion):
        usage = getattr(completion, "usage", None)
        if usage is None:
            return
        self.usage = usage_for(
            self.model_name,
            getattr(usage, "prompt_tokens", 0),
            getattr(usage, "completion_tokens", 0),
        )
