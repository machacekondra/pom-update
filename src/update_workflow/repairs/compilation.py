"""Compilation-failure repair: prompt a model, apply the patch, rebuild."""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from time import monotonic
from typing import Any

from ..builders import builder_for
from ..git import commit_changes, new_branch, revert_to_parent
from ..llm.invoke import request_model
from ..maven import classify_log, parse_maven_errors, source_file
from ..patches import artifact_stem, store_errors
from ..process import run
from ..edits import apply_to_files, looks_elided, parse_edits, rejection_reasons
from ..prompts import (
    PromptContext, SourceFile, api_change_lines, build_prompt, extract_class,
    repair_note, retry_prompt,
)
from ..spoon import extract_spoon_japicmp
from ._alignment import repair_local_alignment
from ._common import prepare, reject_model_response


LOG = logging.getLogger("update_workflow.repairs.compilation")
MAX_LOGGED_API_FINDINGS = 10
MAX_LOGGED_MISSING_SOURCES = 10

#: What one repair prompt may carry. The failing set goes to the model in a
#: single call, so without a ceiling a wide breakage becomes one request too
#: large to serve and too expensive to have sent.
MAX_PROMPT_FILES = 12
MAX_PROMPT_SOURCE_CHARS = 240_000


def _api_analysis(state: dict[str, Any], stage: str) -> dict[str, Any] | None:
    """The Spoon/japicmp analysis, or None if it could not be produced.

    Best effort, not opt-in. It used to run only under an `*_API_DIFF`
    pipeline, and then a file japicmp had nothing to say about returned the
    terminal category `NOT_APIDIFF` and killed the case -- sensible when the
    point was to score only the cases the diff explains, wrong for a tool
    that is meant to repair the build. Now the extra information is used when
    it is there and the plain prompt is used when it is not.
    """
    LOG.info("Analyzing Maven errors with Spoon and japicmp (%s)", stage)
    started = monotonic()
    try:
        result = extract_spoon_japicmp(state)
    except Exception as error:  # noqa: BLE001 - any failure means "no diff"
        LOG.info("Continuing without the API diff: %s", error)
        LOG.debug("API diff traceback", exc_info=True)
        return None
    if LOG.isEnabledFor(logging.INFO):
        project = Path(state["pipeline"]["clientFolder"])
        _log_api_findings(result or {}, project, monotonic() - started)
    return result or None


#: Extra round trips allowed when the model's edits will not apply. An
#: unmatched SEARCH section is a detectable failure, so it is worth asking
#: again -- but each ask is another paid call, so not many.
MAX_EDIT_RETRIES = 1


def _ask(prompt: str, patch_folder: Path, stem: str) -> str:
    prompt_path = patch_folder / "prompts" / f"{stem}_prompt.txt"
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(prompt, encoding="utf-8")
    response = request_model(prompt_path)
    response_path = patch_folder / "responses" / f"{stem}_model_response.txt"
    response_path.parent.mkdir(parents=True, exist_ok=True)
    response_path.write_text(response, encoding="utf-8")
    return response


#: The most caller-map lines to put in the prompt for any one file. The
#: helper already caps what it returns; this is the prompt's own budget, and
#: a widely used class is exactly the case where the list is long and the
#: first few lines already make the point.
MAX_USED_BY_LINES = 25


def _error_count(errors: dict[str, list[dict[str, Any]]]) -> int:
    return sum(len(entries) for entries in errors.values())


@dataclass(frozen=True)
class _Failing(SourceFile):
    """A failing file, plus where it really lives on disk."""

    absolute: str = ""


def _used_by(references: list[dict[str, Any]], project: Path) -> tuple[str, ...]:
    """The caller map for one file, as lines for the prompt.

    The helper reports absolute paths; the prompt shows every other path
    relative to the project, so these are made to match.
    """
    lines: list[str] = []
    for reference in references[:MAX_USED_BY_LINES]:
        where = str(reference.get("file") or "")
        try:
            where = Path(where).resolve().relative_to(project.resolve()).as_posix()
        except (ValueError, OSError):
            where = Path(where).name
        relation = reference.get("relation") or "uses"
        lines.append(f"{where}: {reference.get('member', '')} {relation} it")
    return tuple(lines)


def _log_api_findings(result: dict[str, Any], project: Path, elapsed: float) -> None:
    files = result.get("files") or {}
    references = result.get("references") or {}
    changes = api_change_lines([error for entries in files.values() for error in entries])
    reference_count = sum(len(callers) for callers in references.values())
    LOG.info(
        "Spoon/japicmp finished in %.1fs with %d file(s), %d matched API change(s), "
        "and %d caller reference(s)",
        elapsed, len(files), len(changes), reference_count,
    )
    for change in changes[:MAX_LOGGED_API_FINDINGS]:
        LOG.info("japicmp finding: %s", change)
    callers = (
        (Path(path).name, line)
        for path, entries in references.items()
        for line in _used_by(entries, project)
    )
    for filename, caller in islice(callers, MAX_LOGGED_API_FINDINGS):
        LOG.info("Spoon caller for %s: %s", filename, caller)
    if max(len(changes), reference_count) > MAX_LOGGED_API_FINDINGS:
        LOG.info("Showing up to %d findings of each kind. Set LOG_LEVEL=DEBUG for the full result.",
                 MAX_LOGGED_API_FINDINGS)


def _failing_files(project: Path, error_map: dict[str, list[dict[str, Any]]],
                   references: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, _Failing]:
    """The files Maven complained about, keyed by the path it used.

    The Maven path is the key throughout -- it is what the patch artifacts
    and the harness's error metrics are already keyed on -- while `absolute`
    is where the bytes are. `references` is the helper's caller map, keyed
    the same way.
    """
    references = references or {}
    failing: dict[str, _Failing] = {}
    missing: list[str] = []
    for error_path, errors in error_map.items():
        if not errors:
            continue
        source_path = source_file(project, error_path)
        if not source_path.is_file():
            # One path we cannot place must not discard the files we can.
            # Raising here turned a single unresolvable entry -- a generated
            # source, a path logged from a container layout we do not
            # recognise -- into REPAIR_ERROR, which is terminal, and threw
            # away the rest of the failing set along with the attempt budget.
            missing.append(error_path)
            continue
        try:
            relative = source_path.resolve().relative_to(project.resolve()).as_posix()
        except ValueError:
            relative = source_path.name
        failing[error_path] = _Failing(
            path=relative,
            source=source_path.read_text(encoding="utf-8", errors="replace"),
            errors=errors,
            used_by=_used_by(references.get(error_path) or [], project),
            absolute=str(source_path),
        )
    if missing:
        LOG.warning("No source file in the project for %d Maven error path(s): %s",
                    len(missing), ", ".join(missing[:MAX_LOGGED_MISSING_SOURCES]))
    return failing


def _within_budget(failing: dict[str, _Failing]) -> tuple[dict[str, _Failing], tuple[str, ...]]:
    """Split the failing set into what one prompt can carry and what it cannot.

    A breaking update can put dozens of files in the error log, and every
    one of them went into a single call in full -- a request large enough to
    exceed the context window, and billed for whether or not it came back.
    """
    kept: dict[str, _Failing] = {}
    omitted: list[str] = []
    remaining = MAX_PROMPT_SOURCE_CHARS
    for key, item in failing.items():
        # Always keep the first file: one class over the whole budget is
        # still the only thing worth asking about.
        if not kept or (len(kept) < MAX_PROMPT_FILES and len(item.source) <= remaining):
            kept[key] = item
            remaining -= len(item.source)
        else:
            omitted.append(item.path)
    if omitted:
        LOG.info("Offering %d of %d failing file(s) in this prompt; %d did not fit",
                 len(kept), len(failing), len(omitted))
    return kept, tuple(omitted)


def _resolver(offered: dict[str, _Failing]):
    """Map a path the model wrote back onto one of the files we gave it.

    Only those files. A model asked to repair three classes must not be able
    to name a fourth and have us write to it -- a path it invents, or one
    that climbs out of the project entirely.
    """
    by_relative = {item.path: key for key, item in offered.items()}
    by_name = {}
    for key, item in offered.items():
        by_name.setdefault(Path(item.path).name, []).append(key)

    def resolve(written: str) -> str | None:
        cleaned = written.strip().strip("`").replace("\\", "/").lstrip("/")
        if cleaned in by_relative:
            return by_relative[cleaned]
        # A model often shortens or lengthens the path it was shown; accept a
        # suffix match, and a bare file name when it is unambiguous.
        matches = [key for relative, key in by_relative.items()
                   if relative.endswith(cleaned) or cleaned.endswith(relative)]
        if len(matches) == 1:
            return matches[0]
        candidates = by_name.get(Path(cleaned).name, [])
        return candidates[0] if len(candidates) == 1 else None

    return resolve


def _edited_sources(offered: dict[str, _Failing], prompt: str,
                    patch_folder: Path) -> tuple[dict[str, str], str | None]:
    """Return changed files and the model note, or an empty dict and a rejection reason.

    Search/replace first. A model that answers with a whole class anyway is
    still accepted when exactly one file was in play -- unless it elided the
    middle, which is the failure the edit format exists to prevent and which
    must not be written to disk.
    """
    sources = {key: item.source for key, item in offered.items()}
    resolve = _resolver(offered)
    prompt_so_far, stem = prompt, "repair"
    # Edits that landed in an earlier round, carried across the retry. The
    # retry only shows the model the blocks that failed and asks for those
    # again, so a round's successes used to be dropped on the floor: the
    # interface got fixed in round one, the implementor in round two, and
    # the rebuild compiled a tree holding only the implementor's half.
    applied: dict[str, str] = {}

    def outcome(reason: str, note: str | None = None) -> tuple[dict[str, str], str | None]:
        net = {key: text for key, text in applied.items() if text != offered[key].source}
        return (net, note) if net else ({}, reason)

    for attempt in range(MAX_EDIT_RETRIES + 1):
        response = _ask(prompt_so_far, patch_folder, stem)
        edits = parse_edits(response)

        if not edits:
            if len(offered) != 1:
                LOG.warning("No edits in the reply for %d files", len(offered))
                return outcome("The reply contained no search/replace edits for the offered files.")
            only = next(iter(offered))
            whole = extract_class(response)
            if whole is None:
                LOG.warning("No edits and no class in the reply for %s", only)
                return outcome(f"The reply contained no search/replace edits or complete Java class for {only}.")
            if looks_elided(whole):
                # Writing this would truncate the file and the build would
                # fail -- recorded as a repair the model could not make,
                # when in fact we corrupted the source ourselves.
                LOG.warning("Discarding an elided whole-file reply for %s", only)
                return outcome(f"The replacement for {only} omitted part of the Java source.")
            # A whole class is the model's complete intent for the only file
            # in play, so it supersedes anything applied to it earlier.
            # Returned directly rather than through outcome(): a reply
            # identical to the source is "nothing repaired", which the diff
            # downstream reports, not a reply we are rejecting.
            return {only: whole}, repair_note(response)

        changed, rejected = apply_to_files(sources, edits, resolve)
        sources.update(changed)
        applied.update(changed)
        if not rejected:
            return outcome("The edits produced no source changes.", repair_note(response))
        if attempt == MAX_EDIT_RETRIES:
            # Some edits applied. Keep them: a partially applied patch set
            # still has to compile, and the rebuild is what decides that.
            LOG.warning("%d of %d edits would not apply; keeping the rest",
                        len(rejected), len(edits))
            return outcome(rejection_reasons(rejected))
        LOG.info("Retrying: %d of %d edit(s) did not match", len(rejected), len(edits))
        prompt_so_far = retry_prompt(prompt_so_far, rejected)
        stem = f"repair_retry{attempt + 1}"
    return outcome("No applicable source edits were returned.")


def repair_compilation(state: dict[str, Any]) -> dict[str, Any]:
    """Ask the model for a patch, apply it, and rebuild.

    Returns a state delta. Omitting dockerImage/logFilePath leaves them
    unchanged, which is what the early "nothing to do" exits want.
    """
    prepare(state)
    pipeline = state["pipeline"]
    project = Path(pipeline["clientFolder"])
    log_path = Path(state["logFilePath"])
    patch_folder = Path(state["patchFolder"])
    category = state["failureCategory"]
    previous_category = state.get("previousFailureCategory")
    attempt_number = max(1, int(state.get("attemptNumber", 1)))
    prior_attempt = attempt_number - 1

    if state.get("buildMode") in {"local", "container"} and "class file for " in log_path.read_text(
        encoding="utf-8", errors="replace",
    ):
        aligned = repair_local_alignment(state)
        if aligned is not None:
            # Snapshot the attempt the same way the model-driven path does.
            # An attempt resolved by dependency alignment used to return
            # before either snapshot was written, so it contributed no error
            # metrics at all and the harness scored it off an empty folder.
            store_errors(patch_folder, "prefix", parse_maven_errors(log_path))
            store_errors(patch_folder, "postfix",
                         parse_maven_errors(Path(aligned["logFilePath"])))
            return aligned

    if previous_category != category:
        previous_category = category
        new_branch(project, f"repair_direct_compilation_failure_{prior_attempt}")

    api_result = _api_analysis(state, "before repair")
    error_map = api_result.get("files", {}) if api_result else parse_maven_errors(log_path)
    if not error_map:
        LOG.info("No compiler errors available for repair")
        return {"failureCategory": "NOT_REPAIRED", "previousFailureCategory": previous_category}
    store_errors(patch_folder, "prefix", error_map)

    # The whole failing set goes to the model in one call. One call per file
    # meant the call fixing an interface could not see the call fixing its
    # implementors, and the two patches were free to contradict each other --
    # which the single rebuild afterwards would then report as a failure of
    # the repair rather than of the way it was split up.
    offered = _failing_files(
        project, error_map, api_result.get("references") if api_result else None)
    if not offered:
        LOG.info("Could not find the failing source files in the project")
        return {"failureCategory": "NOT_REPAIRED", "previousFailureCategory": previous_category}

    offered, omitted = _within_budget(offered)
    all_errors = [error for item in offered.values() for error in item.errors]
    LOG.info("Preparing repair prompt for %d source file(s) and %d compiler error(s)",
             len(offered), len(all_errors))
    explain = bool(state.get("captureAttemptDetails"))
    prompt = build_prompt(PromptContext(
        files=list(offered.values()),
        # Present only when the analysis ran and found something, so the
        # prompt cannot advertise an empty list.
        api_changes=api_change_lines(all_errors) if api_result else None,
        omitted=omitted,
    ), explain=explain)
    edited, note = _edited_sources(offered, prompt, patch_folder)
    if not edited:
        return {**reject_model_response(note or "No applicable source edits were returned."),
                "previousFailureCategory": previous_category}

    # Collected, not applied, until the whole reply has been processed. A
    # half-written patch set that is never built or committed is worse than
    # none: it leaves the tree in a state no category describes.
    patched: list[tuple[Path, Path]] = []
    for error_path, updated_content in edited.items():
        item = offered[error_path]
        # Keyed on the full path, not the base name: two same-named classes
        # in different packages must not overwrite each other's artifacts.
        file_stem = artifact_stem(error_path)
        response_path = patch_folder / "responses" / f"{file_stem}_response.txt"
        response_path.parent.mkdir(parents=True, exist_ok=True)
        response_path.write_text(updated_content, encoding="utf-8")

        updated_path = patch_folder / "updated" / file_stem
        original_path = patch_folder / "original" / file_stem
        updated_path.parent.mkdir(parents=True, exist_ok=True)
        original_path.parent.mkdir(parents=True, exist_ok=True)
        updated_path.write_text(updated_content, encoding="utf-8")
        original_path.write_text(item.source, encoding="utf-8")
        diff_path = patch_folder / "diffs" / f"{file_stem}_diff.txt"
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        diff = run(["diff", "-w", "-t", str(original_path), str(updated_path)], check=False)
        diff_path.write_text(diff.stdout, encoding="utf-8")
        if diff.stdout:
            patched.append((updated_path, Path(item.absolute)))

    if not patched:
        LOG.info("The model edits produced no source changes")
        return {"failureCategory": "NOT_REPAIRED", "previousFailureCategory": previous_category}

    LOG.info("Applying model edits to %d source file(s)", len(patched))
    for updated_path, source_path in patched:
        shutil.copyfile(updated_path, source_path)

    commit_changes(project, f"Direct compilation failure repair attempt {attempt_number}")
    new_log_path = patch_folder / "output.log"
    built = builder_for(state).build(project, new_log_path)

    post_state = {**state, "logFilePath": str(new_log_path)}
    if built.docker_image:
        post_state["dockerImage"] = built.docker_image
    post_api = _api_analysis(post_state, "after rebuild")
    post_errors = post_api.get("files", {}) if post_api else parse_maven_errors(new_log_path)
    store_errors(patch_folder, "postfix", post_errors)
    new_category = classify_log(new_log_path)

    if new_category == category and _error_count(post_errors) > _error_count(error_map):
        # The snapshots were collected and never read. A patch that leaves
        # more compiler errors than it found is not a step towards a build:
        # keeping it meant the next attempt started from a tree the repair
        # had made worse, and the budget went on digging.
        LOG.warning("Reverting the patch: %d compiler error(s) before, %d after",
                    _error_count(error_map), _error_count(post_errors))
        revert_to_parent(project)
        # The original category, not NOT_REPAIRED: that is terminal, so
        # ending here would spend the entire remaining budget on one bad
        # sample. The tree is back where this attempt found it and the log
        # still describes it, so the next attempt re-asks from the same
        # starting point -- the same reasoning as a rejected model reply.
        return {
            "failureCategory": category,
            "previousFailureCategory": category,
            "lastError": (
                f"The model's edits raised the compiler error count from "
                f"{_error_count(error_map)} to {_error_count(post_errors)}; the patch was reverted."
            ),
        }

    delta: dict[str, Any] = {
        "failureCategory": new_category,
        "previousFailureCategory": category,
        "logFilePath": str(new_log_path),
    }
    if explain:
        delta["repairNotes"] = [
            f"Model explanation: {note}" if note and len(patched) == len(edited)
            else "Applied source edits to address the compiler errors against the updated dependency."
        ]
    if built.docker_image:
        delta["dockerImage"] = built.docker_image
    return delta
