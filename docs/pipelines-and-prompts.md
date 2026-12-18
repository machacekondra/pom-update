# The prompt

There is one prompt, built by `prompts.build_prompt(context)`.

There used to be nine, selected by a `PIPELINE` environment variable:
`BASELINE`, plus flags for chain-of-thought, quoting the failing line, and
including an API diff, plus a differently-phrased `FIX_YOU`. They were there
to answer "which prompt works best". That question was never answered — no
comparative data was ever produced — and carrying nine untested variants in
the tool was the cost of not answering it. The three wording experiments were
deleted. The API
diff was never really a prompt variant at all: it is a capability, and it is
now used whenever the analysis can be produced.

The remaining prompt is goal-oriented: it states the repair goal, success
criteria, constraints, and how the workflow verifies the result by rebuilding.

## PromptContext

`build_prompt` takes a single context. Data, not switches:

| Field | |
| --- | --- |
| `files` | every failing file: its `path`, its whole `source`, and the `errors` Maven reported in it (from `parse_maven_errors` or the Java helper) |
| `api_changes` | the API lines when the Spoon/japicmp analysis produced some, else `None` |

Each `SourceFile` also carries `used_by`: the [caller
map](java-helper.md#references--the-caller-map) for that file.

`files` is the **whole failing set**, not one file. A breaking dependency
update does not respect file boundaries — rename the method an interface
declares and every implementor of it has to move too — but the repair used to
make one independent model call per failing file. The call fixing the
interface could not see the call fixing the implementors, and nothing stopped
the two patches from contradicting each other. The single rebuild afterwards
then reported that as a failure of the repair rather than of the way it had
been split up. Now one call sees all of them, and the prompt says so:

> The following client files fail to compile. They are part of one project and
> must end up consistent with each other.

Each file is introduced by `File: <path>` and followed by its own errors, so
the model is not left to work out which error belongs to which file. The
single-file wording is kept for the single-file case.

## Who else uses the file

Showing the model the whole failing set covers the callers that are **also**
broken — Java being statically typed, a renamed method usually breaks its
callers too, so they are already in the error log. It does not cover the
callers that still compile, and those are the ones a repair breaks quietly:
widen a parameter, drop an overload, make a class abstract, and twenty other
call sites fail on the next rebuild, which reports that as the repair failing.

So each file carries `used_by`, a list of signatures from the Java helper:

```text
Elsewhere in the project, these still compile and use
src/main/java/com/example/Client.java. They are not shown and you cannot edit
them, so your repair has to keep working for them:
- src/.../impl/MySqlEngine.java: com….MySqlEngine.MYSQL_QUERY_EXCEPTION_HANDLER
  : QueryExceptionHandler uses it
```

and the Constraints section gains "Stay compatible with the uses listed under
each file." Signatures, not source: enough to keep the repair compatible, and
small enough that it does not crowd out the code being repaired. Capped at
`MAX_USED_BY_LINES` in `repairs/compilation.py`.

They are deliberately **not** offered for editing. Their source is not in the
prompt, so a SEARCH section against one could not match anything anyway, and
a caller that genuinely has to change will fail the rebuild and arrive in the
next attempt's error map — where the multi-file repair above picks it up.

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
Repair these client files so they work with the updated dependency and resolve
the reported build errors. They are compiled together: a change to one must be
matched by its callers in the others.

Success criteria:
- Resolve the reported errors against the updated dependency.
- Use the listed API changes when available; …
- Preserve the code's intended behavior and avoid unrelated changes.

Constraints:
- Change only the client files given above. You may edit any of them.
- When you change a signature, update every caller shown above to match.
- Keep public method signatures unchanged unless the dependency forces a change.
- Remove @Override only when the method no longer overrides …
- Update imports when required.

Verification:
The repair workflow will rebuild the project after applying your edits. …

The following client files fail to compile. They are part of one project and
must end up consistent with each other.

File: src/main/java/com/example/Client.java
```java
<the whole source file>
```
Errors reported in src/main/java/com/example/Client.java:
<errorMessage>
<additionalInfo>

File: src/main/java/com/example/Caller.java
…

[only when api_changes is non-empty:
 The errors are caused by a change in the API of the dependency.
 The new library version includes these changes:
 Method foo(int) has been REMOVED in the new version of the dependency.
 …]

<the edit format below>
````

The Goal and Constraints sentences shown here are the several-files wording;
a single failing file gets the singular form and no "update every caller"
line.

Repeated error messages are collapsed only when API changes are present,
where the same error is reported once per changed element.

## How edits come back

Search/replace blocks, the format [aider](https://github.com/Aider-AI/aider)
uses (Apache-2.0; the mechanism was reimplemented here, not vendored):

```
src/main/java/com/example/Client.java
<<<<<<< SEARCH
lines copied exactly from the file
=======
what they should become
>>>>>>> REPLACE
```

The path line above the block says which of the offered files the edit applies
to. A run of blocks without one continues the file last named, which is how
models tend to write several edits to the same class.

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
- A path naming a file that was **not** offered — one the model invented, or
  one that climbs out of the project — is rejected. A model asked to repair
  three classes must not be able to name a fourth and have us write to it.
  `_resolver` in `repairs/compilation.py` accepts an exact match, an
  unambiguous suffix, or an unambiguous bare file name, and nothing else.

A model that replies with a whole class anyway is still accepted, by
`extract_class` below, **when exactly one file was in play** — with several,
there is no way to tell which one it means, so it is refused rather than
guessed at. It is also discarded if the reply looks elided, whatever the
count: writing it would corrupt the file, and a corrupted file is worse than
no repair.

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

It is a single function. Change it, then show the change helps on real
projects rather than asserting it: `prompts/<File>_prompt.txt` and
`responses/<File>_model_response.txt` in each patch folder are what a
before/after comparison reads.
