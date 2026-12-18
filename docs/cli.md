# Local CLI — `update-workflow fix`

`src/update_workflow/cli/` — the front end a developer uses on their own
checkout after a dependency bump broke the build. It prepares the project,
drives the [repair graph](workflow-graph.md), and ends by asking: nothing is
written to the user's sources until they have seen the diff and said yes.

```bash
cd my-project
update-workflow fix
```

## Options

| Flag | Default | Effect |
| --- | --- | --- |
| `-C`, `--directory` | cwd | Project directory |
| `--base` | `HEAD` | Git ref to compare `pom.xml` against |
| `--dependency GROUP:ARTIFACT` | — | Skip detection |
| `--from` / `--to` | — | Versions, required with `--dependency` |
| `-s`, `--settings FILE` | `$MAVEN_SETTINGS` | `settings.xml` for every Maven call |
| `--maven-image IMAGE` | selected from the project JDK | Maven and JDK image for the build and repair attempts |
| `--java-version MAJOR` | detected | Choose the JDK for the default Maven image |
| `--container-engine podman\|docker` | first installed of Podman and Docker | Engine for container builds |
| `--local-maven` | off | Use host Maven and its JDK |
| `--max-attempts N` | `$MAX_ATTEMPT` or 3 | Repair attempts |
| `--yes` | off | Apply without asking |
| `--dry-run` | off | Show each repair attempt, the patch, and build verification |
| `-v`, `--verbose` | off | DEBUG logging and tracebacks |

Exit codes: `0` success (including "nothing to repair", a declined apply, and
`--dry-run`), `1` no repair found or the build still fails, `2` usage or
configuration error.

## Flow

1. **Pre-flight.** `load_config()`, then check for `pom.xml` and check the
   model configuration *before* spending a build on finding out it is missing.
   `_missing_llm_config` verifies that `LLM` is a `provider/model` identifier.
   LiteLLM reads credentials and endpoint settings from the provider's usual
   environment variables.
2. **Resolve `--settings`** to an absolute path and verify it exists. Maven
   runs with the sandbox as its working directory, so a relative path would
   resolve against the wrong place, and a typo should be reported here rather
   than as an unexplained build failure later. Read after `load_config()` so
   `MAVEN_SETTINGS` can live in `.env` like everything else.
3. **Detect the bump** (below), or take it from `--dependency/--from/--to`.
4. **Sandbox.** `copytree` the project to a temp directory, excluding `.git`
   and `target`.
5. **Build** the sandbox with the selected Maven image or with host Maven
   when requested, then classify the log. A
   `BUILD_SUCCESS` here means there is nothing to repair; exit 0.
6. **API-diff only:** stage both jars beside the sandbox. If either cannot be
   resolved, print a notice and continue without API-diff information rather
   than failing.
7. **Run the graph** in-process — `build_graph().invoke(state, …)`, no
   checkpointer. The state records the selected build mode, `mavenSettings`, a
   synthetic `breakingUpdate` with `breakingCommit: "local"`, and
   `outPutPatchFolder` inside the temp workspace.
8. **Report and apply** (below).
9. **Delete the workspace** in a `finally`, whatever happened.

The graph classifies the log again in its `classify` node. The CLI's own
classification exists to short-circuit a passing build and to print the
category before the repair starts.

## Build with a Maven container

Container builds are the default. The CLI looks for a single JDK in
GitHub Actions jobs that set up Java and run Maven. If those jobs supply
no JDK, it checks compiler release, target, and source settings in the
checkout's POMs and local parents, with `java.version` as a fallback.
When the declaration is missing or ambiguous, choose
`--java-version MAJOR` or `--maven-image IMAGE`.

The automatic images use Eclipse Temurin JDK 8, 11, 17, 21, or 25 with
Maven 3.9.11, or JDK 26 with Maven 3.9.16. The CLI prints its choice and
checks the JDK reported by Maven before running the build. For other JDKs
or a project that uses a remote parent, profile, or toolchain to determine
its build JDK, supply an explicit image when needed.

```bash
update-workflow fix --dry-run

update-workflow fix --dry-run --container-engine podman --java-version 17

update-workflow fix --dry-run --container-engine podman \
  --maven-image docker.io/library/maven:3.9.11-eclipse-temurin-21
```

Use `--container-engine docker` for Docker. On macOS, start Podman Machine
or Docker Desktop first. A registry digest in `--maven-image` pins the exact
image contents across runs. See the [official Maven images](https://hub.docker.com/_/maven).

The initial build, dependency lookups, and repair rebuilds use the same
image and a Maven repository shared within that run. Use `--settings FILE`
for mirrors and private repositories. The settings file must be available
to the container engine as a bind mount. Dry runs print a container command
for verifying the resulting patch. If Maven reports a class-file version
mismatch, rerun with an image that has the required JDK. The optional
Spoon/japicmp helper still uses the host Java installation.

## Why a sandbox

The repair edits sources in place and uses Git for its own bookkeeping —
`git init` if needed, branches, commits (see [repairs](repairs.md)). That is
fine against a disposable checkout; against somebody's working repository it
is not. So everything happens on a copy, and the user's tree is
touched only once they have approved the diff.

## Bump detection

`cli/detect.py` compares the project in the working tree against the same
project at a Git ref, and reports what moved. Both sides are resolved to
`(groupId, artifactId) -> version` for every dependency, BOM and external
parent the project pins; the result is whatever differs.

**Exactly one** change returns a `DependencyBump`. Zero or several return
`None`, and the caller asks for explicit coordinates rather than guessing which
one broke the build. Several artifacts moving by the *same* amount is one
property or one BOM being bumped, not several updates, so that is reported as
a single bump with the siblings listed in `also`.

With the default `--base HEAD`, two refs are tried in order: `HEAD` first, then
`HEAD~1`. The working tree is checked first for the uncommitted case, but a
Dependabot or Renovate bump arrives *as* a commit — so comparing the working
tree against `HEAD` finds nothing in the most common case of all, and `HEAD~1`
catches it. An explicit `--base` disables the fallback.

### How a version is resolved

Versions are rarely written literally, so reading `<version>` off the raw XML
finds nothing for most real projects. `resolve_project` resolves what Maven
would resolve, short of invoking Maven:

| Source | Handled |
| --- | --- |
| Literal `<version>` | yes |
| `${property}`, own or from a parent in the project | yes, recursively |
| `<dependencyManagement>`, own or inherited in the project | yes |
| `<modules>` — every module POM is read, not just the root | yes |
| Built-ins (`${project.version}`, `${project.groupId}`, …) | yes |
| Profile dependencies | yes, deliberately over-inclusive |
| Versions living in a **remote** parent or imported BOM | reported as the parent/BOM move |

Both sides of the comparison go through the same code: `WorkingTree` reads the
current checkout, `GitRef` reads `git show <ref>:<path>`, behind one
`PomSource` protocol.

### The three kinds of bump

`DependencyBump.kind` says what moved, and the CLI prints it:

- `dependency` — a dependency's resolved version changed. Most specific, so it
  is preferred when more than one kind changed.
- `bom` — an imported BOM (`<scope>import</scope>`) moved. The versions it
  manages live in a remote artifact this never fetches, so the BOM's own move
  is the signal.
- `parent` — a parent POM that is not part of this project moved
  (`spring-boot-starter-parent` and friends). Same reasoning.

A `bom` or `parent` bump has no jar whose API could have changed, so the
Jar resolution is skipped for them and the repair falls back to a prompt
without API-diff information. The version move still reaches the prompt.

### Known gaps

Profiles are read but not evaluated, so a dependency only present under an
inactive profile still counts. Versions that stay unresolved after all of the
above — a `${property}` defined only in a remote parent — are skipped rather
than compared as literal `${...}` strings to themselves. Resolving those
exactly would mean running `mvn help:effective-pom` against both revisions.

## API diff locally

`cli/jars.py` stages the old and new jars beside the sandbox, which is where
the [Java helper](java-helper.md) expects them.

1. Ask Maven for the real local repository
   (`help:evaluate -Dexpression=settings.localRepository`), honouring
   `--settings`, falling back to `~/.m2/repository`.
2. For each version, look for
   `<group as dirs>/<artifact>/<version>/<artifact>-<version>.jar`; if absent,
   `mvn dependency:get` it.
3. Copy both into the sandbox's parent as `<artifact>-<version>.jar`.

Returns `None` if either jar is still missing — not fatal; the caller falls
back to a prompt without API-diff information.

## Reporting and applying

The CLI compares the sandbox with the original project and prints a unified
diff for files the repair modified or created. It skips build output and
scratch files.

With `--dry-run`, the report shows the Maven errors that led to each attempt,
the full prompt for each model call (including retries), and the attempt's
result. It includes model call errors and shows rejected replies with the
reason they could not be applied. The summary explains why the repair tried
each change, lists the final file edits and Maven result, and gives a command that
uses the same Maven settings and any selected test locale. Model explanations
come from the same replies as the edits.
If the build still fails, the summary labels the edits as candidates and
includes an excerpt from the latest Maven errors and any deeper exception
causes. The report ends with the
final patch as a unified diff and its verification status.

- A failed build exits 1.
- A passing build with no file edits, including a locale-only repair, exits 0.
- A passing dry run prints the edits and exits 0.
- To apply a verified patch, use `--yes` or answer `y` at the prompt.

Because `_confirm` returns `False` when stdin is not a TTY, piping the command
never applies a patch by accident — pass `--yes` in a script.

## Private repositories

`-s/--settings` (or `MAVEN_SETTINGS`) is threaded through every Maven call the
run makes: the initial build, the rebuild after each repair attempt, and the
`dependency:get` jar downloads.

```bash
update-workflow fix --settings ~/.m2/corp-settings.xml
```
