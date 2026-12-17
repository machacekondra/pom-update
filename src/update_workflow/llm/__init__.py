"""LiteLLM-backed model client."""

#: Marks the model's reply on the client subprocess's stdout, JSON-encoded
#: onto a single line.
#:
#: The reply used to be the subprocess's *entire* stdout, so one line from
#: any library that prints -- a provider warning, a deprecation notice --
#: became part of the model's answer. That is not cosmetic here: the test
#: repair reads `TEST_LOCALE=` off the **first** line of a reply and
#: `REPAIR_NOTE=` off the **last**, so a single stray line silently
#: disables either. `spoon.py` already frames its result this way.
RESULT_PREFIX = "UPDATE_WORKFLOW_LLM_RESULT="
