import argparse
import fcntl
import json
import os
from enum import Enum
from ..config import load_config
from .pricing import COST_FIELDS, empty_usage


class LLMType(Enum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "google"
    OPENROUTE = "openrouter"

    def __str__(self):
        return self.value

    def get_model(self, prompt, file_path):
        return LLMResolver.get_model(self, prompt, file_path)


def _record(usage, file_path):
    """Persist one call's token usage.

    Every provider exposes the same `.usage` record, so this is the single
    place cost gets written. A provider that could not report usage records
    nothing rather than a zeroed row that would read as a free call.
    """
    if not usage:
        return
    entry = dict(usage)
    entry['file_path'] = file_path
    update_costs(LLMResolver(), os.getenv("LLM"), entry)


def init_gpt4(prompt, file_path):
    from .providers.openai import OpenAiModel

    model_response = OpenAiModel(
        os.getenv("LLM"),
        prompt
    )
    text = model_response._generate_response()
    _record(model_response.usage, file_path)
    return text


def init_anthropic(prompt, file_path):
    from .providers.anthropic import AnthropicModel

    model_response = AnthropicModel(
        os.getenv("LLM"),
        prompt
    )
    text = model_response._generate_response()
    _record(model_response.usage, file_path)
    return text


def init_gemini(prompt, file_path):
    from .providers.gemini import GoogleModels, extract_text

    model_response = GoogleModels(os.getenv("LLM"), prompt)
    _result = model_response._generate_response()
    text = extract_text(_result)
    _record(model_response.usage, file_path)

    return text


def init_openroute(prompt, file_path):
    from .providers.openrouter import OpenRouterModels

    model_response = OpenRouterModels(os.getenv("LLM"), prompt)
    _result = model_response._generate_response()
    text = _result['choices'][0]['message']['content']
    _record(model_response.usage, file_path)
    return text


def get_llm_response(prompt, _llm_type: LLMType):
    file_prompt_path = os.path.relpath(prompt, start=os.getcwd())
    load_config()

    with open(prompt, "r") as f:
        prompt_from_file = f.read()

    return _llm_type.get_model(prompt_from_file, file_prompt_path)


def _cost_file_path():
    """Path of the per-model, per-pipeline cost file.

    Resolved on demand. Computing it in the class body made importing this
    module raise AttributeError whenever LLM happened to be unset.
    """
    model = (os.getenv("LLM") or "unknown-model").replace("/", "_")
    pipeline = os.getenv("PIPELINE") or "unknown-pipeline"
    return f'costs_{model}_{pipeline}.json'


def _empty_costs():
    return empty_usage() | {'results': []}


def update_costs(resolver, model_name, new_cost_data):
    """Merge one call's usage into the shared cost file.

    A batch run starts BATCH_WORKERS copies of this script concurrently, all
    writing the same file, so the whole read-modify-write happens under an
    exclusive lock and re-reads inside it. Previously each process read,
    mutated and rewrote independently, and concurrent updates were lost.
    """
    # 'a+' so the file is created if absent without truncating one that a
    # concurrent worker is already writing.
    with open(resolver.file_path, 'a+', encoding='utf-8') as cost_file:
        fcntl.flock(cost_file.fileno(), fcntl.LOCK_EX)
        try:
            cost_file.seek(0)
            content = cost_file.read().strip()
            cost_data = json.loads(content) if content else {}

            model_costs = cost_data.setdefault(model_name, _empty_costs())
            for field in COST_FIELDS:
                model_costs[field] += new_cost_data.get(field, 0)
            model_costs['results'].append(new_cost_data)

            cost_file.seek(0)
            cost_file.truncate()
            json.dump(cost_data, cost_file, indent=4)
            # Flush *inside* the lock. json.dump only fills Python's buffer,
            # and the buffer would otherwise be written when the `with` block
            # closes the file -- by which point the lock is long gone. The
            # next worker would read the not-yet-written file, rewrite it, and
            # then this process's flush would land on top. Because the file is
            # opened for append, that late write goes to the *end*, leaving two
            # concatenated JSON objects and a "Extra data" decode error for
            # whoever reads next.
            cost_file.flush()
            os.fsync(cost_file.fileno())
        finally:
            fcntl.flock(cost_file.fileno(), fcntl.LOCK_UN)

    resolver.cost_data = cost_data


class LLMResolver:
    def __init__(self, file_path=None):
        self.file_path = file_path or _cost_file_path()
        self.cost_data = {}

    @staticmethod
    def get_model(for_type: LLMType, prompt, file_path):
        definitions = {
            LLMType.OPENAI: init_gpt4,
            LLMType.ANTHROPIC: init_anthropic,
            LLMType.GEMINI: init_gemini,
            LLMType.OPENROUTE: init_openroute
        }

        return definitions[for_type](prompt, file_path)


if __name__ == "__main__":
    load_config()
    llm_type_str = os.getenv("LLM_TYPE")
    try:
        llm_type = LLMType(llm_type_str)
    except ValueError:
        raise SystemExit(
            f"LLM_TYPE must be one of {[str(member) for member in LLMType]}, "
            f"got {llm_type_str!r}"
        )

    parser = argparse.ArgumentParser(description="Get LLM response based on a prompt.")
    parser.add_argument("prompt", type=str, help="The prompt to send to the LLM.")

    args = parser.parse_args()
    response = get_llm_response(args.prompt, llm_type)
    print(response)
