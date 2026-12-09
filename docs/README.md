# Technical documentation

Reference material for working *on* update-workflow. The top-level
[`README.md`](../README.md) is the quickstart — how to install it and run it.
These pages explain how it is put together and why.

| Page | Covers |
| --- | --- |
| [Architecture](architecture.md) | Components, process boundaries, the path a case takes end to end |
| [Workflow graph](workflow-graph.md) | LangGraph nodes, state schema, routing rules, failure categories, checkpointing |
| [Repair strategies](repairs.md) | What each of the three repair nodes actually does |
| [Pipelines and prompts](pipelines-and-prompts.md) | `PIPELINE` flags, prompt construction, response extraction |
| [LLM layer](llm-layer.md) | Provider dispatch, the subprocess boundary, cost accounting |
| [Java helper](java-helper.md) | The Spoon/japicmp process, its JSON protocol, building it |
| [Local CLI](cli.md) | `update-workflow fix`: detection, sandboxing, applying the patch |
| [Configuration](configuration.md) | Every environment variable, where it is read, what it affects |
| [Development](development.md) | Setup, tests, and how to extend each layer |

The benchmark harness is not part of the product and is documented separately,
in [`evaluation/README.md`](../evaluation/README.md).

## Reading order

If you are new to the codebase, read [Architecture](architecture.md) first,
then [Workflow graph](workflow-graph.md). Those two cover the shape of the
system; everything else is a single layer in detail.

If you are chasing a specific behaviour, [Configuration](configuration.md) maps
every setting to the module that reads it, which is usually the fastest way in.
