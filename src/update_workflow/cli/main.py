"""`update-workflow fix` -- repair a build broken by a dependency bump.

Builds a copy of the checkout with host Maven or a Maven container. The
checkout is updated only when the verified patch is approved.
"""

from __future__ import annotations

import argparse
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..builders import MAVEN_BUILD_ARGS, ContainerBuilder, builder_for
from ..config import load_config
from ..graph import build_graph
from ..jvm_locale import jvm_locale_options
from ..maven import classify_log, maven_error_lines, maven_exception_details, maven_settings_args
from ..process import run
from .detect import DependencyBump, Pom, detect_bump, parse_pom
from .jars import resolve_jars
from .java import detect_java, maven_image, maven_runtime_java

LOG = logging.getLogger("update_workflow.cli")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="update-workflow",
        description="Repair a Maven build broken by a dependency update.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    fix = sub.add_parser("fix", help="diagnose and repair the current project")
    fix.add_argument("-C", "--directory", type=Path, default=Path.cwd(),
                     help="project directory (default: current)")
    fix.add_argument("--base", default="HEAD",
                     help="git ref to compare pom.xml against (default: HEAD)")
    fix.add_argument("--dependency", metavar="GROUP:ARTIFACT",
                     help="skip detection and name the bumped dependency")
    fix.add_argument("--from", dest="from_version", help="previous version")
    fix.add_argument("--to", dest="to_version", help="new version")
    fix.add_argument("-s", "--settings", metavar="FILE",
                     help="Maven settings.xml to build with "
                          "(default: $MAVEN_SETTINGS, else Maven's own)")
    environment = fix.add_mutually_exclusive_group()
    environment.add_argument("--maven-image", metavar="IMAGE",
                             help="override the Maven/JDK image selected from the project")
    environment.add_argument("--java-version", type=int, metavar="MAJOR",
                             help="choose the JDK major for the default Maven image")
    environment.add_argument("--local-maven", action="store_true",
                             help="use host Maven and its JDK")
    fix.add_argument("--container-engine", choices=("podman", "docker"),
                     help="container engine (default: first installed of Podman or Docker)")
    fix.add_argument("--max-attempts", type=int,
                     default=int(os.getenv("MAX_ATTEMPT", "3")),
                     help="repair attempts before giving up (default: 3)")
    fix.add_argument("--yes", action="store_true",
                     help="apply the patch without asking")
    fix.add_argument("--dry-run", action="store_true",
                     help="show each attempt's errors and prompts, and the final patch without applying")
    fix.add_argument("-v", "--verbose", action="store_true",
                     help="show tracebacks and tool output")
    return parser


def _missing_llm_config() -> str | None:
    """Check the model is configured before spending a build on finding out."""
    model = (os.getenv("LLM") or "").strip()
    if not model:
        return (
            "No model configured. Set LLM to a LiteLLM provider/model identifier, "
            "for example LLM=openai/gpt-6-luna, in the environment or a .env file."
        )
    provider, separator, model_id = model.partition("/")
    if not separator or not provider.strip() or not model_id.strip():
        return (
            f"LLM={model!r} must use LiteLLM provider/model form, "
            "for example LLM=openai/gpt-6-luna."
        )
    return None


def _explicit_bump(args: argparse.Namespace) -> DependencyBump | None:
    if not (args.dependency and args.from_version and args.to_version):
        return None
    group, _, artifact = args.dependency.partition(":")
    if not artifact:
        raise SystemExit("--dependency must be GROUP:ARTIFACT")
    return DependencyBump(group, artifact, args.from_version, args.to_version)


def _settings_file(value: str | None) -> Path | None:
    """Absolute path to the settings.xml, or None.

    Maven runs with the sandbox as its working directory, so a relative
    `--settings` would be resolved against the wrong place; and a typo should
    be reported here rather than as an unexplained build failure later.
    """
    if not value:
        return None
    path = Path(value).expanduser()
    if not path.is_file():
        raise SystemExit(f"--settings: no such file: {path}")
    return path.resolve()


def _diff(before: Path, after: Path, relative: Path, *, created: bool = False) -> str:
    name = relative.as_posix()
    original_label = os.devnull if created else f"a/{name}"
    return run(
        ["diff", "-u", "-L", original_label, "-L", f"b/{name}", str(before), str(after)],
        check=False,
    ).stdout


def _confirm(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(prompt).strip().lower() in {"y", "yes"}
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _run_fix(args: argparse.Namespace) -> int:
    project = args.directory.resolve()
    # Search for .env from the project being repaired, not from wherever the
    # package happens to be installed.
    load_config(project)
    if not (project / "pom.xml").is_file():
        print(f"No pom.xml in {project}", file=sys.stderr)
        return 2

    missing = _missing_llm_config()
    if missing:
        print(missing, file=sys.stderr)
        return 2

    # After load_config(), so MAVEN_SETTINGS can live in .env like the rest.
    settings = _settings_file(args.settings or os.getenv("MAVEN_SETTINGS"))

    engine = args.container_engine
    image = args.maven_image
    java_version = None
    if args.local_maven and engine:
        print("--container-engine requires a container build. Remove --local-maven to use it.", file=sys.stderr)
        return 2
    if not args.local_maven:
        engine = engine or next((name for name in ("podman", "docker") if shutil.which(name)), None)
        if engine is None or not shutil.which(engine):
            print(f"Could not find {engine or 'Podman or Docker'}. Install a container engine or use --local-maven.",
                  file=sys.stderr)
            return 2
        if not image:
            try:
                if args.java_version is None:
                    java_version, java_source = detect_java(project)
                else:
                    java_version, java_source = args.java_version, "--java-version"
                image = maven_image(java_version)
            except (OSError, ValueError) as error:
                print(error, file=sys.stderr)
                return 2
            print(f"Selected Java {java_version} from {java_source}: {image}")

    bump = _explicit_bump(args)
    if bump is None:
        # Uncommitted bump first, then the previous commit: a Dependabot or
        # Renovate bump arrives *as* a commit, so comparing the working tree
        # against HEAD finds nothing in the most common case of all.
        refs = [args.base] if args.base != "HEAD" else ["HEAD", "HEAD~1"]
        for ref in refs:
            bump = detect_bump(project, ref)
            if bump is not None:
                break
    if bump is None:
        print(
            "Could not identify a single dependency bump.\n"
            "Pass it explicitly: --dependency GROUP:ARTIFACT --from X --to Y",
            file=sys.stderr,
        )
        return 2
    print(f"detected: {bump}")

    # Podman Machine and Docker Desktop can share the home directory with the
    # Linux VM. macOS's default temporary directory is outside that share.
    temp_root = Path.home() if engine and sys.platform == "darwin" else None
    workspace = Path(tempfile.mkdtemp(prefix="update-workflow-", dir=temp_root))
    try:
        # The repair edits sources in place and uses Git for its own
        # bookkeeping -- branches and commits. That is fine against a
        # disposable benchmark checkout; against somebody's working
        # repository it is not. So everything happens on a copy, and the
        # user's tree is only touched once they have approved the diff.
        sandbox = workspace / "project"
        shutil.copytree(project, sandbox,
                        ignore=shutil.ignore_patterns(".git", "target"))

        log_path = workspace / "maven.log"
        state: dict[str, Any] = {
            "pipeline": {
                "clientFolder": str(sandbox),
                "logFilePath": str(log_path),
                "outPutPatchFolder": str(workspace / "patches"),
            },
            "breakingUpdate": {
                "breakingCommit": "local",
                "updatedDependency": {
                    "dependencyGroupID": bump.group_id,
                    "dependencyArtifactID": bump.artifact_id,
                    "previousVersion": bump.previous_version,
                    "newVersion": bump.new_version,
                },
            },
            "buildMode": "container" if engine else "local",
            "mavenSettings": str(settings) if settings else None,
            "dockerImage": "",
            "logFilePath": str(log_path),
            "maxAttempts": args.max_attempts,
            "captureAttemptDetails": args.dry_run,
            "attemptNumber": 1,
            "attempts": [],
        }
        if engine:
            state.update(containerEngine=engine, mavenImage=image)
        builder = builder_for(state)
        try:
            if java_version is not None:
                assert isinstance(builder, ContainerBuilder)
                print("Checking the container's Maven runtime...", flush=True)
                version = builder.run_maven(sandbox, ["--version"])
                runtime = maven_runtime_java(version.stdout) if version.returncode == 0 else None
                if runtime != java_version:
                    actual = f"Java {runtime}" if runtime is not None else "an unreadable Java version"
                    raise RuntimeError(
                        f"Maven in {image} reported {actual}; expected Java {java_version}. "
                        "Choose an image with the required JDK using --maven-image."
                    )
            print(f"building with {engine} using {image}... " if engine else "building... ",
                  end="", flush=True)
            builder.build(sandbox, log_path)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            print(f"\nCould not run the Maven build: {error}", file=sys.stderr)
            return 2
        category = classify_log(log_path)
        if category == "BUILD_SUCCESS":
            print("ok -- nothing to repair")
            return 0
        print(category)

        # Stage both jars beside the sandbox for the optional API-diff helper.
        if bump.kind != "dependency":
            print(f"a {bump.kind} bump has no jar to diff; "
                  "repairing without the API diff")
        else:
            if isinstance(builder, ContainerBuilder):
                jars = resolve_jars(bump, sandbox.parent, settings, container=builder, project=sandbox)
            else:
                jars = resolve_jars(bump, sandbox.parent, settings)
            if jars is None:
                print("could not resolve both jars; repairing without the API diff")

        print("repairing...")
        final = build_graph().invoke(
            state, config={"recursion_limit": max(25, 2 * args.max_attempts + 10)}
        )
        return _report(final, project, sandbox, args)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


#: Directories the repair's own bookkeeping owns, never part of a patch.
IGNORED_DIRECTORIES = {".git", "target"}

#: Files a repair leaves behind as scratch, likewise not part of the patch.
IGNORED_FILES = {"pom_backup.xml", "mavenLog.log", "output.log"}


@dataclass(frozen=True)
class Changes:
    """What the repair did to the sandbox, relative to the project."""

    modified: list[Path]
    created: list[Path]

    def __bool__(self) -> bool:
        return bool(self.modified or self.created)

    def __len__(self) -> int:
        return len(self.modified) + len(self.created)


def _changed_files(project: Path, sandbox: Path) -> Changes:
    """Everything the repair rewrote or added, as project-relative paths.

    Not just `*.java`: the Werror repair edits `pom.xml` and the Java-version
    repair edits workflow YAML. Globbing only Java sources meant those repairs
    could succeed and the CLI would still report "no repair found" and apply
    nothing, because it could not see what they had changed.
    """
    modified: list[Path] = []
    created: list[Path] = []
    for candidate in sorted(sandbox.rglob("*")):
        if not candidate.is_file() or candidate.is_symlink():
            continue
        relative = candidate.relative_to(sandbox)
        if IGNORED_DIRECTORIES.intersection(relative.parts):
            continue
        if relative.name in IGNORED_FILES:
            continue
        original = project / relative
        # A symlink in the user's tree is left alone: `copytree` copied its
        # contents into the sandbox, so a repair editing it would otherwise
        # be applied by writing *through* the link, to a file that may not
        # even be inside the project.
        if any(parent.is_symlink() for parent in (original, *original.parents)
               if parent.is_relative_to(project)):
            LOG.warning("Skipping %s: it is a symbolic link in the project", relative)
            continue
        if not original.exists():
            created.append(relative)
        elif original.is_file() and original.read_bytes() != candidate.read_bytes():
            modified.append(relative)
    return Changes(modified=modified, created=created)


def _print_patch(project: Path, sandbox: Path, changes: Changes) -> None:
    for relative in changes.modified:
        print(_diff(project / relative, sandbox / relative, relative))
    for relative in changes.created:
        print(f"new file: {relative}")
        print(_diff(Path(os.devnull), sandbox / relative, relative, created=True))


def _declared_versions(pom: Pom) -> dict[str, set[str | None]]:
    versions: dict[str, set[str | None]] = defaultdict(set)
    for kind, dependencies in (
        ("dependency", pom.dependencies),
        ("dependencyManagement entry for", pom.managed),
    ):
        for dependency in dependencies:
            coordinate = f"{dependency.group_id}:{dependency.artifact_id}"
            qualifiers = ", ".join(filter(None, (dependency.type, dependency.scope)))
            label = f"{kind} {coordinate} ({qualifiers})" if qualifiers else f"{kind} {coordinate}"
            versions[label].add(dependency.version)
    return versions


def _print_pom_changes(original: Path, edited: Path) -> None:
    before = parse_pom(original.read_text(encoding="utf-8", errors="replace"))
    after = parse_pom(edited.read_text(encoding="utf-8", errors="replace"))
    if before is None or after is None:
        return
    original_versions = _declared_versions(before)
    for label, versions in sorted(_declared_versions(after).items()):
        previous = original_versions.get(label, set())
        # A coordinate may have several versions in different profiles.
        if versions == previous or len(versions) != 1 or len(previous) > 1:
            continue
        version = next(iter(versions))
        old_version = next(iter(previous), None)
        if version and old_version:
            print(f"    Update {label} from {old_version} to {version}")
        elif version and not previous:
            print(f"    Add {label} with version {version}")
        elif version:
            print(f"    Set {label} to {version}")


def _maven_diagnostics(lines: list[str], sandbox: Path) -> Iterator[str]:
    resolved_sandbox = sandbox.resolve()
    for line in lines:
        if not line.startswith(("at ", "... ")):
            yield line.replace(f"{resolved_sandbox}/", "").replace(f"{sandbox}/", "")


def _print_attempts(attempts: list[dict[str, Any]], sandbox: Path) -> None:
    if not attempts:
        return
    print("\nRepair attempts")
    shown_prompts: set[Path] = set()
    for attempt in attempts:
        print(f"\nAttempt {attempt['index']}")
        if evidence := attempt.get("input"):
            print(f"  Input failure: {evidence['failureCategory']}")
            diagnostics = list(_maven_diagnostics(evidence["mavenErrors"], sandbox))
            if diagnostics:
                print("  Maven errors before repair")
                for line in diagnostics:
                    print(f"    {line}")
            else:
                print("  No Maven error messages available.")

        folder = attempt.get("outputFolder")
        prompts = sorted((Path(folder) / "prompts").glob("*_prompt.txt")) if folder else []
        # If attempt initialization failed, outputFolder can still refer to the previous attempt.
        new_prompts = [path for path in prompts if path.is_file() and path not in shown_prompts]
        if not new_prompts:
            print("  No model prompt for this attempt.")
        for number, path in enumerate(new_prompts, start=1):
            prompt = path.read_text(encoding="utf-8")
            print(f"\n  Model prompt {number} ({path.name})")
            print("----- BEGIN PROMPT -----")
            print(prompt, end="" if prompt.endswith("\n") else "\n")
            print("----- END PROMPT -----")
            shown_prompts.add(path)

        print(f"  Result: {attempt['failureCategory']}")
        if detail := attempt.get("error"):
            for line in detail.splitlines():
                print(f"    {line}")
        if attempt["failureCategory"] == "ERROR_MODEL_RESPONSE":
            for path in new_prompts:
                response_path = path.parent.parent / "responses" / path.name.replace(
                    "_prompt.txt", "_model_response.txt",
                )
                if response_path.is_file():
                    response = response_path.read_text(encoding="utf-8")
                    print(f"\n  Model reply ({response_path.name})")
                    print("----- BEGIN MODEL REPLY -----")
                    print(response.rstrip() or "(empty reply)")
                    print("----- END MODEL REPLY -----")


def _print_repair_explanation(attempts: list[dict[str, Any]], sandbox: Path) -> None:
    decisions = [attempt for attempt in attempts if attempt.get("notes")]
    if not decisions:
        return
    print("\nWhy the repair made these changes")
    for attempt in decisions:
        print(f"  Attempt {attempt['index']}")
        if evidence := attempt.get("input"):
            diagnostics = list(_maven_diagnostics(evidence["mavenErrors"], sandbox))
            assertions = [line for line in diagnostics
                          if line.lower().startswith(("expected:", "but:", "but was:"))]
            relevant = [line for line in diagnostics
                        if not line.startswith(("COMPILATION ERROR", "Tests run:"))]
            for line in (assertions or relevant or diagnostics)[:2]:
                print(f"    Maven reported: {line}")
        for note in attempt["notes"]:
            print(f"    {note}")
        print(f"    Result: {attempt['failureCategory']}")


def _container_recheck(state: dict[str, Any], project: Path) -> str:
    builder = builder_for(state)
    assert isinstance(builder, ContainerBuilder)
    return shlex.join(builder.command(project, MAVEN_BUILD_ARGS))


def _dry_run_report(final: dict[str, Any], project: Path, sandbox: Path,
                    changes: Changes, succeeded: bool) -> None:
    print("\nDry-run repair summary")
    if succeeded:
        print("  Maven verification passed.")
    elif final.get("failureCategory") == "ERROR_MODEL_RESPONSE":
        print("  The last model reply was rejected before Maven could verify its edits.")
    else:
        print("  Maven verification failed. Repair is incomplete.")

    _print_repair_explanation(final.get("attempts", []), sandbox)

    if changes:
        print("\nFile changes" if succeeded else "\nCandidate file changes")
        for relative in changes.modified:
            print(f"  Update {relative}")
            if relative.name == "pom.xml":
                _print_pom_changes(project / relative, sandbox / relative)
        for relative in changes.created:
            print(f"  Create {relative}")

    log_path = final.get("logFilePath")
    if not succeeded and log_path and Path(log_path).is_file():
        errors = maven_error_lines(Path(log_path))
        excerpt = list(_maven_diagnostics(errors, sandbox))[:8]
        if excerpt:
            print("\nLatest Maven errors")
            for line in excerpt:
                print(f"  {line}")
            causes = _maven_diagnostics(maven_exception_details(errors), sandbox)
            deeper_causes = [line for line in causes if line not in excerpt][-8:]
            if deeper_causes:
                print("\nNested exception details")
                for line in deeper_causes:
                    print(f"  {line}")

    print("\nAfter making the file changes, recheck from the same shell" if succeeded and changes
          else "\nRecheck with Maven from the same shell")
    if final.get("buildMode") == "container":
        if locale := final.get("mavenTestLocale"):
            print(f"  Maven test locale: {locale}")
        print(f"  {_container_recheck(final, project)}")
        return

    maven = shlex.join([
        final.get("mavenExecutable", "mvn"),
        *maven_settings_args(final.get("mavenSettings")),
        *MAVEN_BUILD_ARGS,
    ])
    environment = []
    if java_home := os.getenv("JAVA_HOME"):
        environment.append(f"JAVA_HOME={shlex.quote(java_home)}")
    if locale := final.get("mavenTestLocale"):
        print(f"\nMaven test locale: {locale}")
        options = jvm_locale_options(locale)
        environment.append(f'JAVA_TOOL_OPTIONS="${{JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }}{options}"')
    print(f"  cd {shlex.quote(str(project))}")
    print(f"  {' '.join([*environment, maven])}")


def _report(final: dict[str, Any], project: Path, sandbox: Path,
            args: argparse.Namespace) -> int:
    attempts = final.get("attempts", [])
    succeeded = any(attempt["successful"] for attempt in attempts)
    changes = _changed_files(project, sandbox)
    if args.dry_run:
        _print_attempts(attempts, sandbox)
        _dry_run_report(final, project, sandbox, changes, succeeded)
        if changes:
            status = "Maven tests passed" if succeeded else "candidate, Maven build still fails"
            print(f"\nFinal patch ({status})")
            _print_patch(project, sandbox, changes)
        else:
            print("\nFinal patch\nNo file changes.")
        return 0 if succeeded else 1

    locale = final.get("mavenTestLocale")
    if locale:
        if final.get("buildMode") == "container":
            print(f"\nMaven test locale {locale}. Recheck with the same image and locale.")
            print(f"  {_container_recheck(final, project)}")
        else:
            options = jvm_locale_options(locale)
            print(f'\nMaven test locale {locale}. To reproduce, set JAVA_TOOL_OPTIONS="{options}".')

    if not changes:
        # A green build with nothing changed is not a repair -- it means the
        # failure did not reproduce in the sandbox. Say which of the two
        # happened rather than reporting both as "no repair found".
        if succeeded:
            if locale:
                print("\nThe build passes with the selected test locale. No files to apply.")
            else:
                print("\nthe build passes in the sandbox without any change; "
                      "nothing to apply")
            return 0
        print(f"\nno repair found after {len(attempts)} attempt(s)")
        for attempt in attempts:
            detail = attempt.get("error") or attempt["failureCategory"]
            print(f"  attempt {attempt['index']}: {detail}")
        return 1

    print()
    _print_patch(project, sandbox, changes)
    print(f"{len(changes)} file(s) changed; "
          f"build {'passes' if succeeded else 'STILL FAILS'}")

    if not succeeded:
        print("\nNot applying: the build still fails after repair.")
        return 1
    if not (args.yes or _confirm("\nApply? [y/N] ")):
        print("not applied.")
        return 0

    for relative in (*changes.modified, *changes.created):
        destination = project / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sandbox / relative, destination)
    print(f"applied to {len(changes)} file(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level="DEBUG" if getattr(args, "verbose", False)
        else os.getenv("LOG_LEVEL", "ERROR").upper(),
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    if args.command == "fix":
        return _run_fix(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
