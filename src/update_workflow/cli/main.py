"""`update-workflow fix` -- repair a build broken by a dependency bump.

Runs against the developer's own checkout with their own Maven. Nothing is
written to their sources until they have seen the diff and said yes.
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import PipelineFlags, load_config
from ..graph import build_graph
from ..maven import classify_log
from ..process import run
from .detect import DependencyBump, detect_bump
from .jars import resolve_jars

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
    fix.add_argument("--max-attempts", type=int,
                     default=int(os.getenv("MAX_ATTEMPT", "3")),
                     help="repair attempts before giving up (default: 3)")
    fix.add_argument("--yes", action="store_true",
                     help="apply the patch without asking")
    fix.add_argument("--dry-run", action="store_true",
                     help="show the patch and exit without applying")
    fix.add_argument("-v", "--verbose", action="store_true",
                     help="show tracebacks and tool output")
    return parser


#: Provider -> the environment variable holding its key.
PROVIDER_KEYS = {
    "openai": "API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


def _missing_llm_config() -> str | None:
    """Check the model is configured before spending a build on finding out."""
    provider = os.getenv("LLM_TYPE")
    if not provider:
        return (
            "No model configured. Set LLM_TYPE to one of "
            f"{', '.join(sorted(PROVIDER_KEYS))} (plus LLM and the API key),\n"
            "in the environment or a .env file."
        )
    if provider not in PROVIDER_KEYS:
        return (
            f"LLM_TYPE={provider!r} is not recognised. "
            f"Expected one of: {', '.join(sorted(PROVIDER_KEYS))}."
        )
    key = PROVIDER_KEYS[provider]
    if not os.getenv(key):
        return f"LLM_TYPE={provider} needs {key} to be set."
    if not os.getenv("LLM"):
        return "LLM is not set (the model name, e.g. LLM=gpt-6-luna)."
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


def _diff(before: Path, after: Path) -> str:
    return run(["diff", "-u", str(before), str(after)], check=False).stdout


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

    workspace = Path(tempfile.mkdtemp(prefix="update-workflow-"))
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
        print("building... ", end="", flush=True)
        from ..builders import LocalBuilder

        LocalBuilder(settings=str(settings) if settings else None).build(
            sandbox, log_path
        )
        category = classify_log(log_path)
        if category == "BUILD_SUCCESS":
            print("ok -- nothing to repair")
            return 0
        print(category)

        # Resolved once, here, and carried in the state. Printing "continuing
        # without API diff" was not enough on its own: the repair re-read
        # PIPELINE from the environment, so it continued *with* the diff and
        # ran the helper against jars that were never staged.
        flags = PipelineFlags.from_env()
        if flags.api_diff:
            if bump.kind != "dependency":
                # A parent or an imported BOM is packaging, not code: there is
                # no jar whose API could have changed. It still names the
                # version move for the prompt.
                print(f"a {bump.kind} bump has no jar to diff; "
                      "continuing without API diff")
                flags = flags.without_api_diff()
            elif resolve_jars(bump, sandbox.parent, settings) is None:
                print("could not resolve both jars; continuing without API diff")
                flags = flags.without_api_diff()

        state: dict[str, Any] = {
            "pipeline": {
                "clientFolder": str(sandbox),
                "outPutPatchFolder": str(workspace / "patches"),
                "libraryName": bump.group_id,
                "baseVersion": bump.previous_version,
                "newVersion": bump.new_version,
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
            "pipelineName": flags.name,
            "buildMode": "local",
            "mavenSettings": str(settings) if settings else None,
            "dockerImage": "",
            "logFilePath": str(log_path),
            "maxAttempts": args.max_attempts,
            "attemptNumber": 1,
            "attempts": [],
        }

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
        if not original.exists():
            created.append(relative)
        elif original.is_file() and original.read_bytes() != candidate.read_bytes():
            modified.append(relative)
    return Changes(modified=modified, created=created)


def _report(final: dict[str, Any], project: Path, sandbox: Path,
            args: argparse.Namespace) -> int:
    attempts = final.get("attempts", [])
    succeeded = any(attempt["successful"] for attempt in attempts)
    changes = _changed_files(project, sandbox)

    if not changes:
        # A green build with nothing changed is not a repair -- it means the
        # failure did not reproduce in the sandbox. Say which of the two
        # happened rather than reporting both as "no repair found".
        if succeeded:
            print("\nthe build passes in the sandbox without any change; "
                  "nothing to apply")
            return 0
        print(f"\nno repair found after {len(attempts)} attempt(s)")
        for attempt in attempts:
            detail = attempt.get("error") or attempt["failureCategory"]
            print(f"  attempt {attempt['index']}: {detail}")
        return 1

    print()
    for relative in changes.modified:
        print(_diff(project / relative, sandbox / relative))
    for relative in changes.created:
        print(f"new file: {relative}")
        print(_diff(Path(os.devnull), sandbox / relative))
    print(f"{len(changes)} file(s) changed; "
          f"build {'passes' if succeeded else 'STILL FAILS'}")

    if not succeeded:
        print("\nNot applying: the build still fails after repair.")
        return 1
    if args.dry_run:
        print("\n--dry-run: not applying.")
        return 0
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
