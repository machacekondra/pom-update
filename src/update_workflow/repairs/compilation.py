"""Compilation-failure repair: prompt a model, apply the patch, rebuild."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from ..builders import builder_for
from ..git import commit_changes, new_branch
from ..llm.invoke import request_model
from ..maven import classify_log, parse_maven_errors, source_file
from ..patches import artifact_stem, store_errors
from ..process import run
from ..edits import apply_edits, looks_elided, parse_edits
from ..prompts import (
    PromptContext, api_change_lines, build_prompt, extract_class, retry_prompt,
)
from ..spoon import extract_spoon_japicmp
from ._common import prepare


LOG = logging.getLogger("update_workflow.repairs.compilation")


def _api_analysis(state: dict[str, Any]) -> dict[str, Any] | None:
    """The Spoon/japicmp analysis, or None if it could not be produced.

    Best effort, not opt-in. It used to run only under an `*_API_DIFF`
    pipeline, and then a file japicmp had nothing to say about returned the
    terminal category `NOT_APIDIFF` and killed the case -- sensible when the
    point was to score only the cases the diff explains, wrong for a tool
    that is meant to repair the build. Now the extra information is used when
    it is there and the plain prompt is used when it is not.
    """
    try:
        return extract_spoon_japicmp(state) or None
    except Exception as error:  # noqa: BLE001 - any failure means "no diff"
        LOG.info("Continuing without the API diff: %s", error)
        LOG.debug("API diff traceback", exc_info=True)
        return None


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


def _edited_source(original: str, prompt: str, patch_folder: Path,
                   file_stem: str) -> str | None:
    """The file with the model's edits applied, or None if it gave us nothing.

    Search/replace first. A model that answers with a whole class anyway is
    still accepted -- unless it elided the middle, which is the failure the
    edit format exists to prevent and which must not be written to disk.
    """
    prompt_so_far, stem = prompt, file_stem
    for attempt in range(MAX_EDIT_RETRIES + 1):
        response = _ask(prompt_so_far, patch_folder, stem)
        edits = parse_edits(response)

        if not edits:
            whole = extract_class(response)
            if whole is None:
                LOG.warning("No edits and no class in the reply for %s", file_stem)
                return None
            if looks_elided(whole):
                # Writing this would truncate the file and the build would
                # fail -- recorded as a repair the model could not make,
                # when in fact we corrupted the source ourselves.
                LOG.warning("Discarding an elided whole-file reply for %s", file_stem)
                return None
            return whole

        updated, rejected = apply_edits(original, edits)
        if not rejected:
            return updated
        if attempt == MAX_EDIT_RETRIES:
            # Some edits may have applied. Keep them only if they changed
            # something; a partially applied patch still has to compile, and
            # the rebuild is what decides that.
            LOG.warning("%d of %d edits would not apply to %s; keeping the rest",
                        len(rejected), len(edits), file_stem)
            return updated if updated != original else None
        LOG.info("Retrying %s: %d edit(s) did not match", file_stem, len(rejected))
        prompt_so_far = retry_prompt(prompt_so_far, rejected)
        stem = f"{file_stem}_retry{attempt + 1}"
    return None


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
    prior_attempt = max(0, int(state.get("attemptNumber", 1)) - 1)

    if previous_category != category:
        previous_category = category
        new_branch(project, f"repair_direct_compilation_failure_{prior_attempt}")

    api_result = _api_analysis(state)
    error_map = api_result.get("files", {}) if api_result else parse_maven_errors(log_path)
    if not error_map:
        return {"failureCategory": "NOT_REPAIRED", "previousFailureCategory": previous_category}
    store_errors(patch_folder, "prefix", error_map)

    # Collected, not applied, until every file has been through the model.
    # Writing as we went meant an abort part way down the list -- a response
    # with no code block, a file with no API change -- left the earlier files
    # patched on disk under a category that says nothing was repaired, and
    # those edits were never built or committed.
    patched: list[tuple[Path, Path]] = []
    for error_path, errors in error_map.items():
        if not errors:
            continue
        source_path = source_file(project, error_path)
        if not source_path.is_file():
            raise FileNotFoundError(f"Could not find source file for Maven error {error_path}: {source_path}")

        original = source_path.read_text(encoding="utf-8", errors="replace")
        prompt = build_prompt(PromptContext(
            source=original,
            errors=errors,
            # Present only when the analysis ran and found something, so the
            # prompt cannot advertise an empty list.
            api_changes=api_change_lines(errors) if api_result else None,
        ))
        # Keyed on the full path, not the base name: two same-named classes
        # in different packages must not overwrite each other's artifacts.
        file_stem = artifact_stem(error_path)
        updated_content = _edited_source(original, prompt, patch_folder, file_stem)
        if updated_content is None:
            return {"failureCategory": "ERROR_MODEL_RESPONSE", "previousFailureCategory": previous_category}
        response_path = patch_folder / "responses" / f"{file_stem}_model_response.txt"
        (response_path.parent / f"{file_stem}_response.txt").write_text(updated_content, encoding="utf-8")

        updated_path = patch_folder / "updated" / file_stem
        original_path = patch_folder / "original" / file_stem
        updated_path.parent.mkdir(parents=True, exist_ok=True)
        original_path.parent.mkdir(parents=True, exist_ok=True)
        updated_path.write_text(updated_content, encoding="utf-8")
        original_path.write_text(original, encoding="utf-8")
        diff_path = patch_folder / "diffs" / f"{file_stem}_diff.txt"
        diff_path.parent.mkdir(parents=True, exist_ok=True)
        diff = run(["diff", "-w", "-t", str(original_path), str(updated_path)], check=False)
        diff_path.write_text(diff.stdout, encoding="utf-8")
        if diff.stdout:
            patched.append((updated_path, source_path))

    if not patched:
        return {"failureCategory": "NOT_REPAIRED", "previousFailureCategory": previous_category}

    for updated_path, source_path in patched:
        shutil.copyfile(updated_path, source_path)

    commit_changes(project, f"Direct compilation failure repair attempt {prior_attempt}")
    new_log_path = patch_folder / "output.log"
    built = builder_for(state).build(project, new_log_path)

    post_state = {**state, "logFilePath": str(new_log_path)}
    if built.docker_image:
        post_state["dockerImage"] = built.docker_image
    post_api = _api_analysis(post_state)
    post_errors = post_api.get("files", {}) if post_api else parse_maven_errors(new_log_path)
    store_errors(patch_folder, "postfix", post_errors)
    delta: dict[str, Any] = {
        "failureCategory": classify_log(new_log_path),
        "previousFailureCategory": category,
        "logFilePath": str(new_log_path),
    }
    if built.docker_image:
        delta["dockerImage"] = built.docker_image
    return delta
