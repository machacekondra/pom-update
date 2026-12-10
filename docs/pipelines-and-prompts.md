# Pipelines and prompts

A *pipeline* is the prompting strategy for a run. It is set once via the
`PIPELINE` environment variable and parsed into a `PipelineFlags` object.

## PipelineFlags

`config.PipelineFlags` is a frozen dataclass with four booleans. The name used
to be decoded by substring checks (`"COT" in name`, `"API_DIFF" in name`)
scattered across prompt building, repair and batch code, with nothing
validating it — so a typo like `BASLINE_API_DIFF` silently ran as plain
baseline and produced quietly wrong results. It is now parsed once, and
anything unrecognised raises.

| `PIPELINE` | `api_diff` | `chain_of_thought` | `buggy_line` | `fix_you` |
| --- | --- | --- | --- | --- |
| `BASELINE` | | | | |
| `BASELINE_BUGGY` | | | ✓ | |
| `BASELINE_COT` | | ✓ | | |
| `BASELINE_COT_BUGGY` | | ✓ | ✓ | |
| `BASELINE_API_DIFF` | ✓ | | | |
| `BASELINE_API_DIFF_BUGGY` | ✓ | | ✓ | |
| `BASELINE_COT_API_DIFF` | ✓ | ✓ | | |
| `BASELINE_COT_API_DIFF_BUGGY` | ✓ | ✓ | ✓ | |
| `FIX_YOU` | | | | ✓ |

```python
from update_workflow.config import PipelineFlags

flags = PipelineFlags.from_env()        # reads PIPELINE, defaults to BASELINE
flags = PipelineFlags.parse("BASELINE_COT")
```

`parse` upper-cases and strips, so `baseline_cot` works.

### Who resolves it, and when

Once, by whoever starts the case, and then it travels in the graph state as
`pipelineName`. Nodes read it with `config.flags_for(state)`, which falls back
to `$PIPELINE` only when the key is absent.

This matters because the strategy can be *downgraded at runtime*:
`flags.without_api_diff()` returns the matching named pipeline with the diff
dropped (`BASELINE_COT_API_DIFF` → `BASELINE_COT`), which the CLI uses when a
parent or BOM bump has no jar to diff, or the jars will not resolve. The flags
used to be re-derived with `from_env()` in three separate places, so that
decision was invisible to the other two: the CLI printed "continuing without
API diff" and the repair then ran the Spoon helper anyway, against jars that
were never staged.

## What each flag changes

### `api_diff`

The heavyweight one. It changes three things:

- **Error source.** `repair_compilation` calls the
  [Java helper](java-helper.md) instead of parsing the Maven log directly. The
  helper returns the same per-file error records, enriched with `constructType`
  (what kind of code element the error site is) and `apiChanges` (what japicmp
  found between the two jar versions).
- **Scope check.** If no error on a file carries an `apiChanges` entry, the
  case returns `NOT_APIDIFF` and stops. These pipelines are only for failures
  an API change explains.
- **Prompt content.** A section listing the API changes is appended, and
  duplicate error messages are collapsed (`seen_errors`).
- **Preparation.** The batch runner additionally pulls the *pre-commit*
  reproduction image to extract the old jar; the CLI resolves both jars from
  the local Maven repository (see [cli.md](cli.md#api-diff-locally)).

### `chain_of_thought`

Appends a request to plan the repair inside `<repair_strategy>` tags before
emitting the patch.

### `buggy_line`

Adds the specific source lines the errors point at, as separate fenced blocks,
after the full source. The line text comes from the error's `lineInCode` field
if the helper supplied one, otherwise from `buggy_line_from_source`.

### `fix_you`

Switches to a different prompt entirely: names the library and the version
range, asks for the updated code *plus* an explanation, and omits the APR
framing. It is mutually exclusive with the others in practice — `FIX_YOU` sets
no other flag.

## Prompt structure

`prompts.build_prompt(flags, context)` is the single entry point; it dispatches
`FIX_YOU` to its own builder and everything else to the APR one.

The context is a `PromptContext` — data, not switches:

| Field | |
| --- | --- |
| `source`, `errors`, `file_name` | the failing class and what Maven said about it |
| `library`, `base_version`, `new_version` | the version move, used by `FIX_YOU` |
| `api_changes` | the API lines when the helper ran *and* returned some, else `None` |

`api_changes` replaces the old `api_diff` flag plus a separately-passed
`api_result`. Those two could disagree, and when they did the prompt emitted
"The new library version includes these changes:" followed by nothing —
the header was guarded on the flag and the list on the data. Having the data
is now the only thing that puts the section in the prompt.

The APR builder assembles:

````text
Act as an Automatic Program Repair (APR) tool, reply only with code, …
You are specialized in breaking dependency updates, …
To solve the failure you can only work on the client code.

the following client code fails:
```java
<the whole source file>
```
[buggy_line: The error is triggered in these specific lines: …]

with the following error information:
<errorMessage>
<additionalInfo>
…
[api_diff: The error is caused by a change in the API of the dependency.
 The new library version includes these changes:
 Method foo(int) has been REMOVE in the new version of the dependency.
 …]

Propose a patch that fixes the issue. Return only a complete and compilable
class in a fenced code block.
Do not omit unchanged code or use placeholders …
Do not change method signatures. You may add variables if useful.
Remove @Override only when the method no longer overrides …
Update imports when required by the newer dependency version …
Return only the fixed class.
[chain_of_thought: Before the patch, briefly plan the repair inside
 <repair_strategy> tags. …]
````

### API-change lines

Each line reads `<Type> <element> has been <action> in the new version of the
dependency.` The `<Type>` comes from the first japicmp category on the change,
mapped through `_api_change_type` (`METHOD_REMOVED` → `Method`,
`FIELD_NOW_FINAL` → `Field`, `CLASS_REMOVED` → `Class`, and so on).

When the change has no categories, the fallback is the error's `constructType`
— what Spoon says the error *site* is — not a per-change value. Reading the
type off the change in that case never matched and always yielded the literal
string `"Construct"`; and since `categoryTypes` is empty for every `ADD`, that
fallback is the common path, not the rare one.

Both error lines and API lines are de-duplicated.

## Extracting the patch

`prompts.extract_class(response)` pulls fenced ```` ```java ```` blocks out of
the reply and picks by **what a block contains**, not where it sits:

- No block at all → `None`, which the repair turns into `ERROR_MODEL_RESPONSE`.
- Otherwise, the **last** block that declares a type (`class`, `interface`,
  `enum`, `record`, `@interface`). A reply that shows "before" and then
  "after" means the after.
- If no block declares one, the **last** block, rather than `None` — a false
  negative in that check must not turn a repair that would have worked into a
  terminal failure.

It does not take the pipeline flags. It used to: the first block, except under
`buggy_line and api_diff`, which took the last. Neither condition has any
bearing on where the class landed, and the chain-of-thought prompts ask for a
plan *before* the patch — so a plan that quoted a line put that snippet first,
and three of the four CoT pipelines wrote the snippet over the source file.
The compile error that followed was then scored against the prompting strategy
under test.

The raw reply is kept at `responses/<File>_model_response.txt` and the
extracted class at `responses/<File>_response.txt`, so a bad extraction can be
diagnosed after the fact.

## Adding a pipeline

1. Add the name and its flag set to `PipelineFlags.KNOWN`.
2. If it needs a new flag, add the field to the dataclass.
3. Branch on it in `prompts._apr_prompt`, or add a builder and dispatch to it
   in `prompts.build_prompt`. If it needs data nobody fetches yet, add a field
   to `PromptContext` rather than a parameter — the point of the context is
   that a flag cannot get out of step with the data it needs.
4. Add it to the parametrised case list in `tests/test_pipeline_flags.py`.

Nothing else reads the pipeline name as a string except `spoon.py`, which
forwards it to the Java helper.
