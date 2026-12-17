# Evaluation harness

How the repair is measured. This directory is **not part of the installed
package**: it is not in the wheel, nothing under `src/update_workflow/` imports
it, and CI enforces that by installing the wheel somewhere this directory does
not exist. The dependency runs one way — the harness drives the package.

`batch.py` reads BUMP benchmark records, prepares a local project snapshot from
each case's Docker image, runs the case graphs in parallel, scores the results,
and removes the images afterwards.

```bash
pip install -e ".[evaluation]"   # the package, plus the SQLite checkpointer
python -m evaluation.batch
```

Run it from the repository root; it is reached by path, not by installation.
`[evaluation]` adds `langgraph-checkpoint-sqlite`, which only the harness needs
— the product never checkpoints.

| File | What it is |
| --- | --- |
| `batch.py` | The runner: case selection, Docker snapshots, the worker pool, scoring |
| `case_runner.py` | One case in one process: builds the graph, checkpoints it, prints the result line |
| `report.py` | Reads the result files and summarises them |
| `benchmark/` | Drop BUMP case records here |
| `data/` | API-diff and Java-version case lists |
| `run-bump-case.sh` | A single case, for manual verification |
| `tests/` | The harness's own pytest suite |

## Input records

`BENCHMARK_PATH` (default `evaluation/benchmark/`) is scanned for `*.json` files, one
record per case. The directory in this repository is intentionally empty — the
BUMP dataset is not vendored here. Invalid JSON is logged and skipped, not
fatal.

Fields the runner uses:

| Field | Use |
| --- | --- |
| `breakingCommit` | Case identity: folder names, checkpoint thread id, results key |
| `failureCategory` | Initial category, currently `COMPILATION_FAILURE` or `TEST_FAILURE` |
| `project` | Path of the project *inside* the Docker image |
| `breakingUpdateReproductionCommand` | `docker run <image>` for the broken build |
| `preCommitReproductionCommand` | `docker run <image>` for the pre-bump build (API-diff only) |
| `updatedDependency.{dependencyGroupID,dependencyArtifactID,previousVersion,newVersion}` | Jar names and prompt text |

A rebuild can change the failure category, and the graph can follow the new
category within the attempt budget.

## Case selection

`select_cases` decides. A record is run only if **all** of these hold:

1. It has a non-empty `breakingCommit` not already seen in this pass.
2. The commit is not listed in `JAVA_VERSION_INCOMPATIBILITY_FILE`
   (default `data/java_version_incompatibility.txt`) — a manual exclusion list.
3. The commit is not already a key in the **results** file (completed cases
   are never re-run; use `RESTART` to clear them). Cases parked in the
   incomplete file are deliberately *not* excluded — see
   [inconclusive cases](#inconclusive-cases).
4. If `SPECIFIC_FILE` is set, the commit is in that comma-separated list.
5. If `SPECIFIC_FILE` is **not** set, the commit is listed in `APIDIFF_FILE`
   (default `data/api_diff.txt`).

Rule 5 is the one that surprises people: with both `SPECIFIC_FILE` and
`APIDIFF_FILE` empty, **nothing is selected**.

`PIPELINE` is parsed before any Docker work so a typo fails immediately rather
than after the first image pull.

## Preparing a case

`_prepare_case_files` runs only when `projects/<commit>/` is empty:

1. **API-diff pipelines only:** create a container from the *pre-commit* image
   and `docker cp` the old jar (`<artifact>-<previousVersion>.jar`) out of
   `/root/.m2`, found with `find`.
2. Create a container from the *breaking-update* image; copy the project
   directory out of it, and the new jar
   (`<artifact>-<newVersion>.jar`) out of `/root/.m2`.
3. Remove both containers (always, via `finally`).

Images are pulled on demand if `docker image inspect` fails. Multiple copies of
a jar in the image are logged and the first is used.

The resulting layout is what both [`spoon.py`](java-helper.md#protocol) and the
repair code expect — jars **beside** the project directory:

```
projects/<commit>/
  <project>/               the checkout, with <commit>.log inside it
  <artifact>-<previousVersion>.jar
  <artifact>-<newVersion>.jar
  m2/                      m2FolderPath, used by the Java-version repair
```

## Running cases

Cases run on a `ThreadPoolExecutor` of `BATCH_WORKERS` threads. Each thread
shells out to a fresh process:

```
python -m $CASE_RUNNER_MODULE <temp request file>
```

with `config.subprocess_env()`, plus the repository root on `PYTHONPATH` so the
child can import `evaluation.case_runner`. The request is
`{pipeline, breakingUpdate, maxAttempts}`; the temp file is
deleted in a `finally`. Every child is bounded by `COMMAND_TIMEOUT`, so a
wedged case cannot block its worker forever.

Case logs appear live on stderr with the first 12 characters of the breaking
commit. At the default `LOG_LEVEL=INFO`, the harness shows case selection,
Docker preparation, repair attempts, model requests, Maven rebuilds, and
batch progress. Set `LOG_LEVEL=DEBUG` for artifact paths and repair tracebacks.

On a compilation failure, the harness shows up to 10 distinct Maven errors
with source locations and compiler details when available. It prints the
full Maven log path for the initial failure and for each rebuild that still
fails to compile.

Spoon and japicmp report the API changes they matched to compiler errors and
the files that refer to the failing code. At INFO, the harness shows the
counts and up to 10 findings of each kind. DEBUG also prints the helper's
full JSON response and Java diagnostics.

The runner captures stdout and parses the last
`UPDATE_WORKFLOW_GRAPH_RESULT=` line. A missing result line or a nonzero
exit is reported as a case failure.

A failing case is logged with its traceback and counted as incomplete; the rest
of the batch continues. The process exits `0` only when every selected case
completed.

After a case finishes, the images it committed go first, then both of its
reproduction images. Absent images are noted and skipped; a failed removal is
a warning, not an error, and the whole step is best effort — housekeeping
runs after the verdict is written and must not turn a finished case into a
failed one.

Order matters here. Every rebuild in Docker mode commits a new image on top
of the last, and `create_java_version_image` adds a tagged one. Each is a
child layer of the image it was built from, so Docker refuses to remove a
parent while a child exists: deleting only the reproduction images left the
whole chain behind *and* failed on the reproduction images themselves, with
nothing but a warning to show for it. The committed images carry an
`io.github.update-workflow.case` label naming the directory that holds the
checkout, which is what scopes the cleanup to one case and keeps parallel
workers out of each other's images.

## Results

`output/<model>/result_repair_<model>.json`, where `<model>` is `LLM` with `/`
replaced by `-`. The file is a JSON object keyed by breaking commit.

Writes are serialised on a module-level lock and go through a temp file in the
same directory plus `os.fsync` and `os.replace`, so a crash mid-write cannot
leave a truncated results file.

The model name picks the output tree and nothing validates it, so a typo in
`LLM` quietly starts a second, empty results file instead of adding to the one
you meant. The resolved path is logged at startup for exactly that reason.

### Inconclusive cases

A case whose attempts include `REPAIR_ERROR` never got a verdict out of the
model: it died on infrastructure — a rate limit, a timeout, a Docker hiccup —
rather than on the repair being beyond it. Those are written to
`output/<model>/incomplete_<model>.json` instead of the results file.

This matters because selection rule 3 means a recorded case is never re-run.
Writing a rate-limited case into the results file would freeze a transient
failure into the record as "the model could not fix this", and no later run
would revisit it. Keeping it out means:

- the operator can see it (it is logged at startup and at the end of the run,
  and the file lists the error on each attempt);
- the next run picks the case up again;
- when it finally produces a real verdict, the incomplete entry is dropped.

One `REPAIR_ERROR` discards the whole case, even if earlier attempts completed
honestly: the attempt budget was never fully spent, so the case has not been
answered. Docker images are **not** deleted for an inconclusive case, since
the retry still needs them to rebuild in.

An honest `NOT_REPAIRED`, `ERROR_MODEL_RESPONSE` or exhausted attempt budget
is a verdict and is recorded normally.

## Reading the results

```bash
python -m evaluation.report                  # every model under output/
python -m evaluation.report --json           # machine-readable
python -m evaluation.report -o path/to/out   # a different output tree
```

`report.py` discovers every `<model>/result_repair_<model>.json`
under the output tree and prints, per model: case count, repaired and
unrepaired with percentages, inconclusive count, the distribution of original
and final failure categories, how many attempts each repair took, summed error
deltas, and tokens and cost from the matching `costs_<model>_*.json` files.
With more than one model it adds a side-by-side comparison, which is the point
— the nine `PIPELINE` variants exist to be compared.

If LiteLLM cannot report a model's cost, the report prints `unpriced` rather
than `$0.0000`. Token counts are still included for those calls.

### Result metrics

`_enrich_result_metrics` adds the following to each attempt, by comparing the
prefix and postfix snapshots [the repair wrote](repairs.md#patch-folder-layout)
into the attempt's `outputFolder`:

| Field | Meaning |
| --- | --- |
| `prefixFiles` / `postfixFiles` | Files with errors before / after the attempt |
| `fixedFiles` | Had errors before, none after |
| `unfixedFiles` | Had errors both before and after |
| `newFiles` | Had no errors before, has them after |
| `prefixErrors` / `postfixErrors` | Total error counts |
| `fixedErrors` | Pre-existing errors with no match afterwards |
| `unfixedErrors` | Pre-existing errors still present |
| `newErrors` | Errors with no pre-existing match |

Two errors match when they are in the same file, carry the **identical
message**, and their line numbers are within **3** of each other — a patch
shifts line numbers, so exact matching would report every surviving error as
both fixed and new. Matching consumes the counterpart, so duplicates are
counted rather than collapsed.

Stored error entries are `"<line>:<message>"`; a missing separator raises
rather than being silently miscounted.

## Reset behaviour

`RESTART=true` (default off) clears state before the run:

- With `SPECIFIC_FILE` set: removes just those commits from the results and
  incomplete files, plus `projects/<commit>/` and `output/<commit>/`.
- Without it: removes `projects/` and `output/` **entirely**, including
  accumulated results and every case checkpoint.

It defaults off deliberately — losing a batch run by omission is worse than
having to opt in.

## Single-case helper

`evaluation/run-bump-case.sh <40-char-commit>.json` runs one upstream BUMP case
end to end:

```bash
./evaluation/run-bump-case.sh 0305beafdecb0b28f7c94264ed20cdc4e41ff067.json
```

It validates the filename shape, downloads the record from
`chains-project/bump`, checks that `breakingCommit` matches the filename and
that the category is `COMPILATION_FAILURE` or `TEST_FAILURE`, then runs the batch runner with
`BENCHMARK_PATH`, `SPECIFIC_FILE`, `PROJECTS_PATH` and `OUTPUT_PATH` pointed at
a run-scoped directory (`single-case-<commit>-<timestamp>-<pid>`), an empty
exclusion list, and `BATCH_WORKERS=1`.

It requires `.venv` to exist with the project installed. If `docker` is not on
`PATH` but `podman` is, it generates a temporary `docker` shim that execs
podman.
