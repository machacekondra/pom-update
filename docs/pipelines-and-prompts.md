# The prompt

There is one prompt, built by `prompts.build_prompt(context)`.

There used to be nine, selected by a `PIPELINE` environment variable:
`BASELINE`, plus flags for chain-of-thought, quoting the failing line, and
including an API diff, plus a differently-phrased `FIX_YOU`. They were there
to answer "which prompt works best". That question was never answered — no
benchmark data was ever produced — and it belongs to the evaluation harness
rather than to the tool. The three wording experiments were deleted. The API
diff was never really a prompt variant at all: it is a capability, and it is
now used whenever the analysis can be produced.

The remaining prompt is goal-oriented: it states the repair goal, success
criteria, constraints, and how the workflow verifies the result by rebuilding.

## PromptContext

`build_prompt` takes a single context. Data, not switches:

| Field | |
| --- | --- |
| `source` | the whole failing class |
| `errors` | what Maven said about it, from `parse_maven_errors` or the Java helper |
| `api_changes` | the API lines when the Spoon/japicmp analysis produced some, else `None` |

`api_changes` is the whole of what used to be the `api_diff` flag. The flag
and the `api_result` passed beside it could disagree, and when they did the
prompt emitted "The new library version includes these changes:" followed by
nothing — the header was guarded on the flag and the list on the data.
Carrying only the data makes that unrepresentable.

Add a field here rather than a parameter if the prompt ever needs something
new. That is the point of the context: a switch cannot get out of step with
the data it needs.

## Where the API changes come from

`repairs/compilation.py` calls `_api_analysis(state)`, which runs the
Spoon/japicmp helper and returns `None` on any failure — no helper jar, no
staged jars, a crash in the analysis. The repair then runs on the Maven
errors alone.

This is best effort by design. It used to be opt-in through an `*_API_DIFF`
pipeline name, and a file japicmp had nothing to say about returned the
terminal category `NOT_APIDIFF`, which killed the case. That is reasonable
when the goal is to score only the cases an API diff explains; it is wrong
for a tool whose job is to repair the build. `NOT_APIDIFF` no longer exists.

`prompts.api_change_lines(errors)` turns the helper's `apiChanges` entries
into the prompt's sentences, de-duplicated, mapping japicmp's category names
(`METHOD_REMOVED`, `FIELD_NOW_FINAL`, …) onto the words Method / Field /
Class / Interface / Constructor via `_api_change_type`.

## Structure

````text
Act as an Automatic Program Repair (APR) tool, reply only with code, …
You are specialized in breaking dependency updates, …
To solve the failure you can only work on the client code.

Goal:
Repair this client class so it works with the updated dependency and resolves
the reported build errors.

Success criteria:
- Complete, compilable class that addresses the errors
- Uses listed API changes when available
- Preserves intended behavior, without unrelated changes

Constraints:
- Change only the provided client class
- Keep method signatures unchanged
- Do not omit code or use placeholders

Verification:
The workflow rebuilds the project after applying the class.

the following client code fails:
```java
<the whole source file>
```

with the following error information:
<errorMessage>
<additionalInfo>
…
[only when api_changes is non-empty:
 The error is caused by a change in the API of the dependency.
 The new library version includes these changes:
 Method foo(int) has been REMOVED in the new version of the dependency.
 …]

Output only the complete fixed class in a fenced java code block.
````

Repeated error messages are collapsed only when API changes are present,
where the same error is reported once per changed element.

## How edits come back

Search/replace blocks, the format [aider](https://github.com/Aider-AI/aider)
uses (Apache-2.0; the mechanism was reimplemented here, not vendored):

```
<<<<<<< SEARCH
lines copied exactly from the file
=======
what they should become
>>>>>>> REPLACE
```

The repair used to ask for the whole class and write whatever came back over
the source. That is the most expensive thing a model can return, and it fails
in a specific way: asked to reproduce a 2,000-line class, a model elides the
middle as `// ... rest of the class unchanged`, the file is truncated, the
build fails, and the case is recorded as a model that could not repair it.
The prompt's "do not omit unchanged code" was the only thing in the way.

`edits.py` parses and applies the blocks:

- A SEARCH section matching exactly one place is replaced.
- Matching several places is **rejected**, not guessed at.
- Matching none is retried once, with the reason quoted back to the model
  (`prompts.retry_prompt`). `MAX_EDIT_RETRIES` in `repairs/compilation.py`
  bounds this -- each retry is another paid call.
- Indentation differences are tolerated: models reproduce content far more
  reliably than leading whitespace.
- Blocks are applied in order against the file as it stands, so two edits may
  touch the same region in sequence.

A model that replies with a whole class anyway is still accepted, by
`extract_class` below -- **unless** the reply looks elided, in which case it
is discarded. Writing it would corrupt the file, and a corrupted file is
worse than no repair.

## Extracting the patch

`prompts.extract_class(response)` is the fallback for a reply that contains no
search/replace blocks. It pulls fenced ```` ```java ```` blocks out and picks
by **what a block contains**, not where it sits:

- No block at all → `None`, which the repair turns into `ERROR_MODEL_RESPONSE`.
- Otherwise, the **last** block that declares a type (`class`, `interface`,
  `enum`, `record`, `@interface`). A reply that shows "before" and then
  "after" means the after.
- If no block declares one, the **last** block, rather than `None` — a false
  negative in that check must not turn a repair that would have worked into
  a terminal failure.

It used to take the pipeline flags: the first block, except under
`buggy_line and api_diff`, which took the last. Neither condition has any
bearing on where the class landed, and the chain-of-thought prompt asked for
a plan *before* the patch — so a plan that quoted a line put that snippet
first, and three of the four CoT pipelines wrote the snippet over the source
file. The compile error that followed was scored against the prompting
strategy under test.

The raw reply is kept at `responses/<File>_model_response.txt` and the
extracted class at `responses/<File>_response.txt`, so a bad extraction can
be diagnosed after the fact.

## Changing the prompt

It is a single function. Change it, then measure the change with
[the evaluation harness](../evaluation/README.md) — that is what it is for.
Note that any numbers produced before the `extract_class` fix above are not
evidence of anything.
