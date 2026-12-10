# Java helper (Spoon / japicmp)

Spoon (source-code AST analysis) and japicmp (binary API diffing) are Java-only
libraries. Nothing else in the workflow needs a JVM, so the Java side was
reduced to one stateless analysis call behind a JSON protocol.

The helper is a **separate process, not a library**. The workflow writes a JSON
request to its stdin and reads a single prefixed line back from its stdout.
Everything the helper logs goes to stderr so it cannot corrupt that channel.

It runs as a best effort on every compilation repair: when it works, the
repair gets the API diff and the caller map; when it does not, the repair
falls back to the Maven log alone. It is not opt-in and there is no pipeline
flag — see [the prompt](pipelines-and-prompts.md).

## Building

```bash
mvn package      # produces target/SpoonJapicmpHelper.jar
```

`pom.xml` (module `spoon-japicmp-helper`) uses `maven-assembly-plugin` to
produce a fat jar with `io.github.projectlightpath.SpoonJapicmpHelper` as its
main class, under the fixed name `SpoonJapicmpHelper.jar`. Requires Java 21+.
Dependencies: `spoon-core`, `japicmp`, `slf4j-api`, `logback-classic`, `lombok`.

The Python side locates it through `UPDATE_WORKFLOW_JAVA_CLASSPATH`, which
`config.load_config()` defaults to `target/SpoonJapicmpHelper.jar`. If it is
unset entirely, `spoon.extract_spoon_japicmp` raises with an explanatory
message rather than letting `java -cp` fail obscurely.

## Protocol

**Invocation** (`spoon.py`):

```
java -cp $UPDATE_WORKFLOW_JAVA_CLASSPATH io.github.projectlightpath.SpoonJapicmpHelper
```

run with `cwd` = repository root, request JSON on stdin.

**Request:**

```json
{
  "clientFolder": "/…/projects/<commit>/<project>",
  "logFilePath":  "/…/<commit>.log",
  "oldJarPath":   "/…/projects/<commit>/<artifact>-<previousVersion>.jar",
  "newJarPath":   "/…/projects/<commit>/<artifact>-<newVersion>.jar",
  "errors":       { "<file path>": [ { …parse_maven_errors record… } ] }
}
```

The jar paths are derived by convention: both jars must sit **beside** the
project directory, named `<artifactId>-<version>.jar`. The batch runner copies
them out of the reproduction images; the CLI stages them there from the local
Maven repository (`cli/jars.py`).

All four string fields are required and must be non-blank; `errors` must be an
object. Anything else raises `IllegalArgumentException`.

**Response** — one line on stdout:

```
UPDATE_WORKFLOW_SPOON_RESULT={"files": { … }, "references": { … }}
```

Each error record in the response:

| Field | Source |
| --- | --- |
| `clientLinePosition`, `clientFilePath`, `fileName`, `errorMessage`, `additionalInfo`, `errorLinePositionInFile` | Echoed from the request |
| `lineInCode` | Always `""` in the current helper |
| `constructType` | Spoon's verdict on the error site: `Method`, `Field`, `Constructor`, `Type reference`, `Variable reference`, `Field reference`, or `Construct` |
| `apiChanges` | `[{ "action": "REMOVE"\|"ADD"\|…, "element": "…", "categoryTypes": ["METHOD_REMOVED", …] }]` |

`categoryTypes` is empty for every `ADD`, which is why the prompt builder falls
back to `constructType` rather than to a per-change value. The Python side
treats this response shape as a drop-in replacement for
`maven.parse_maven_errors` output.

### `references` — the caller map

Who else in the project uses each failing file, keyed by the same path as
`files`:

```json
"references": {
  "/pdb/src/.../MySqlQueryExceptionHandler.java": [
    { "relation": "uses",
      "file":     "/abs/.../engine/impl/MySqlEngine.java",
      "member":   "com….MySqlEngine.MYSQL_QUERY_EXCEPTION_HANDLER : QueryExceptionHandler" }
  ]
}
```

`relation` is `uses`, `extends`, or `implements`. `member` is a signature, not
source — a method with its parameter and return types, a field with its type,
or a type name for the two inheritance relations.

The point is the files that are **not** in `files`. Java being statically
typed, a breaking change usually breaks its callers too, so they fail to
compile and the repair already sees them. The ones that still compile are
invisible to the error log and are exactly what a repair breaks by accident:
widen a parameter, drop an overload, make a class abstract, and the next
rebuild blames the repair. A list of signatures is enough to prevent that and
cheap enough to put in a prompt.

Bounded at `MAX_REFERENCES_PER_FILE` (60) in the helper, then again at
`MAX_USED_BY_LINES` (25) in `repairs/compilation.py`, which also rewrites the
absolute paths as project-relative. Failing files with no references are
omitted. A failure to build the map is logged and returns `{}`: it is context
for a prompt, worth far less than the API changes the caller came for.

A non-zero exit, or stdout with no prefixed line, raises `RuntimeError` on the
Python side with both streams attached.

## How the analysis works

`SpoonJapicmpHelper.extract`:

1. Rebuild a `MavenErrorLog` from the request's `errors` map.
2. `JApiCmpAnalyze(oldApi, newApi)` — japicmp diffs the two jars into
   `JApiClass` entries, flattened to a set of `ApiChange`.
3. `Client(clientFolder)` with the **old** jar on the classpath, wrapped in
   `SpoonUtilities`.
4. `Client.createProjectModel()` — **one** Spoon model of the whole project,
   built once. `findMavenRoot` looks for a POM at the client folder or one
   level below (a checkout often has the module beside the staged jars) and
   uses `MavenLauncher` with `ALL_SOURCE`; failing that, a plain `Launcher`
   over the sources, which loses only the dependency classpath that
   `setNoClasspath` already tolerates.
5. `SpoonConstructExtractor.extractCausingConstructs()` — for each file in the
   error log, locate the AST elements on each error's line and keep those
   referring to a class japicmp flagged as changed. Files where nothing
   matches still appear, carrying the error with no `apiChanges`.
6. `findReferences` — `ProjectReferences` walks the same model for the
   `references` map.
7. Serialise.

Step 4 used to be inside step 5's loop, called as `createModel(<a .java
path>)`: a file has no `pom.xml` beside it, so the Maven branch could never
fire, every model held exactly one class, and the whole thing was rebuilt once
per file in the error log. Nothing could be asked about the rest of the
project — which is why there was no caller map.

With one model holding every file, the base name from the Maven log is no
longer enough to tell files apart. `SpoonUtilities.currentFile` is set per
error file and the absolute path decides, so errors reported against one
`Client.java` are not localised against another in a different package.

Step 5 is why the result can legitimately contain errors with an empty
`apiChanges` list: the failure is real but no API change explains it. The
repair simply builds its prompt without an API section in that case. It used
to return the terminal category `NOT_APIDIFF` and abandon the case, which
suited scoring an experiment and not repairing a build.

## Source layout

```
java/src/main/java/io/github/projectlightpath/
  SpoonJapicmpHelper.java         process entrypoint and JSON bridge
  SpoonConstructExtractor.java    error line -> Spoon element -> API change
  spoon/Client.java               Spoon launcher over the client project
  spoon/ProjectReferences.java    the caller map: who uses the failing files
  spoon/SpoonUtilities.java       model building, element localisation, filtering
  spoon/SpoonFullyQualifiedNameExtractor.java
  spoon/DirectFailuresScan.java
  spoon/ApiMetadata.java          a jar plus its name
  japicmp_analyzer/JApiCmpAnalyze.java   japicmp driver
  japicmp_analyzer/ApiChange.java        one change, with japicmp categories
  japicmp_analyzer/ApiChangeType.java    ADD / REMOVE / …
  failure_detection/DetectedFileWithErrors.java
  models/MavenErrorLog.java  models/ErrorInfo.java
  util/ConstructType.java         CtElement -> construct name; category -> construct name
java/src/main/resources/logback.xml      routes helper logging to stderr
```

`util/ConstructType.getConstruct` duplicates the category-to-construct mapping
that `prompts._api_change_type` performs on the Python side. The Python copy is
the one the prompt actually uses; the Java copy is currently unused by the
helper's output path.

## Debugging it standalone

```bash
java -cp target/SpoonJapicmpHelper.jar \
     io.github.projectlightpath.SpoonJapicmpHelper < request.json
```

Build `request.json` by hand or print the dict that `spoon.extract_spoon_japicmp`
assembles. Logging appears on stderr; the result is the last stdout line.
