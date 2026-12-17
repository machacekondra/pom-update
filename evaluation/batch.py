"""Batch entrypoint for the repair workflow: the evaluation harness.

Reads benchmark records, prepares local project snapshots from their Docker
images, runs case graphs in parallel, persists results, and removes the
original images after completion.

This is not part of the installed package. It depends on `update_workflow`;
nothing in `update_workflow` depends on it. Run it from the repository root:

    python -m evaluation.batch
    python -m evaluation.report
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from time import monotonic
from typing import Any

from dotenv import load_dotenv

from update_workflow.config import subprocess_env
from update_workflow.docker import case_id as docker_case_id, remove_case_images


#: Repository root. The evaluation harness lives beside the package it
#: evaluates rather than inside it, so this is one level up, not three.
ROOT = Path(__file__).resolve().parents[1]
RESULT_PREFIX = "UPDATE_WORKFLOW_GRAPH_RESULT="
LOG = logging.getLogger("update-workflow.batch")
RESULT_LOCK = threading.Lock()

#: Categories that mean the run never got a verdict out of the model: the
#: attempt died on infrastructure -- a rate limit, a timeout, a Docker
#: hiccup -- rather than on the repair being beyond it.
#:
#: These must not land in the results file. A completed case is never
#: re-run (see `select_cases`), so recording one would freeze
#: a transient failure into the record as "the model could not fix this",
#: and no amount of re-running would revisit it. They go to a separate
#: incomplete file instead: visible to the operator, invisible to selection,
#: and picked up again by the next run.
INCONCLUSIVE_CATEGORIES = {"REPAIR_ERROR"}
BENCHMARK_CATEGORIES = ("COMPILATION_FAILURE", "TEST_FAILURE")


def _load_environment() -> None:
    load_dotenv(ROOT / ".env", override=False)
    os.environ.setdefault("UPDATE_WORKFLOW_JAVA_CLASSPATH", "target/SpoonJapicmpHelper.jar")


def _child_env() -> dict[str, str]:
    """Environment a case-runner child can import both halves from.

    `subprocess_env` puts the package's `src/` on the path. The runner also
    has to import `evaluation` itself, which lives at the repository root
    and is deliberately not installed.
    """
    env = subprocess_env()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{existing}" if existing else str(ROOT)
    return env


def _path_setting(name: str, default: str) -> Path:
    value = Path(os.getenv(name, default)).expanduser()
    return value if value.is_absolute() else ROOT / value


def _boolean_setting(name: str, default: bool) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


def _command(command: list[str], *, check: bool = True,
             cwd: Path | None = None,
             env: dict[str, str] | None = None,
             stream_stderr: bool = False) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=None if stream_stderr else subprocess.PIPE,
        check=False,
        # Without a ceiling a wedged case graph blocks its worker forever.
        timeout=int(os.getenv("COMMAND_TIMEOUT", "3600")),
    )
    if check and process.returncode != 0:
        raise RuntimeError(
            f"Command failed ({process.returncode}): {shlex.join(command)}\n"
            f"{process.stdout}\n{process.stderr or ''}"
        )
    return process


def _docker(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _command(["docker", *command], check=check)


def _image_from_command(command: str | None) -> str:
    """Keep the benchmark's historical ``docker run <image>`` conversion."""
    if not command:
        raise ValueError("A Docker reproduction command is missing")
    return command.replace("docker run ", "", 1).strip()


def _delete_image(image: str | None) -> None:
    if not image:
        return
    if _docker(["image", "inspect", image], check=False).returncode == 0:
        removed = _docker(["image", "rm", "--force", image], check=False)
        if removed.returncode != 0:
            LOG.warning("Could not remove Docker image %s: %s", image, removed.stderr.strip())
    else:
        LOG.info("Docker image %s is not present; skipping cleanup", image)


def _container_for_image(image: str, case_id: str) -> str:
    if _docker(["image", "inspect", image], check=False).returncode != 0:
        LOG.info("[%s] Pulling Docker image %s", case_id, image)
        _docker(["pull", image])
    container = _docker([
        "create", "--entrypoint", "/bin/sh", image, "-c", "sleep infinity",
    ]).stdout.strip()
    if not container:
        raise RuntimeError(f"Could not create a container from image {image}")
    try:
        _docker(["start", container])
    except Exception:
        _docker(["rm", "--force", container], check=False)
        raise
    return container


def _find_dependency_jar(container: str, jar_name: str) -> str:
    result = _docker([
        "exec", container, "find", "/root/.m2/", "-type", "f", "-name", jar_name,
    ], check=False)
    paths = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode != 0 or not paths:
        raise FileNotFoundError(f"Could not find {jar_name} under /root/.m2 in container {container}")
    if len(paths) > 1:
        LOG.warning("Found multiple copies of %s in the image; using %s", jar_name, paths[0])
    return paths[0]


def _copy_jar_from_container(container: str, jar_name: str, target_folder: Path) -> None:
    target = target_folder / jar_name
    if target.exists():
        return
    jar_path = _find_dependency_jar(container, jar_name)
    _docker(["cp", f"{container}:{jar_path}", str(target)])


def _copy_project_from_container(container: str, project_path: str, target_folder: Path) -> None:
    source_path = Path(project_path)
    relative_path = Path(*source_path.parts[1:]) if source_path.is_absolute() else source_path
    if not relative_path.parts:
        raise ValueError(f"Invalid project path inside Docker image: {project_path!r}")
    target = target_folder / relative_path
    target.mkdir(parents=True, exist_ok=True)
    docker_source = "/" + relative_path.as_posix().strip("/")
    _docker(["cp", f"{container}:{docker_source}/.", str(target)])


def _prepare_case_files(update: dict[str, Any], case_folder: Path) -> None:
    case_id = str(update["breakingCommit"])[:12]
    dependency = update["updatedDependency"]
    artifact = dependency["dependencyArtifactID"]
    old_jar = f"{artifact}-{dependency['previousVersion']}.jar"
    new_jar = f"{artifact}-{dependency['newVersion']}.jar"

    # The previous version's jar, for the API diff. Staged for every case
    # now that the diff is used whenever it can be produced rather than only
    # under an *_API_DIFF pipeline. Best effort: a case whose pre-commit
    # image will not come down still runs, on the plain prompt.
    try:
        LOG.info("[%s] Staging previous dependency JAR %s", case_id, old_jar)
        old_image = _image_from_command(update.get("preCommitReproductionCommand"))
        old_container = _container_for_image(old_image, case_id)
        try:
            _copy_jar_from_container(old_container, old_jar, case_folder)
        finally:
            _docker(["rm", "--force", old_container], check=False)
    except Exception as error:  # noqa: BLE001 - no old jar means no API diff
        LOG.warning("[%s] API diff unavailable because %s could not be staged (%s)",
                    case_id, old_jar, error)

    LOG.info("[%s] Copying project snapshot and updated JAR %s", case_id, new_jar)
    breaking_image = _image_from_command(update.get("breakingUpdateReproductionCommand"))
    new_container = _container_for_image(breaking_image, case_id)
    try:
        _copy_project_from_container(new_container, str(update["project"]), case_folder)
        _copy_jar_from_container(new_container, new_jar, case_folder)
    finally:
        _docker(["rm", "--force", new_container], check=False)


def _load_exclusion_list(path: Path) -> set[str]:
    if not path.is_file():
        if str(path):
            LOG.warning("Filter list does not exist: %s", path)
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _load_benchmark(directory: Path) -> list[dict[str, Any]]:
    if not directory.is_dir():
        raise FileNotFoundError(f"Benchmark directory does not exist: {directory}")
    records: list[dict[str, Any]] = []
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix.lower() != ".json":
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("failureCategory") in BENCHMARK_CATEGORIES:
                records.append(record)
        except (OSError, json.JSONDecodeError, AttributeError) as error:
            LOG.warning("Skipping invalid benchmark record %s: %s", path, error)
    return records


def _load_results(path: Path) -> dict[str, Any]:
    if not path.is_file() or not path.stat().st_size:
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Results file must contain a JSON object: {path}")
    return loaded


def _save_results(path: Path, results: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as output:
            temporary = output.name
            json.dump(results, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _reset_outputs(restart: bool, specific_files: list[str], projects_path: Path,
                   output_path: Path, *record_paths: Path) -> None:
    if not restart:
        return
    if specific_files:
        for record_path in record_paths:
            records = _load_results(record_path)
            changed = False
            for commit in specific_files:
                if commit in records:
                    del records[commit]
                    changed = True
            if changed:
                _save_results(record_path, records)
        for commit in specific_files:
            _remove_path(projects_path / commit)
            _remove_path(output_path / commit)
    else:
        _remove_path(projects_path)
        _remove_path(output_path)


def _run_graph(request: dict[str, Any], case_runner_module: str,
               python_executable: str) -> dict[str, Any]:
    case_id = str(request["breakingUpdate"]["breakingCommit"])[:12]
    request_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", prefix="update-workflow-case-", delete=False,
        ) as request_file:
            request_path = Path(request_file.name)
            json.dump(request, request_file)
        process = _command(
            [python_executable, "-m", case_runner_module, str(request_path)],
            cwd=ROOT,
            check=False,
            env=_child_env(),
            # The worker logs to stderr. Inherit it for live progress while
            # capturing stdout for the result protocol.
            stream_stderr=True,
        )
        stdout = process.stdout.splitlines()
        diagnostics = [line for line in stdout if not line.startswith(RESULT_PREFIX)]
        result_line = next((line for line in reversed(stdout) if line.startswith(RESULT_PREFIX)), None)
        if process.returncode != 0 or result_line is None:
            error = (f"LangGraph exited with code {process.returncode}" if process.returncode
                     else "LangGraph returned no result")
            raise RuntimeError("\n".join([error, *diagnostics]))
        for line in diagnostics:
            LOG.info("[%s] [LangGraph] %s", case_id, line)
        return json.loads(result_line[len(RESULT_PREFIX):])
    finally:
        if request_path:
            request_path.unlink(missing_ok=True)


def _read_stage_files(output_folder: Path, stage: str) -> list[str]:
    path = output_folder / "files" / f"{stage}_Files.txt"
    if not path.is_file():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def _read_stage_errors(output_folder: Path, stage: str) -> dict[str, list[str]]:
    folder = output_folder / "errors" / stage
    if not folder.is_dir():
        return {}
    return {
        path.name: path.read_text(encoding="utf-8").splitlines()
        for path in folder.iterdir()
        if path.is_file()
    }


def _error_line(error: str) -> tuple[int, str]:
    line, separator, message = error.partition(":")
    if not separator:
        raise ValueError(f"Stored error has no line separator: {error!r}")
    return int(line), message


def _error_metrics(prefix: dict[str, list[str]], postfix: dict[str, list[str]]) -> tuple[int, int, int]:
    fixed = 0
    unfixed = 0
    new = 0
    for file_name, prefix_lines in prefix.items():
        remaining_postfix = list(postfix.get(file_name, []))
        for prefix_error in sorted(prefix_lines, key=lambda item: _error_line(item)[0]):
            prefix_line, prefix_message = _error_line(prefix_error)
            match_index = next((
                index for index, postfix_error in enumerate(remaining_postfix)
                if abs(prefix_line - _error_line(postfix_error)[0]) <= 3
                and prefix_message == _error_line(postfix_error)[1]
            ), None)
            if match_index is None:
                fixed += 1
            else:
                unfixed += 1
                remaining_postfix.pop(match_index)

    for file_name, postfix_lines in postfix.items():
        remaining_prefix = list(prefix.get(file_name, []))
        if not remaining_prefix:
            new += len(postfix_lines)
            continue
        for postfix_error in sorted(postfix_lines, key=lambda item: _error_line(item)[0]):
            postfix_line, postfix_message = _error_line(postfix_error)
            match_index = next((
                index for index, prefix_error in enumerate(remaining_prefix)
                if abs(postfix_line - _error_line(prefix_error)[0]) <= 3
                and postfix_message == _error_line(prefix_error)[1]
            ), None)
            if match_index is None:
                new += 1
            else:
                remaining_prefix.pop(match_index)
    return fixed, unfixed, new


def _enrich_result_metrics(result: dict[str, Any]) -> None:
    for attempt in result.get("attempts", []):
        output_folder = Path(attempt.get("outputFolder", ""))
        prefix_files = _read_stage_files(output_folder, "prefix")
        postfix_files = _read_stage_files(output_folder, "postfix")
        prefix_errors = _read_stage_errors(output_folder, "prefix")
        postfix_errors = _read_stage_errors(output_folder, "postfix")
        fixed_errors, unfixed_errors, new_errors = _error_metrics(prefix_errors, postfix_errors)
        attempt.update({
            "prefixFiles": len(prefix_files),
            "postfixFiles": len(postfix_files),
            "fixedFiles": sum(file_name not in postfix_files for file_name in prefix_files),
            "unfixedFiles": sum(file_name in postfix_files for file_name in prefix_files),
            "newFiles": sum(file_name not in prefix_files for file_name in postfix_files),
            "prefixErrors": sum(len(messages) for messages in prefix_errors.values()),
            "postfixErrors": sum(len(messages) for messages in postfix_errors.values()),
            "fixedErrors": fixed_errors,
            "unfixedErrors": unfixed_errors,
            "newErrors": new_errors,
        })


def _case_request(update: dict[str, Any], projects_path: Path,
                  output_path: Path, max_attempts: int) -> tuple[dict[str, Any], Path]:
    commit = str(update["breakingCommit"])
    case_folder = projects_path / commit
    case_folder.mkdir(parents=True, exist_ok=True)

    if not any(case_folder.iterdir()):
        _prepare_case_files(update, case_folder)
    else:
        LOG.info("[%s] Reusing project snapshot at %s", commit[:12], case_folder)

    project_name = Path(str(update["project"]))
    project = project_name if project_name.is_absolute() else case_folder / project_name
    project = project.resolve()
    if not project.is_dir():
        raise FileNotFoundError(f"Project snapshot was not found: {project}")

    pipeline = {
        "dockerImage": _image_from_command(update.get("breakingUpdateReproductionCommand")),
        "clientFolder": str(project),
        "logFilePath": str(project / f"{commit}.log"),
        "branch": None,
        "m2FolderPath": str(case_folder / "m2"),
        "outPutPatchFolder": str(output_path),
        "libraryName": update["updatedDependency"]["dependencyGroupID"],
        "baseVersion": update["updatedDependency"]["previousVersion"],
        "newVersion": update["updatedDependency"]["newVersion"],
    }
    request = {
        "pipeline": pipeline,
        "breakingUpdate": update,
        "maxAttempts": max_attempts,
    }
    return request, project


def select_cases(updates: list[dict[str, Any]], *, completed: set[str],
                 excluded: set[str], api_diff_commits: set[str],
                 requested: set[str]) -> list[dict[str, Any]]:
    """The records a run will actually process.

    A record is selected when it has a commit nothing has seen yet, is not
    manually excluded, has not already produced a result, and is asked for --
    by `SPECIFIC_FILE` if that is set, otherwise by being listed in
    `APIDIFF_FILE`.

    Note the shape of that last rule: with **both** lists empty nothing is
    selected and the run is a no-op. `completed` deliberately comes from the
    results file alone, so cases parked in the incomplete file are offered
    again.
    """
    selected: list[dict[str, Any]] = []
    seen_commits: set[str] = set()
    for update in updates:
        commit = str(update.get("breakingCommit", ""))
        if not commit or commit in seen_commits:
            continue
        if commit in excluded or commit in completed:
            continue
        if requested and commit not in requested:
            continue
        if not requested and commit not in api_diff_commits:
            continue
        selected.append(update)
        seen_commits.add(commit)
    return selected


def _remove_case_images(request: dict[str, Any]) -> None:
    """Delete the images this case committed, from the path that labelled them.

    Best effort on purpose: this runs after the verdict has been written, so
    a housekeeping problem must not turn a finished case into a failed one.
    """
    try:
        project = (request.get("pipeline") or {}).get("clientFolder")
        if project:
            remove_case_images(docker_case_id(Path(project)))
    except OSError as error:
        LOG.warning("Could not remove the case's intermediate images: %s", error)


def _inconclusive_attempts(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        attempt for attempt in result.get("attempts", [])
        if attempt.get("failureCategory") in INCONCLUSIVE_CATEGORIES
    ]


def _process_case(update: dict[str, Any], *, projects_path: Path, output_path: Path,
                  results_path: Path, incomplete_path: Path, max_attempts: int,
                  case_runner_module: str, python_executable: str,
                  results: dict[str, Any], incomplete: dict[str, Any]) -> bool:
    commit = str(update["breakingCommit"])
    case_id = commit[:12]
    started = monotonic()
    try:
        LOG.info("[%s] Starting case for %s (commit %s)",
                 case_id, update.get("project", "unknown project"), commit)
        request, _ = _case_request(update, projects_path, output_path, max_attempts)
        LOG.info("[%s] Running repair graph with up to %d attempts", case_id, max_attempts)
        graph_result = _run_graph(request, case_runner_module, python_executable)
        result = graph_result["result"]
        _enrich_result_metrics(result)
        result["breakingCommit"] = commit

        errored = _inconclusive_attempts(result)
        if errored:
            LOG.warning(
                "[%s] Case incomplete after %.1fs. The next run will retry it (%s)",
                case_id, monotonic() - started,
                "; ".join(attempt.get("error", "unknown error") for attempt in errored),
            )
            with RESULT_LOCK:
                incomplete[commit] = result
                _save_results(incomplete_path, incomplete)
            # The *reproduction* images stay: `projects/<commit>/` is already
            # populated, so a retry skips preparation but still needs the
            # image to rebuild in. The images this attempt committed are not
            # part of that -- a retry starts from the reproduction image
            # again -- so leaving them behind only leaks them for good.
            _remove_case_images(request)
            return False

        with RESULT_LOCK:
            results[commit] = result
            # A case that failed on infrastructure before and has now produced
            # a real verdict is no longer incomplete.
            if incomplete.pop(commit, None) is not None:
                _save_results(incomplete_path, incomplete)
            _save_results(results_path, results)
        # The case's own committed images first. Each rebuild commits one on
        # top of the last, so the reproduction image below has dependent
        # children until these are gone -- and deleting it merely warned.
        _remove_case_images(request)
        _delete_image(_image_from_command(update.get("breakingUpdateReproductionCommand")))
        _delete_image(_image_from_command(update.get("preCommitReproductionCommand")))
        attempts = result.get("attempts", [])
        original = result.get("originalFailureCategory")
        final = attempts[-1].get("failureCategory") if attempts else original
        LOG.info("[%s] Finished in %.1fs after %d attempt(s) (%s -> %s)",
                 case_id, monotonic() - started, len(attempts), original, final)
        return True
    except Exception:
        LOG.exception("[%s] Case failed after %.1fs", case_id, monotonic() - started)
        return False


def main() -> int:
    _load_environment()
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    started = monotonic()

    benchmark_path = _path_setting("BENCHMARK_PATH", "evaluation/benchmark")
    projects_path = _path_setting("PROJECTS_PATH", "projects")
    output_base = _path_setting("OUTPUT_PATH", "output")
    model_name = os.getenv("LLM", "gpt-6-luna")
    safe_model_name = model_name.replace("/", "-")
    output_path = output_base / safe_model_name
    results_path = output_path / f"result_repair_{safe_model_name}.json"
    incomplete_path = output_path / f"incomplete_{safe_model_name}.json"
    java_exclusions_path = _path_setting(
        "JAVA_VERSION_INCOMPATIBILITY_FILE", "evaluation/data/java_version_incompatibility.txt"
    )
    api_diff_value = os.getenv("APIDIFF_FILE", "")
    api_diff_path = _path_setting("APIDIFF_FILE", api_diff_value) if api_diff_value else None
    # Default off: RESTART wipes the projects and output trees, including
    # accumulated results. Opt in rather than lose a batch run by omission.
    restart = _boolean_setting("RESTART", False)
    specific_files = [
        item.strip() for item in os.getenv("SPECIFIC_FILE", "").split(",") if item.strip()
    ]
    max_attempts = int(os.getenv("MAX_ATTEMPT", "3"))
    worker_count = max(1, int(os.getenv("BATCH_WORKERS", "4")))
    python_executable = os.getenv("PYTHON_EXECUTABLE") or sys.executable
    case_runner_module = os.getenv("CASE_RUNNER_MODULE", "evaluation.case_runner")

    _reset_outputs(restart, specific_files, projects_path, output_path,
                   results_path, incomplete_path)
    projects_path.mkdir(parents=True, exist_ok=True)
    output_path.mkdir(parents=True, exist_ok=True)
    results = _load_results(results_path)
    incomplete = _load_results(incomplete_path)
    _save_results(results_path, results)

    LOG.info("Loading benchmark records from %s", benchmark_path)
    updates = _load_benchmark(benchmark_path)
    java_exclusions = _load_exclusion_list(java_exclusions_path)
    api_diff_commits = _load_exclusion_list(api_diff_path) if api_diff_path else set()
    requested = set(specific_files)

    selected = select_cases(
        updates,
        completed=set(results),
        excluded=java_exclusions,
        api_diff_commits=api_diff_commits,
        requested=requested,
    )

    selection_source = "SPECIFIC_FILE" if requested else "APIDIFF_FILE"
    LOG.info(
        "Selected %d of %d compilation and test failure records using %s (%d entries, "
        "%d previous results, %d Java exclusions)",
        len(selected), len(updates), selection_source, len(requested or api_diff_commits),
        len(results), len(java_exclusions),
    )
    LOG.info("Starting LangGraph batch with model=%s, workers=%d, max_attempts=%d",
             model_name, worker_count, max_attempts)
    # Printed because the model name picks the output tree. A typo in LLM is
    # not an error -- it just quietly starts a second, empty results file
    # somewhere alongside the one you meant to add to.
    LOG.info("Writing results to %s", results_path)
    if incomplete:
        LOG.info(
            "%d case(s) previously ended without a verdict and will be retried: %s",
            len(incomplete), incomplete_path,
        )
    if not selected:
        LOG.info("No eligible benchmark cases found")
        if not requested and not api_diff_commits:
            LOG.info("Set SPECIFIC_FILE or provide a case list in APIDIFF_FILE to select cases")
        _save_results(results_path, results)
        return 0

    completed = 0
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="update-workflow-case") as executor:
        futures = {
            executor.submit(
                _process_case,
                update,
                projects_path=projects_path,
                output_path=output_path,
                results_path=results_path,
                incomplete_path=incomplete_path,
                max_attempts=max_attempts,
                case_runner_module=case_runner_module,
                python_executable=python_executable,
                results=results,
                incomplete=incomplete,
            ): update["breakingCommit"]
            for update in selected
        }
        for finished, future in enumerate(as_completed(futures), start=1):
            if future.result():
                completed += 1
            LOG.info("Batch progress: %d/%d cases processed, %d completed",
                     finished, len(selected), completed)

    LOG.info("Finished batch in %.1fs: %d/%d cases completed",
             monotonic() - started, completed, len(selected))
    if incomplete:
        LOG.warning(
            "%d case(s) ended without a verdict and were not recorded as results. "
            "Re-run to retry them; see %s",
            len(incomplete), incomplete_path,
        )
    return 0 if completed == len(selected) else 1


if __name__ == "__main__":
    raise SystemExit(main())
