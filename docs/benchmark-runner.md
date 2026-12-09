# Benchmark runner

`src/update_workflow/benchmark/batch.py`, installed as
`update-workflow-benchmark`. Reads BUMP benchmark records, prepares a local
project snapshot from each case's Docker image, runs the case graphs in
parallel, scores the results, and removes the images afterwards.

```bash
update-workflow-benchmark
# equivalently: python -m update_workflow.benchmark.batch
```

## Input records

`BENCHMARK_PATH` (default `benchmark/`) is scanned for `*.json` files, one
record per case. The directory in this repository is intentionally empty — the
BUMP dataset is not vendored here. Invalid JSON is logged and skipped, not
fatal.

Fields the runner uses:

| Field | Use |
| --- | --- |
| `breakingCommit` | Case identity: folder names, checkpoint thread id, results key |
| `failureCategory` | **Filter** — only `COMPILATION_FAILURE` records are loaded at all |
| `project` | Path of the project *inside* the Docker image |
| `breakingUpdateReproductionCommand` | `docker run <image>` for the broken build |
| `preCommitReproductionCommand` | `docker run <image>` for the pre-bump build (API-diff only) |
| `updatedDependency.{dependencyGroupID,dependencyArtifactID,previousVersion,newVersion}` | Jar names and prompt text |

Because of the `failureCategory` filter, the Java-version and Werror repair
branches are unreachable from a batch run even though the graph implements
them.

## Case selection

A record is run only if **all** of these hold:

1. It has a non-empty `breakingCommit` not already seen in this pass.
2. The commit is not listed in `JAVA_VERSION_INCOMPATIBILITY_FILE`
   (default `data/java_version_incompatibility.txt`) — a manual exclusion list.
3. The commit is not already a key in the results file (completed cases are
   never re-run; use `RESTART` to clear them).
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
python -m $LANGGRAPH_MODULE <temp request file>
```

with `config.subprocess_env()`. The request is
`{pipeline, breakingUpdate, isBump: true, maxAttempts}`; the temp file is
deleted in a `finally`. Every child is bounded by `COMMAND_TIMEOUT`, so a
wedged case cannot block its worker forever.

The child's stdout and stderr are relayed at INFO level under a `[LangGraph]`
prefix, except the `UPDATE_WORKFLOW_GRAPH_RESULT=` line, which is parsed (the
**last** such line wins). No result line, or a non-zero exit, raises.

A failing case is logged with its traceback and counted as incomplete; the rest
of the batch continues. The process exits `0` only when every selected case
completed.

After a case finishes, both of its Docker images are removed. Absent images are
noted and skipped; a failed removal is a warning, not an error.

## Results

`output/<model>/result_repair_<model>.json`, where `<model>` is `LLM` with `/`
replaced by `-`. The file is a JSON object keyed by breaking commit.

Writes are serialised on a module-level lock and go through a temp file in the
same directory plus `os.fsync` and `os.replace`, so a crash mid-write cannot
leave a truncated results file.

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

- With `SPECIFIC_FILE` set: removes just those commits from the results file,
  `projects/<commit>/` and `output/<commit>/`.
- Without it: removes `projects/` and `output/` **entirely**, including
  accumulated results and every case checkpoint.

It defaults off deliberately — losing a batch run by omission is worse than
having to opt in.

## Single-case helper

`scripts/run-bump-case.sh <40-char-commit>.json` runs one upstream BUMP case
end to end:

```bash
./scripts/run-bump-case.sh 0305beafdecb0b28f7c94264ed20cdc4e41ff067.json
```

It validates the filename shape, downloads the record from
`chains-project/bump`, checks that `breakingCommit` matches the filename and
that the category is `COMPILATION_FAILURE`, then runs the batch runner with
`BENCHMARK_PATH`, `SPECIFIC_FILE`, `PROJECTS_PATH` and `OUTPUT_PATH` pointed at
a run-scoped directory (`single-case-<commit>-<timestamp>-<pid>`), an empty
exclusion list, and `BATCH_WORKERS=1`.

It requires `.venv` to exist with the project installed. If `docker` is not on
`PATH` but `podman` is, it generates a temporary `docker` shim that execs
podman.
