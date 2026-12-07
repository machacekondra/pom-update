"""One module per model provider.

These shadow the SDK names they wrap (anthropic.py imports anthropic), which
is safe only because they are imported as update_workflow.llm.providers.*
and this directory is never placed on sys.path directly.
"""
