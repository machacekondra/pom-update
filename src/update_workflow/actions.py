"""Python implementations of the repair actions used by LangGraph.

Java is only used by :func:`extract_spoon_japicmp` for the source/API analysis
that depends on Spoon and japicmp. Classification, patch bookkeeping, Git,
Docker, prompt creation, and repair routing stay in Python.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[2]
JAVA_BASE_IMAGE = "ghcr.io/chains-project/breaking-updates:base-image"
JAVA_17_IMAGE = f"{JAVA_BASE_IMAGE}-java-17"
JAVA_CLASS_VERSIONS = {
    "45.0": "Java 1.0", "45.3": "Java 1.1", "46.0": "Java 1.2",
    "47.0": "Java 1.3", "48.0": "Java 1.4", "49.0": "Java 5",
    "50.0": "Java 6", "51.0": "Java 7", "52.0": "Java 8",
    "53.0": "Java 9", "54.0": "Java 10", "55.0": "Java 11",
    "56.0": "Java 12", "57.0": "Java 13", "58.0": "Java 14",
    "59.0": "Java 15", "60.0": "Java 16", "61.0": "Java 17",
    "62.0": "Java 18", "63.0": "Java 19", "64.0": "Java 20",
    "65.0": "Java 21", "66.0": "Java 22", "67.0": "Java 23",
}

FAILURE_PATTERNS = [
    (re.compile(r"class file has wrong version (\d+\.\d+), should be (\d+\.\d+)", re.I), "JAVA_VERSION_FAILURE"),
    (re.compile(r"(\[ERROR\] Tests run:|There are test failures|There were test failures|Failed to execute goal org\.apache\.maven\.plugins:maven-surefire-plugin)", re.I), "TEST_FAILURE"),
    (re.compile(r"warnings found and -Werror specified", re.I), "WERROR_FAILURE"),
    (re.compile(r"(COMPILATION ERROR|Failed to execute goal io\.takari\.maven\.plugins:takari-lifecycle-plugin.*?:compile)|Exit code: COMPILATION_ERROR", re.I), "COMPILATION_FAILURE"),
    (re.compile(r"BUILD SUCCESS", re.I), "BUILD_SUCCESS"),
    (re.compile(r"(Failed to execute goal org\.apache\.maven\.plugins:maven-enforcer-plugin|Failed to execute goal org\.jenkins-ci\.tools:maven-hpi-plugin)", re.I), "ENFORCER_FAILURE"),
    (re.compile(r"(Could not resolve dependencies|\[ERROR\] Some problems were encountered while processing the POMs|\[ERROR\] .*?The following artifacts could not be resolved)", re.I), "DEPENDENCY_RESOLUTION_FAILURE"),
    (re.compile(r"Failed to execute goal se\.vandmo:dependency-lock-maven-plugin:.*?:check", re.I), "DEPENDENCY_LOCK_FAILURE"),
]

ERROR_LINE_RE = re.compile(r"\[ERROR\] .*?:\[(\d+),\d+\]")
ERROR_PATH_RE = re.compile(r"/[^:/]+(/[^\[\]:]+)")
JAVA_VERSION_RE = re.compile(r"class file has wrong version (\d+\.\d+), should be (\d+\.\d+)", re.I)


def _load_config() -> None:
    load_dotenv(ROOT / ".env", override=False)
    os.environ.setdefault("UPDATE_WORKFLOW_JAVA_CLASSPATH", "target/SpoonJapicmpHelper.jar")


def classify_log(log_path: str | Path) -> str:
    content = Path(log_path).read_text(encoding="utf-8", errors="replace")
    for pattern, category in FAILURE_PATTERNS:
        if pattern.search(content):
            return category
    return "UNKNOWN_FAILURE"


def initialize_patch_folder(state: dict[str, Any]) -> str:
    pipeline = state["pipeline"]
    breaking_update = state["breakingUpdate"]
    output_root = Path(pipeline["outPutPatchFolder"])
    commit = breaking_update["breakingCommit"]
    patches = output_root / commit / "patches"
    patches.mkdir(parents=True, exist_ok=True)
    existing_numbers = [
        int(match.group(1))
        for child in patches.iterdir()
        if child.is_dir() and (match := re.fullmatch(r"patch(\d+)", child.name))
    ]
    patch_path = patches / f"patch{max(existing_numbers, default=0) + 1}"
    patch_path.mkdir()
    return str(patch_path)


def _command_timeout() -> int:
    """Wall-clock ceiling for any child process, in seconds.

    Without one, a wedged Maven build, Docker pull, or LLM call blocks its
    batch worker indefinitely.
    """
    return int(os.getenv("COMMAND_TIMEOUT", "3600"))


def _run(command: list[str], *, cwd: str | Path | None = None,
         check: bool = True, input_text: str | None = None,
         env: dict[str, str] | None = None,
         timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(
        command,
        cwd=cwd,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        check=False,
        timeout=_command_timeout() if timeout is None else timeout,
    )
    if check and process.returncode != 0:
        raise RuntimeError(
            f"Command failed ({process.returncode}): {' '.join(command)}\n"
            f"{process.stdout}\n{process.stderr}"
        )
    return process


def _git(project: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    git_env = os.environ.copy()
    git_env.setdefault("GIT_AUTHOR_NAME", "Update Workflow")
    git_env.setdefault("GIT_AUTHOR_EMAIL", "update-workflow@localhost")
    git_env.setdefault("GIT_COMMITTER_NAME", git_env["GIT_AUTHOR_NAME"])
    git_env.setdefault("GIT_COMMITTER_EMAIL", git_env["GIT_AUTHOR_EMAIL"])
    return _run(["git", "-C", str(project), *args], check=check, env=git_env)


def _ensure_git_repository(project: Path) -> None:
    if _git(project, "rev-parse", "--git-dir", check=False).returncode != 0:
        _git(project, "init")
    head = _git(project, "rev-parse", "--verify", "HEAD", check=False)
    if head.returncode != 0:
        _git(project, "add", "--all")
        _git(project, "commit", "--allow-empty", "-m", "Initial commit for breaking dependency update")
    branch = _git(project, "branch", "--list", "original_status").stdout.strip()
    if branch:
        _git(project, "checkout", "original_status")
    else:
        _git(project, "add", "--all")
        _git(project, "commit", "--allow-empty", "-m", "Committing changes to create branch original_status")
        _git(project, "checkout", "-b", "original_status")


def _new_branch(project: Path, name: str) -> None:
    exists = _git(project, "branch", "--list", name).stdout.strip()
    if exists:
        return
    _git(project, "add", "--all")
    _git(project, "commit", "--allow-empty", "-m", f"Committing changes to create branch {name}")
    _git(project, "checkout", "-b", name)


def _commit_changes(project: Path, message: str) -> None:
    _git(project, "add", "--all")
    _git(project, "commit", "--allow-empty", "-m", message)


def _docker(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["docker", *command], check=check)


def _ensure_image(image: str) -> None:
    if _docker(["image", "inspect", image], check=False).returncode != 0:
        _docker(["pull", image])


def _commit_project_to_image(image: str, project: Path) -> str:
    container = _docker(["create", image, "sh", "-c", "sleep infinity"]).stdout.strip()
    if not container:
        raise RuntimeError(f"Could not create a container from image {image}")
    try:
        _docker(["start", container])
        # The build containers run with --workdir /<project name> and read the
        # Maven log from /<project name>/mavenLog.log, so the patched sources
        # have to land there too. Copying to "/" would leave the original,
        # unpatched checkout in place and silently rebuild that instead.
        project_name = project.resolve().name
        _docker(["cp", f"{project.resolve()}/.", f"{container}:/{project_name}/"])
        return _docker(["commit", container]).stdout.strip()
    finally:
        _docker(["rm", "-f", container], check=False)


def _create_java_version_image(project: Path, java_version: str) -> str:
    project_name = project.resolve().name
    # Scope the tag to the case, not just the project. BUMP carries many
    # breaking commits per upstream project, so a project-only tag let
    # concurrent batch workers overwrite each other's images.
    case_id = project.resolve().parent.name
    base_image = JAVA_17_IMAGE if java_version == "Java 17" else JAVA_BASE_IMAGE
    tag_suffix = "breaking-update-java-17" if java_version == "Java 17" else "base"
    image_tag = f"{case_id}-{project_name}".lower() + f":{tag_suffix}"
    _ensure_image(base_image)
    container = _docker([
        "create", "--workdir", f"/{project_name}", base_image,
        "sh", "-c", "sleep infinity",
    ]).stdout.strip()
    if not container:
        raise RuntimeError(f"Could not create a container from image {base_image}")
    try:
        _docker(["start", container])
        _docker(["cp", f"{project.resolve()}/.", f"{container}:/{project_name}/"])
        m2_folder = project.parent / "m2" / ".m2"
        if m2_folder.exists():
            _docker(["cp", f"{m2_folder.resolve()}/.", f"{container}:/root/"])
        _docker(["commit", "--change", f"WORKDIR /{project_name}", container, image_tag])
        return image_tag
    finally:
        _docker(["rm", "-f", container], check=False)


def _reproduce(image: str, project: Path, log_path: Path, max_attempts: int) -> None:
    _ensure_image(image)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    project_name = project.resolve().name
    command = "set -o pipefail && mvn test -Dcheckstyle.skip=true -Dpmd.skip=true -B | tee mavenLog.log"
    attempts = max(1, max_attempts)
    for attempt in range(1, attempts + 1):
        # Retries exist to absorb transient Docker failures only. A build that
        # ran and produced a log is done, whatever Maven's verdict was -- the
        # caller classifies the log. Looping unconditionally would rebuild the
        # same sources `attempts` times and keep only the last log.
        try:
            container = _docker([
                "create", "--workdir", f"/{project_name}", image,
                "sh", "-c", command,
            ]).stdout.strip()
            if not container:
                raise RuntimeError(f"Could not create a build container from image {image}")
            try:
                _docker(["start", container])
                _docker(["wait", container])
                copied = _docker(["cp", f"{container}:/{project_name}/mavenLog.log", str(log_path)], check=False)
                if copied.returncode != 0:
                    raise RuntimeError(f"Could not copy the Maven log from container {container}: {copied.stderr}")
            finally:
                _docker(["rm", "-f", container], check=False)
            return
        except (RuntimeError, subprocess.TimeoutExpired):
            if attempt == attempts:
                raise


def _parse_maven_errors(log_path: Path) -> dict[str, list[dict[str, Any]]]:
    lines = log_path.read_text(encoding="latin-1", errors="replace").splitlines()
    errors: dict[str, list[dict[str, Any]]] = {}
    current_path: str | None = None
    index = 0
    while index < len(lines):
        line = lines[index]
        match = ERROR_LINE_RE.search(line)
        if match:
            path_match = ERROR_PATH_RE.search(line)
            if path_match:
                current_path = path_match.group(0)
            if current_path:
                details: list[str] = []
                next_index = index + 1
                while next_index < len(lines) and lines[next_index].startswith(" "):
                    details.append(lines[next_index])
                    next_index += 1
                error = {
                    "clientLinePosition": match.group(1),
                    "clientFilePath": current_path,
                    "fileName": Path(current_path).name,
                    "errorMessage": line,
                    "additionalInfo": "\n".join(details),
                    "errorLinePositionInFile": index + 1,
                }
                errors.setdefault(current_path, []).append(error)
                index = next_index
                continue
        index += 1
    return errors


def _source_file(project: Path, error_path: str) -> Path:
    relative = error_path.replace("\\", "/").lstrip("/")
    parts = Path(relative).parts
    if parts and parts[0] in {project.name, "project"}:
        parts = parts[1:]
    candidate = project.joinpath(*parts)
    if candidate.is_file():
        return candidate
    # Maven logs can contain a container prefix that differs from the local
    # checkout name. Find the source by its path suffix in that case.
    for source in project.rglob(Path(relative).name):
        if source.is_file() and source.as_posix().endswith("/".join(parts[-3:])):
            return source
    return candidate


def _buggy_line(project: Path, error: dict[str, Any]) -> str:
    source = _source_file(project, error["clientFilePath"])
    try:
        line_number = int(error["clientLinePosition"])
        return source.read_text(encoding="utf-8", errors="replace").splitlines()[line_number - 1].strip()
    except (OSError, IndexError, ValueError):
        return ""


def _extract_spoon_japicmp(state: dict[str, Any]) -> dict[str, Any]:
    classpath = os.environ.get("UPDATE_WORKFLOW_JAVA_CLASSPATH")
    if not classpath:
        raise RuntimeError(
            "API-diff repair needs UPDATE_WORKFLOW_JAVA_CLASSPATH for the Spoon/japicmp helper. "
            "Run through the Java launcher or set the helper classpath."
        )
    pipeline = state["pipeline"]
    update = state["breakingUpdate"]
    dependency = update["updatedDependency"]
    project = Path(pipeline["clientFolder"])
    parent = project.parent
    request = {
        "clientFolder": str(project),
        "logFilePath": pipeline["logFilePath"],
        "oldJarPath": str(parent / f"{dependency['dependencyArtifactID']}-{dependency['previousVersion']}.jar"),
        "newJarPath": str(parent / f"{dependency['dependencyArtifactID']}-{dependency['newVersion']}.jar"),
        "pipeline": os.getenv("PIPELINE", "BASELINE_API_DIFF"),
        "errors": _parse_maven_errors(Path(pipeline["logFilePath"])),
    }
    process = _run(
        ["java", "-cp", classpath, "io.github.projectlightpath.SpoonJapicmpHelper"],
        cwd=ROOT,
        input_text=json.dumps(request),
        check=False,
    )
    if process.returncode != 0:
        raise RuntimeError(
            f"Spoon/japicmp helper failed ({process.returncode}):\n"
            f"{process.stdout}\n{process.stderr}"
        )
    prefix = "UPDATE_WORKFLOW_SPOON_RESULT="
    for line in reversed(process.stdout.splitlines()):
        if line.startswith(prefix):
            return json.loads(line[len(prefix):])
    raise RuntimeError(f"Spoon/japicmp helper returned no result:\n{process.stdout}\n{process.stderr}")


def _store_errors(patch_folder: Path, stage: str,
                  errors: dict[str, list[dict[str, Any]]]) -> None:
    files_dir = patch_folder / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    (files_dir / f"{stage}_Files.txt").write_text(
        "\n".join(sorted(errors)) + ("\n" if errors else ""), encoding="utf-8"
    )
    error_dir = patch_folder / "errors" / stage
    error_dir.mkdir(parents=True, exist_ok=True)
    for file_path, file_errors in errors.items():
        destination = error_dir / f"{Path(file_path).name}.txt"
        existing: set[str] = set()
        for error in file_errors:
            message = re.sub(r"\[ERROR\] .*?:\[\d+,\d+\] ", "", error.get("errorMessage", ""))
            message += str(error.get("additionalInfo") or "").replace("\n", " ")
            entry = f"{error.get('clientLinePosition', '')}:{message}\n"
            if entry not in existing:
                with destination.open("a", encoding="utf-8") as output:
                    output.write(entry)
                existing.add(entry)


def _api_change_type(api_type: str) -> str:
    types = {
        "METHOD_ADDED_TO_INTERFACE": "Method", "METHOD_REMOVED": "Method",
        "METHOD_NOW_FINAL": "Method", "METHOD_NOW_ABSTRACT": "Method",
        "METHOD_RETURN_TYPE_CHANGED": "Method", "METHOD_ADDED_TO_PUBLIC_CLASS": "Method",
        "METHOD_DEFAULT_ADDED_IN_IMPLEMENTED_INTERFACE": "Method",
        "METHOD_ABSTRACT_ADDED_IN_IMPLEMENTED_INTERFACE": "Method",
        "METHOD_ABSTRACT_ADDED_IN_SUPERCLASS": "Method",
        "METHOD_NO_LONGER_THROWS_CHECKED_EXCEPTION": "Method",
        "METHOD_NOW_THROWS_CHECKED_EXCEPTION": "Method", "METHOD_REMOVED_IN_SUPERCLASS": "Method",
        "FIELD_REMOVED": "Field", "FIELD_NOW_FINAL": "Field", "FIELD_NO_LONGER_STATIC": "Field",
        "FIELD_NOW_STATIC": "Field", "FIELD_LESS_ACCESSIBLE": "Field",
        "ANNOTATION_DEPRECATED_ADDED": "Field", "FIELD_TYPE_CHANGED": "Field",
        "FIELD_STATIC_AND_OVERRIDES_STATIC": "Field", "FIELD_REMOVED_IN_SUPERCLASS": "Field",
        "FIELD_GENERICS_CHANGED": "Field", "CLASS_LESS_ACCESSIBLE": "Class",
        "CLASS_NOW_ABSTRACT": "Class", "CLASS_NOW_FINAL": "Class",
        "CLASS_NOW_CHECKED_EXCEPTION": "Class", "CLASS_REMOVED": "Class",
        "SUPERCLASS_ADDED": "Class", "SUPERCLASS_REMOVED": "Class", "CLASS_TYPE_CHANGED": "Class",
        "CLASS_GENERIC_TEMPLATE_CHANGED": "Class", "ANNOTATION_REMOVED": "Class",
        "ANNOTATION_ADDED": "Class", "TYPE_DEPENDENCY": "Class",
        "CLASS_GENERIC_TEMPLATE_GENERICS_CHANGED": "Class", "INTERFACE_REMOVED": "Interface",
        "INTERFACE_ADDED": "Interface", "METHOD_ABSTRACT_ADDED_TO_CLASS": "Interface",
        "METHOD_NEW_DEFAULT": "Interface", "CONSTRUCTOR_REMOVED": "Constructor",
    }
    return types.get(api_type, api_type)


def _make_prompt(pipeline_name: str, source: str,
                 errors: list[dict[str, Any]], api_result: dict[str, Any] | None) -> str:
    if pipeline_name == "ADVANCED":
        raise RuntimeError("Advanced prompt pipeline is not implemented")
    header = (
        "Act as an Automatic Program Repair (APR) tool, reply only with code, without explanation.\n"
        "You are specialized in breaking dependency updates, in which the failure is caused by an external dependency.\n"
        "To solve the failure you can only work on the client code."
    )
    source_block = f"the following client code fails:\n```java\n{source}\n```"
    if "BUGGY" in pipeline_name:
        lines = "\n".join(f"```java\n{error.get('lineInCode') or _buggy_line_from_source(source, error)}\n```" for error in errors)
        source_block += f"\nThe error is triggered in these specific lines:\n{lines}"

    error_lines: list[str] = []
    seen_errors: set[str] = set()
    api_lines: list[str] = []
    seen_api: set[str] = set()
    for error in errors:
        message = str(error.get("errorMessage") or "")
        additional = str(error.get("additionalInfo") or "")
        if "API_DIFF" not in pipeline_name or message not in seen_errors:
            error_lines.append(f"{message}\n{additional}")
            seen_errors.add(message)
        if "API_DIFF" in pipeline_name and api_result:
            # constructType describes the error site (the Spoon code element),
            # so the helper writes it on the error rather than on each change.
            # Reading it off the change never matched and always yielded the
            # literal "Construct" -- and since categoryTypes is empty for every
            # ADD, that fallback was the common path, not the rare one.
            construct_type = error.get("constructType") or "Construct"
            for change in error.get("apiChanges", []):
                categories = change.get("categoryTypes") or []
                change_type = _api_change_type(categories[0]) if categories else construct_type
                line = f"{change_type} {change.get('element', '')} has been {change.get('action', '')} in the new version of the dependency."
                if line not in seen_api:
                    api_lines.append(line)
                    seen_api.add(line)
    error_block = "with the following error information:\n" + "\n".join(error_lines)
    if "API_DIFF" in pipeline_name:
        error_block += (
            "\nThe error is caused by a change in the API of the dependency. The new library version includes these changes:\n"
            + "\n".join(api_lines)
        )

    prompt = (
        f"{header}\n\n{source_block}\n\n{error_block}\n\n"
        "Propose a patch that fixes the issue. Return only a complete and compilable class in a fenced code block.\n"
        "Do not omit unchanged code or use placeholders such as // ... (rest of the class remains unchanged).\n"
        "Do not change method signatures. You may add variables if useful.\n"
        "Remove @Override only when the method no longer overrides a method in the updated dependency.\n"
        "Update imports when required by the newer dependency version, and avoid unrelated changes.\n"
        "Return only the fixed class."
    )
    if "COT" in pipeline_name:
        prompt += (
            "\nBefore the patch, briefly plan the repair inside <repair_strategy> tags. "
            "Then return the complete fixed class in a fenced java code block."
        )
    return prompt


def _make_fix_you_prompt(source: str, errors: list[dict[str, Any]],
                         pipeline: dict[str, Any], file_name: str) -> str:
    error_text = "\n".join(
        f"{error.get('errorMessage', '')}\n{error.get('additionalInfo', '')}"
        for error in errors
    )
    return (
        f"Due to an update of Library {pipeline.get('libraryName')} from version "
        f"{pipeline.get('baseVersion')} to version {pipeline.get('newVersion')}, "
        f"the code in file {file_name} below is causing errors.\n\n"
        f"Here is the error message:\n{error_text}\n\n"
        "Update the provided code to fix this error. Focus only on updates that do not "
        "change the code's functionality and are related to the library version update.\n\n"
        "Reply in this format:\n"
        "1. The full updated code in a fenced java code block. Keep unchanged code and "
        "do not use placeholders.\n"
        "2. An explanation of the changes.\n\n"
        f"Provided code:\n```java\n{source}\n```\n\nYour response:"
    )


def _buggy_line_from_source(source: str, error: dict[str, Any]) -> str:
    try:
        return source.splitlines()[int(error["clientLinePosition"]) - 1].strip()
    except (IndexError, ValueError, KeyError):
        return ""


def subprocess_env() -> dict[str, str]:
    """Environment that can import update_workflow without installing it.

    Child processes run as `python -m update_workflow....`, which needs the
    package on the path. Prepending src/ makes that work from a plain
    checkout as well as from `pip install -e .`.
    """
    env = os.environ.copy()
    source_root = str(ROOT / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{source_root}{os.pathsep}{existing}" if existing else source_root
    return env


def _request_model(prompt_path: Path) -> str:
    _load_config()
    python_executable = os.getenv("PYTHON_EXECUTABLE", "python3")
    module = os.getenv("LLM_CLIENT_MODULE", "update_workflow.llm.client")
    process = _run(
        [python_executable, "-m", module, str(prompt_path)],
        cwd=ROOT,
        check=False,
        env=subprocess_env(),
    )
    if process.returncode != 0:
        raise RuntimeError(f"LLM call failed ({process.returncode}):\n{process.stdout}\n{process.stderr}")
    return process.stdout


def _extract_class(response: str, pipeline_name: str) -> str | None:
    matches = re.findall(r"```java(.*?)```", response, re.DOTALL)
    if not matches:
        return None
    if "BUGGY" in pipeline_name and "API_DIFF" in pipeline_name:
        return matches[-1].strip()
    return matches[0].strip()


def _repair_compilation(state: dict[str, Any]) -> tuple[str, str | None, str | None, str | None]:
    pipeline = dict(state["pipeline"])
    project = Path(pipeline["clientFolder"])
    log_path = Path(pipeline["logFilePath"])
    patch_folder = Path(state["patchFolder"])
    category = state["failureCategory"]
    previous_category = state.get("previousFailureCategory")
    prior_attempt = max(0, int(state.get("attemptNumber", 1)) - 1)

    if previous_category != category:
        previous_category = category
        _new_branch(project, f"repair_direct_compilation_failure_{prior_attempt}")
    _ensure_image(pipeline["dockerImage"])

    pipeline_name = os.getenv("PIPELINE", "BASELINE")
    api_result = _extract_spoon_japicmp(state) if "API_DIFF" in pipeline_name else None
    error_map = api_result.get("files", {}) if api_result else _parse_maven_errors(log_path)
    if not error_map:
        return "NOT_REPAIRED", previous_category, None, str(log_path)
    _store_errors(patch_folder, "prefix", error_map)

    changed = False
    for error_path, errors in error_map.items():
        if not errors:
            continue
        source_path = _source_file(project, error_path)
        if not source_path.is_file():
            raise FileNotFoundError(f"Could not find source file for Maven error {error_path}: {source_path}")
        if "API_DIFF" in pipeline_name and not any(error.get("apiChanges") for error in errors):
            return "NOT_APIDIFF", previous_category, None, str(log_path)

        original = source_path.read_text(encoding="utf-8", errors="replace")
        if pipeline_name == "FIX_YOU":
            prompt = _make_fix_you_prompt(original, errors, pipeline, source_path.name)
        else:
            prompt = _make_prompt(pipeline_name, original, errors, api_result)
        file_stem = source_path.name
        prompt_path = patch_folder / "prompts" / f"{file_stem}_prompt.txt"
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text(prompt, encoding="utf-8")
        response = _request_model(prompt_path)
        response_path = patch_folder / "responses" / f"{file_stem}_model_response.txt"
        response_path.parent.mkdir(parents=True, exist_ok=True)
        response_path.write_text(response, encoding="utf-8")
        updated_content = _extract_class(response, pipeline_name)
        if updated_content is None:
            return "ERROR_MODEL_RESPONSE", previous_category, None, str(log_path)
        (response_path.parent / f"{file_stem}_response.txt").write_text(updated_content, encoding="utf-8")

        updated_path = patch_folder / "updated" / file_stem
        original_path = patch_folder / "original" / file_stem
        updated_path.parent.mkdir(parents=True, exist_ok=True)
        original_path.parent.mkdir(parents=True, exist_ok=True)
        updated_path.write_text(updated_content, encoding="utf-8")
        original_path.write_text(original, encoding="utf-8")
        diff_path = patch_folder / "diffs" / f"{file_stem}_diff.txt"
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        diff = _run(["diff", "-w", "-t", str(original_path), str(updated_path)], check=False)
        diff_path.write_text(diff.stdout, encoding="utf-8")
        if diff.stdout:
            shutil.copyfile(updated_path, source_path)
            changed = True

    if not changed:
        return "NOT_REPAIRED", previous_category, None, str(log_path)

    _commit_changes(project, f"Direct compilation failure repair attempt {prior_attempt}")
    updated_image = _commit_project_to_image(pipeline["dockerImage"], project)
    pipeline["dockerImage"] = updated_image or pipeline["dockerImage"]
    new_log_path = patch_folder / "output.log"
    _reproduce(pipeline["dockerImage"], project, new_log_path, int(state.get("maxAttempts", 1)))
    pipeline["logFilePath"] = str(new_log_path)

    post_state = {**state, "pipeline": pipeline}
    if "API_DIFF" in pipeline_name:
        post_result = _extract_spoon_japicmp(post_state)
        post_errors = post_result.get("files", {})
    else:
        post_errors = _parse_maven_errors(new_log_path)
    _store_errors(patch_folder, "postfix", post_errors)
    return classify_log(new_log_path), category, pipeline["dockerImage"], str(new_log_path)


def _repair_java_version(state: dict[str, Any]) -> tuple[str, str | None, str | None, str | None]:
    pipeline = dict(state["pipeline"])
    project = Path(pipeline["clientFolder"])
    log_path = Path(pipeline["logFilePath"])
    previous = state.get("previousFailureCategory")
    _new_branch(project, "repair_java_version_incompatibility")
    match = JAVA_VERSION_RE.search(log_path.read_text(encoding="utf-8", errors="replace"))
    if not match:
        return "UNKNOWN_FAILURE", previous, pipeline["dockerImage"], pipeline["logFilePath"]
    mapped_java = JAVA_CLASS_VERSIONS.get(match.group(1), "Unknown version")
    # Patch before building the image, so the workflow changes are part of the
    # snapshot that gets rebuilt and graded. Applying them afterwards measured
    # the unpatched project and then recorded the patch as if it had been used.
    _update_workflow_java_versions(project, 17)
    image = _create_java_version_image(project, mapped_java)
    new_log_path = project.parent / "output.log"
    _reproduce(image, project, new_log_path, int(state.get("maxAttempts", 1)))
    pipeline["dockerImage"] = image
    pipeline["logFilePath"] = str(new_log_path)
    _commit_changes(project, "Java version incompatibility repair")
    return classify_log(new_log_path), "JAVA_VERSION_FAILURE", pipeline["dockerImage"], pipeline["logFilePath"]


def _update_workflow_java_versions(project: Path, new_version: int) -> None:
    patterns = [
        re.compile(r"(java:\s*\[)([^\]]*)(\])"),
        re.compile(r"(java_version:\s*\[)([^\]]*)(\])"),
        re.compile(r"(java-version:\s*\[)([^\]]*)(\])"),
        re.compile(r"(java-version:\s*)(['\"]?)(\d+)(['\"]?)"),
    ]
    for file_path in project.rglob("*"):
        if not file_path.is_file() or not file_path.name.endswith((".yml", ".yaml")):
            continue
        try:
            content = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        updated = content
        for pattern in patterns[:3]:
            def replace_list(match: re.Match[str]) -> str:
                values = [int(value) for value in re.findall(r"\d+", match.group(2))]
                kept = [value for value in values if value >= new_version]
                if not kept:
                    return match.group(0)
                quote = "'" if "'" in match.group(2) else ""
                joined = ", ".join(f"{quote}{value}{quote}" for value in kept)
                return f"{match.group(1)}{joined}{match.group(3)}"
            updated = pattern.sub(replace_list, updated)
        updated = patterns[3].sub(lambda match: f"{match.group(1)}{match.group(2)}{max(new_version, int(match.group(3)))}{match.group(4)}", updated)
        if updated != content:
            file_path.write_text(updated, encoding="utf-8")


def _replace_werror_java_version(project: Path) -> None:
    pom = project / "pom.xml"
    if not pom.is_file():
        return
    import xml.etree.ElementTree as ET

    backup = pom.with_name("pom_backup.xml")
    shutil.copyfile(pom, backup)
    tree = ET.parse(pom)
    root = tree.getroot()
    wanted = {
        "maven.compiler.source": "17",
        "maven.compiler.target": "17",
        "maven.compiler.failOnWarning": "false",
        "failOnWarning": "false",
    }
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag in wanted:
            element.text = wanted.pop(tag)
    tree.write(pom, encoding="utf-8", xml_declaration=True)


def _repair_werror(state: dict[str, Any]) -> tuple[str, str | None, str | None, str | None]:
    pipeline = dict(state["pipeline"])
    project = Path(pipeline["clientFolder"])
    log_path = Path(pipeline["logFilePath"])
    previous = state.get("previousFailureCategory")
    if previous != "WERROR_FAILURE":
        _new_branch(project, "repair_werror")
    _ensure_image(pipeline["dockerImage"])
    log_content = log_path.read_text(encoding="utf-8", errors="replace")
    if "system modules path not set in conjunction with -source 11" in log_content:
        _replace_werror_java_version(project)
    new_log_path = log_path.parent / "output.log"
    _reproduce(pipeline["dockerImage"], project, new_log_path, int(state.get("maxAttempts", 1)))
    _commit_changes(project, "Werror incompatibility repair")
    pipeline["logFilePath"] = str(new_log_path)
    return classify_log(new_log_path), "WERROR_FAILURE", pipeline["dockerImage"], pipeline["logFilePath"]


def repair_attempt(state: dict[str, Any]) -> dict[str, Any]:
    _load_config()
    project = Path(state["pipeline"]["clientFolder"])
    _ensure_git_repository(project)
    category = state["failureCategory"]
    if category == "JAVA_VERSION_FAILURE":
        next_category, previous, image, log_path = _repair_java_version(state)
        pipeline = dict(state["pipeline"], dockerImage=image, logFilePath=log_path)
    elif category == "WERROR_FAILURE":
        next_category, previous, image, log_path = _repair_werror(state)
        pipeline = dict(state["pipeline"], dockerImage=image, logFilePath=log_path)
    elif category == "COMPILATION_FAILURE":
        next_category, previous, image, log_path = _repair_compilation(state)
        pipeline = dict(state["pipeline"])
        if image:
            pipeline["dockerImage"] = image
        if log_path:
            pipeline["logFilePath"] = log_path
    else:
        next_category, previous = category, state.get("previousFailureCategory")
        pipeline = dict(state["pipeline"])
    return {
        "failureCategory": next_category,
        "previousFailureCategory": previous,
        "pipeline": pipeline,
    }

