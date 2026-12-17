# Repair strategies

`src/update_workflow/repairs/` — one module per repairable category. Each
exposes a single function that takes the graph state and returns a state delta.
The graph wires exactly one node per function, so the compiled graph shows
precisely these paths.

Every repair starts with `_common.prepare(state)`, which loads configuration
and runs `git.ensure_repository` on the checkout: `git init` if needed, an
initial commit if there is no HEAD, then checkout (or create)
`original_status` for the first attempt. Later attempts keep the active
repair branch as their starting point. Each attempt has its own patch folder
for artifacts. The compilation and test repair nodes store their prompts and
build logs there.

Returning a *delta* matters: omitting `dockerImage` or `logFilePath` leaves them
unchanged, which is what the early "nothing to do" exits want.

---

## Compilation failure

`repairs/compilation.py` handles compiler errors.

For a missing class file in a CLI build, the workflow first checks whether
Maven selected a conflicting version of a direct dependency of the upgraded
library. When it can align those versions in the root POM, it rebuilds before
asking the model to edit source code.

### Steps

1. **Branch.** If the category changed since the last attempt, create
   `repair_direct_compilation_failure_<attemptNumber-1>`. Staying on the same
   branch across consecutive compilation attempts keeps one branch per repair
   *episode* rather than per attempt.
2. **Collect errors.** `_api_analysis` runs the
   [Java helper](java-helper.md) as a best effort. When it works, its error
   map carries `constructType` and `apiChanges` per error; when it does not,
   `maven.parse_maven_errors(log)` walks the log for `[ERROR] <path>:[line,col]`
   lines plus their indented continuation lines, grouped by file.
   No errors → `NOT_REPAIRED`.
   A path with no source file behind it — a generated source, a container
   layout `maven.source_file` does not recognise — is logged and skipped.
   Only an empty result stops the attempt; one unplaceable entry used to
   raise, which `_guarded` turned into the terminal `REPAIR_ERROR` and threw
   away the rest of the failing set with it.
3. **Snapshot.** `patches.store_errors(patch_folder, "prefix", errors)` writes
   `files/prefix_Files.txt` and `errors/prefix/<file>.txt`. The batch runner
   diffs these against the postfix snapshot to score the attempt.
4. **Offer the whole failing set to the model, in one call.**
   - `_failing_files` resolves each source via `maven.source_file`, which
     strips a container path prefix and falls back to matching the last three
     path segments — Maven logs from a container do not always use the local
     checkout's name. The Maven path stays the key throughout, since the patch
     artifacts and the harness's error metrics are already keyed on it.
   - `_within_budget` caps what one call may carry at `MAX_PROMPT_FILES`
     files and `MAX_PROMPT_SOURCE_CHARS` characters of source, keeping at
     least one file whatever its size. The names it leaves out go into the
     prompt, so the model knows its repair still has to compile against
     them; the snapshots in step 3 still cover the whole failing set.
   - One `prompts.build_prompt(PromptContext(files=[...]))` over all of them,
     with the API changes attached when the analysis produced any, and each
     file's [caller map](java-helper.md#references--the-caller-map) when it
     produced one.
   - One call to the model through `llm/invoke.request_model` — a subprocess.
   - `_edited_sources` parses the search/replace blocks and routes each to the
     file its path names, retrying once for blocks that would not apply. See
     [the prompt](pipelines-and-prompts.md#how-edits-come-back).
     Edits that landed in an earlier round are carried into the next one —
     the retry only asks again about the blocks that failed, so applying
     each round to the pristine sources silently dropped the rest.
   - Nothing usable in the reply → `ERROR_MODEL_RESPONSE`, which the graph
     [retries](workflow-graph.md#retried--error_model_response) while the
     attempt budget lasts.
   - Write every changed file to the patch folder, `diff -w -t` original
     against updated, and copy over the source only if the diff is non-empty.
5. **Nothing changed** across all files → `NOT_REPAIRED`.
6. **Commit** `Direct compilation failure repair attempt N`.
7. **Rebuild** via `builders.builder_for(state)` into `<patch folder>/output.log`.
8. **Snapshot again** as `postfix`, using the same source (helper or log parse)
   as the prefix snapshot, so the two are comparable.
9. **Revert if it got worse.** Still a compilation failure, with more errors
   than the prefix snapshot held → `git reset --hard HEAD~1`, with both counts
   in `lastError`. The reset drops the commit, so the tree the next step sees
   is the one that was merely broken rather than the one the repair broke
   further; the patch itself survives in the patch folder. The attempt keeps
   its *original* category, so the loop asks again from that tree — a bad
   sample is not a verdict on the case, and `NOT_REPAIRED` here would be
   terminal. The two snapshots were collected and never read before this.
10. **Return** the new category from `classify_log(new_log)`, the new log path,
    and the new image if Docker produced one.

An attempt resolved by the dependency alignment above returns early, and
writes both snapshots from `parse_maven_errors` on the way out — it used to
return before either, so the harness scored it off an empty folder.

### Patch folder layout

```
output/<model>/<commit>/patches/patch1/
  prompts/repair_prompt.txt                the one prompt for the whole set
  responses/repair_model_response.txt      the raw model reply
  prompts/repair_retry1_prompt.txt         only if edits had to be re-asked
  responses/repair_retry1_model_response.txt
  responses/<stem>_response.txt            the patched source, per file
  original/<stem>                          source before
  updated/<stem>                           source after
  diffs/<stem>_diff.txt
  files/prefix_Files.txt   files/postfix_Files.txt
  errors/prefix/<stem>.txt    errors/postfix/<stem>.txt
  output.log                               the rebuild log
```

The prompt and the raw reply are per *call*, not per file — there is one of
each. Everything else stays per file, because that is what the harness's
error metrics are keyed on.

`<stem>` is `patches.artifact_stem(error_path)`: the file's whole path with
separators flattened to underscores, so
`/project/src/main/java/demo/Client.java` becomes
`project_src_main_java_demo_Client.java`.

Artifacts used to be keyed on the **base name**, which meant two classes
called `Client.java` in different packages overwrote each other's prompt,
diff and stored errors — and the prefix/postfix error counts the benchmark
reports were then computed from whichever one happened to be written last.
Paths longer than 180 characters keep their tail and gain a short digest
prefix, which stays within the filesystem's name limit without
reintroducing the collision.

---

## Java version failure

`repairs/java_version.py` — the dependency now ships class files newer than the
JDK the build uses.

1. Branch `repair_java_version_incompatibility`.
2. Re-read the log for `class file has wrong version X, should be Y` and map
   the class-file version through `maven.JAVA_CLASS_VERSIONS` (45.0 → Java 1.0
   … 67.0 → Java 23). No match → `UNKNOWN_FAILURE`.
3. **Patch CI workflow files first.** `_update_workflow_java_versions` rewrites
   `java:`, `java_version:`, `java-version:` keys in every `*.yml`/`*.yaml`
   under the project: matrix lists drop entries below the required release,
   scalars are raised to at least it. The release is
   `required_feature_release(mapped_java)` — the one the rejected class file
   names, floored at 17 — not a constant: pinning the CI files to 17 while
   the image was built for the mapped version left the graded snapshot
   disagreeing with itself. A full version is replaced whole
   (`11.0.2` → `17`, not `17.0.2`) and quotes have to match on both sides.
   This happens *before* the image is built so the change is part
   of the snapshot that gets rebuilt and graded — applying it afterwards
   measured the unpatched project and then recorded the patch as if it had been
   used.
4. Build a new image with `docker.create_java_version_image`: base is
   `ghcr.io/chains-project/breaking-updates:base-image`, or its `-java-17`
   variant when the mapped version is Java 17. The tag is
   `<case-id>-<project-name>:<suffix>` — scoped to the *case*, not just the
   project, because BUMP carries many breaking commits per upstream project and
   a project-only tag let concurrent workers overwrite each other's images.
5. Rebuild into `<patch folder>/output.log`, commit, return the new category
   plus the new image and log path.

The batch runner handles this repair with a Docker reproduction image. The
CLI records the JDK mismatch in the attempt report. Rerun the CLI on a newer
host JDK or choose a suitable image with
[`--maven-image`](cli.md#build-with-a-maven-container).

---

## Werror failure

`repairs/werror.py` — the build fails only because warnings are promoted to
errors.

1. Branch `repair_werror`, unless the previous category was already
   `WERROR_FAILURE`. A name already taken gains a numeric suffix
   (`repair_werror_2`): `git.new_branch` used to return silently on a
   collision, which left the second werror repair in a
   werror → compilation → werror sequence committing to the compilation
   branch.
2. If the log contains `system modules path not set in conjunction with
   -source 11`, rewrite `pom.xml` in place: set `maven.compiler.source`/`target`
   to `17` and `maven.compiler.failOnWarning`/`failOnWarning` to `false` at
   *every* occurrence, including inside profiles. No backup file is written --
   step 1 has already committed the original, so Git holds it, and a stray
   `pom_backup.xml` would otherwise be picked up by the next commit.
3. Rebuild through `builders.builder_for(state)` into
   `<patch folder>/output.log`, commit, and return the new category. Writing
   it beside the *input* log meant a second consecutive werror attempt
   resolved to the same path and overwrote the first one's evidence, and
   left the folder the attempt report points at empty.

The POM is rewritten with `xml.etree.ElementTree`, parsed with
`insert_comments=True` and with the Maven namespace registered as the default,
so comments survive and `<project>` does not come back as `<ns0:project>`.
Whitespace between elements is still normalised, so expect a slightly noisier
diff than the four values that actually changed.

---

## Test failure

`repairs/test_failure.py` reads Maven's failed test output, including exception
details and stack frames. The prompt includes related application sources,
relevant POMs, and any failing test sources found in the checkout. A follow-up
to a compilation fix also includes the original build errors when available.

The editable set is budgeted: POMs go in first so a dependency fix is always
possible, but on their own `MAX_POM_CHARS` share of `MAX_EDITABLE_CHARS`, and
anything that does not fit is named in the prompt rather than dropped in
silence. A 60k-character root POM used to take the whole budget and leave
nothing for the source the failure is in.

On a CLI run with a class loading or initialization error, the workflow
checks the Maven dependency tree for companion version conflicts. Its POM
repair can align an existing version or pin a transitive dependency from the
same group as the upgrade. It uses the version shown under the upgraded
library in the Maven tree and rebuilds before asking for model edits.

If the workflow asks the model for a repair, the model can edit application
Java files and change existing dependency versions in the supplied POMs.
In CLI builds it can also add a literal version pin under
`dependencyManagement` for an unclassified JAR that Maven resolves as
transitive before applying the edits. The dependency tree lookup uses the
same Maven settings and, in container mode, the same image as the rebuild.
Test sources are read-only. The POM check protects the requested dependency
version and logs a rejected POM diff at DEBUG. The rebuild result feeds back
into the graph within the configured attempt budget.

Edits are applied the way the compilation repair applies them: what matches
is kept, and the blocks that do not are asked about once more, carrying the
earlier round's successes forward. A refusal that is not about a particular
block — a POM change outside the policy, a locale request contradicting
itself — is described in the retry prompt instead. Rejecting the whole reply
over one unmatched SEARCH section threw away a usable repair and ended the
case on it. Each POM is checked against its *original* text rather than the
carried-forward copy, so a change spread over two rounds cannot step outside
the policy one half at a time. The before, after and diff of every edited
file land in the patch folder, as they do for compilation.

For a locale mismatch, the model can reply with `TEST_LOCALE=en-GB` on the
first line. The workflow also translates a Surefire `argLine` edit that only
adds the two literal language and country flags. Both forms set
`JAVA_TOOL_OPTIONS` for Maven and its test JVMs, including later rebuilds of
the same case. The POM retains its existing Surefire configuration. The CLI
prints the locale and the options to reproduce the run.

The benchmark accepts cases that start with a compilation or test failure.
The CLI classifies the initial local build and can start in any supported
category.
