from __future__ import annotations

import hashlib
import glob
import json
import logging
import os
import shutil
import sys
import tempfile
from datetime import datetime
from typing import Optional

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from task_helpers import find_task_domain, resolve_task_config  # noqa: E402

FORCE_RERUN_MARKER_FILENAME = "force_rerun_done.json"
# Task lists moved into OSTutorial/task_lists/ (2026-09-27); old commands and
# resumed runs still name the bare file.
MOVED_TASK_LIST_DIRS = (
    os.path.join("OSTutorial", "task_lists"),
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..",
        "..",
        "..",
        "OSTutorial",
        "task_lists",
    ),
)


def _read_task_result_marker(run_dir: str, domain: str, example_id: str) -> str:
    """Return the first line of result.txt for a task, or empty string if absent."""
    result_path = os.path.join(run_dir, domain, example_id, "result.txt")
    if not os.path.isfile(result_path):
        return ""
    try:
        with open(result_path, "r", encoding="utf-8") as f:
            return (f.readline() or "").strip()
    except OSError:
        return ""


def _is_completed_result_marker(result_marker: str) -> bool:
    """Return True when a task has a completed non-error result marker."""
    marker = (result_marker or "").strip()
    return bool(marker) and marker.upper() != "ERROR"


def _is_failed_result_marker(result_marker: str) -> bool:
    """Return True when result.txt represents a completed-but-failed score."""
    marker = (result_marker or "").strip()
    if not marker or marker.upper() == "ERROR":
        return False
    try:
        return float(marker) == 0.0
    except ValueError:
        return False


def load_task_id_specs(raw_values: Optional[list[str]]) -> list[str]:
    """Parse --task_ids entries from files or inline CSV values, preserving order."""
    specs: list[str] = []
    if not raw_values:
        return specs

    for raw in raw_values:
        if not raw:
            continue
        raw = raw.strip()
        if not raw:
            continue

        if not os.path.isfile(raw) and os.sep not in raw:
            for moved_dir in MOVED_TASK_LIST_DIRS:
                moved = os.path.join(moved_dir, raw)
                if os.path.isfile(moved):
                    raw = moved
                    break
        if os.path.isfile(raw):
            with open(raw, "r", encoding="utf-8") as f:
                for line in f:
                    # Allow comments and one-id-per-line files.
                    line = line.split("#", 1)[0].strip()
                    if not line:
                        continue
                    for token in line.split(","):
                        token = token.strip()
                        if token:
                            specs.append(token)
            continue

        for token in raw.split(","):
            token = token.strip()
            if token:
                specs.append(token)

    seen: set[str] = set()
    deduped: list[str] = []
    for spec in specs:
        if spec in seen:
            continue
        seen.add(spec)
        deduped.append(spec)
    return deduped


def resolve_task_id_specs(
    task_specs: list[str],
    meta_for_lookup: dict[str, list[str]],
    examples_dir: str,
    logger: logging.Logger,
) -> tuple[dict[str, list[str]], list[str]]:
    """Resolve bare task ids or domain/task_id specs into a meta-style mapping."""
    resolved: dict[str, list[str]] = {}
    unresolved: list[str] = []

    def _add(domain: str, task_id: str) -> None:
        bucket = resolved.setdefault(domain, [])
        if task_id not in bucket:
            bucket.append(task_id)

    def _find_domain_for_task_id(task_id: str) -> Optional[str]:
        matches = [dom for dom, ids in meta_for_lookup.items() if task_id in ids]
        if len(matches) > 1:
            logger.warning(
                "Task id %s appears in multiple domains %s; using %s.",
                task_id,
                matches,
                matches[0],
            )
            return matches[0]
        if len(matches) == 1:
            return matches[0]
        domain = find_task_domain(task_id, os.path.dirname(examples_dir))
        if domain:
            return domain
        return None

    for spec in task_specs:
        if "/" in spec:
            domain, task_id = spec.split("/", 1)
            domain = domain.strip()
            task_id = task_id.strip()
            if domain and task_id:
                _add(domain, task_id)
            else:
                unresolved.append(spec)
            continue

        task_id = spec.strip()
        domain = _find_domain_for_task_id(task_id)
        if domain:
            _add(domain, task_id)
        else:
            unresolved.append(spec)

    return resolved, unresolved


def clear_task_artifacts(
    run_dir: str,
    domain: str,
    example_id: str,
    logger: logging.Logger,
    *,
    keep_result_txt: bool = False,
) -> None:
    """Wipe the task dir before rerun so stale artifacts (gt_rollouts/, step_*.png,
    task_prompt_*.log, traj.jsonl, runtime.log, ...) don't leak into the new run.

    When ``keep_result_txt`` is True, preserve the existing ``result.txt`` until
    rerun output is written (used by --force_rerun_task on already-completed tasks).
    """
    task_dir = os.path.join(run_dir, domain, example_id)
    if not os.path.isdir(task_dir) and not os.path.islink(task_dir):
        logger.info("No existing task dir for rerun: %s", task_dir)
        return
    saved_result_txt: Optional[bytes] = None
    if keep_result_txt:
        p = os.path.join(task_dir, "result.txt")
        if os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    saved_result_txt = f.read()
            except OSError as e:
                logger.warning("Could not read result.txt to preserve: %s", e)
    try:
        if os.path.islink(task_dir):
            os.unlink(task_dir)
        else:
            shutil.rmtree(task_dir)
    except OSError as e:
        logger.warning("Could not remove task dir %s: %s", task_dir, e)
        return
    os.makedirs(task_dir, exist_ok=True)
    logger.info("Cleared task dir for rerun: %s/%s", domain, example_id)
    if saved_result_txt is not None:
        try:
            with open(os.path.join(task_dir, "result.txt"), "wb") as f:
                f.write(saved_result_txt)
        except OSError as e:
            logger.warning("Could not restore preserved result.txt: %s", e)


def force_rerun_fingerprint(task_ids) -> str:
    """Fingerprint a task-id selection (bare ids, order-insensitive).

    Must stay in sync with :func:`force_rerun_satisfied`, which computes the
    same fingerprint from raw --task_ids specs.
    """
    ids = sorted({str(t).split("/")[-1] for t in task_ids})
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()[:16]


def force_rerun_satisfied(run_dir: str, selector) -> bool:
    """Return whether a recorded force-rerun selection completed safely."""
    specs = [str(spec) for spec in (selector or [])]
    if not specs:
        return False
    marker = load_force_rerun_marker(run_dir)
    fingerprint = force_rerun_fingerprint(specs)
    if fingerprint not in marker:
        return False
    for spec in specs:
        if "/" in spec:
            domain, task_id = spec.split("/", 1)
            if not os.path.isfile(os.path.join(run_dir, domain, task_id, "traj.jsonl")):
                return False
        elif not any(
            os.path.isfile(path)
            for path in glob.glob(os.path.join(run_dir, "*", spec, "traj.jsonl"))
        ):
            return False
    return True


def force_rerun_pending_pairs(run_dir: str, pairs) -> list[tuple[str, str]]:
    """Return selected pairs still pending after a recorded force-rerun."""
    normalized = [(str(domain), str(task_id)) for domain, task_id in (pairs or [])]
    if not normalized:
        return []
    marker = load_force_rerun_marker(run_dir)
    fingerprint = force_rerun_fingerprint(task_id for _, task_id in normalized)
    if fingerprint not in marker:
        return normalized
    return [
        (domain, task_id)
        for domain, task_id in normalized
        if not os.path.isfile(os.path.join(run_dir, domain, task_id, "traj.jsonl"))
    ]


def load_force_rerun_marker(run_dir: str) -> dict:
    path = os.path.join(run_dir, FORCE_RERUN_MARKER_FILENAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _record_force_rerun_done(
    run_dir: str,
    fingerprint: str,
    rerun_pairs: list[tuple[str, str]],
    sources,
    logger: logging.Logger,
) -> None:
    marker = load_force_rerun_marker(run_dir)
    marker[fingerprint] = {
        "task_count": len(rerun_pairs),
        "task_ids": sorted(example_id for _, example_id in rerun_pairs),
        "sources": [str(s) for s in (sources or [])],
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    path = os.path.join(run_dir, FORCE_RERUN_MARKER_FILENAME)
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(marker, f, indent=2)
        os.replace(tmp_path, path)
    except OSError as e:
        logger.warning("Could not write force-rerun marker %s: %s", path, e)


def _clear_rerun_pairs_once(
    args,
    run_dir: str,
    rerun_pairs: list[tuple[str, str]],
    logger: logging.Logger,
) -> list[tuple[str, str]]:
    """Clear task dirs for force-rerun, at most once per (run, task selection).

    On --resume, a marker in the run dir records selections that were already
    force-rerun, so re-invoking the same resume + --task_ids command does not
    wipe the fresh rerun results and rerun them again. Tasks whose rerun never
    produced traj.jsonl (interrupted before/while running) are still re-cleared
    and requeued. Delete force_rerun_done.json in the run dir to force the full
    selection again.
    """
    is_resume = bool(getattr(args, "resume", None) and (args.resume or "").strip())
    if not is_resume:
        for domain, example_id in rerun_pairs:
            clear_task_artifacts(
                run_dir, domain, example_id, logger, keep_result_txt=True
            )
        return rerun_pairs

    fingerprint = force_rerun_fingerprint(example_id for _, example_id in rerun_pairs)
    marker = load_force_rerun_marker(run_dir)
    if fingerprint in marker:
        pending = [
            (domain, example_id)
            for domain, example_id in rerun_pairs
            if not os.path.isfile(
                os.path.join(run_dir, domain, example_id, "traj.jsonl")
            )
        ]
        logger.info(
            "Force-rerun for this task selection already done on run (marker %s in %s): "
            "%d task(s) keep their rerun results, %d unfinished task(s) requeued. "
            "Delete the marker file to force the full selection again.",
            fingerprint,
            FORCE_RERUN_MARKER_FILENAME,
            len(rerun_pairs) - len(pending),
            len(pending),
        )
        for domain, example_id in pending:
            clear_task_artifacts(
                run_dir, domain, example_id, logger, keep_result_txt=True
            )
        return pending

    for domain, example_id in rerun_pairs:
        clear_task_artifacts(run_dir, domain, example_id, logger, keep_result_txt=True)
    _record_force_rerun_done(
        run_dir, fingerprint, rerun_pairs, getattr(args, "task_ids", None), logger
    )
    return rerun_pairs


def _mark_task_error_preserving_artifacts(
    run_dir: str,
    domain: str,
    example_id: str,
    logger: logging.Logger,
) -> bool:
    """Write result.txt=ERROR without removing existing task artifacts.

    Policy-overwrite resumes can expose a task through a symlink to another
    run. Materialize that directory first so changing the marker cannot mutate
    the source run.
    """
    task_dir = os.path.join(run_dir, domain, example_id)
    if os.path.islink(task_dir):
        source_task_dir = os.path.realpath(task_dir)
        if not os.path.isdir(source_task_dir):
            logger.warning(
                "Could not mark resume task ERROR; symlink target is missing: %s",
                task_dir,
            )
            return False
        materialized_root = os.path.join(run_dir, "run_resume_fail_artifacts", domain)
        try:
            source_is_run_owned = os.path.commonpath(
                [os.path.abspath(source_task_dir), os.path.abspath(materialized_root)]
            ) == os.path.abspath(materialized_root)
        except ValueError:
            source_is_run_owned = False
        if not source_is_run_owned:
            domain_dir = os.path.dirname(task_dir)
            os.makedirs(domain_dir, exist_ok=True)
            os.makedirs(materialized_root, exist_ok=True)
            materialized_dir = tempfile.mkdtemp(
                prefix=f"{example_id}-", dir=materialized_root
            )
            replacement_link = f"{materialized_dir}.link"
            try:
                shutil.copytree(
                    source_task_dir,
                    materialized_dir,
                    dirs_exist_ok=True,
                    symlinks=True,
                )
                os.symlink(
                    materialized_dir,
                    replacement_link,
                    target_is_directory=True,
                )
                os.replace(replacement_link, task_dir)
            except OSError as e:
                try:
                    os.unlink(replacement_link)
                except OSError:
                    pass
                shutil.rmtree(materialized_dir, ignore_errors=True)
                logger.warning(
                    "Could not materialize resume task %s/%s before marking ERROR: %s",
                    domain,
                    example_id,
                    e,
                )
                return False
            logger.info(
                "Materialized resume task symlink before marking ERROR: %s/%s",
                domain,
                example_id,
            )
    else:
        try:
            os.makedirs(task_dir, exist_ok=True)
        except OSError as e:
            logger.warning(
                "Could not create resume task dir %s/%s: %s",
                domain,
                example_id,
                e,
            )
            return False

    result_path = os.path.join(task_dir, "result.txt")
    temp_fd: Optional[int] = None
    temp_path: Optional[str] = None
    try:
        temp_fd, temp_path = tempfile.mkstemp(
            prefix=".result.txt.resume-fail-", dir=task_dir, text=True
        )
        with os.fdopen(temp_fd, "w", encoding="utf-8") as f:
            temp_fd = None
            f.write("ERROR\n")
        os.replace(temp_path, result_path)
        temp_path = None
    except OSError as e:
        logger.warning("Could not mark resume task ERROR at %s: %s", result_path, e)
        return False
    finally:
        if temp_fd is not None:
            os.close(temp_fd)
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    return True


def resolve_tasks_to_run(
    args,
    full_test_all_meta: dict,
    test_all_meta: dict,
    run_dir: str,
    run_name: str,
    combined_model_name: str,
    logger: logging.Logger,
) -> dict:
    """Resolve which tasks to run based on --task_ids, --task_id, --force_rerun_task, resume, and R-WoM flags.

    Returns the final tasks_to_run dict {domain: [example_ids]}.
    """
    # Import here to avoid circular imports at module level
    from task_helpers import get_unfinished, get_rwom_ranker_error_tasks

    # Auto-discover completed tasks from --reuse_actions_from run when no --task_ids given
    reuse_run_id = getattr(args, "reuse_actions_from", None)
    if reuse_run_id and not getattr(args, "task_ids", None):
        reuse_base = os.path.join(
            args.result_dir,
            args.action_space,
            args.observation_type,
            combined_model_name,
            reuse_run_id,
        )
        if os.path.isdir(reuse_base):
            discovered = []
            for domain in sorted(os.listdir(reuse_base)):
                domain_dir = os.path.join(reuse_base, domain)
                if not os.path.isdir(domain_dir) or domain.startswith("."):
                    continue
                for eid in sorted(os.listdir(domain_dir)):
                    traj = os.path.join(domain_dir, eid, "traj.jsonl")
                    result_marker = _read_task_result_marker(reuse_base, domain, eid)
                    if os.path.isfile(traj) and _is_completed_result_marker(
                        result_marker
                    ):
                        discovered.append(f"{domain}/{eid}")
            if discovered:
                args.task_ids = discovered
                logger.info(
                    "Auto-discovered %d completed tasks with result.txt from reuse run %s",
                    len(discovered),
                    reuse_run_id,
                )
            else:
                logger.warning(
                    "No completed tasks with result.txt found in reuse run dir: %s",
                    reuse_base,
                )
        else:
            logger.warning(
                "Reuse run dir not found: %s",
                reuse_base,
            )

    selected_task_pairs: list[tuple[str, str]] = []
    if getattr(args, "task_ids", None):
        task_specs = load_task_id_specs(args.task_ids)
        examples_dir = os.path.join(args.test_config_base_dir, "examples")
        selected_meta, unresolved_specs = resolve_task_id_specs(
            task_specs,
            full_test_all_meta,
            examples_dir,
            logger,
        )
        if unresolved_specs:
            logger.warning(
                "Could not resolve %d --task_ids entr(y/ies): %s",
                len(unresolved_specs),
                unresolved_specs,
            )
        if not selected_meta:
            raise ValueError(
                "--task_ids was provided, but none of the entries could be resolved."
            )
        selected_task_pairs = [
            (domain, example_id)
            for domain, example_ids in selected_meta.items()
            for example_id in example_ids
        ]
        _is_resume_with_task_ids = bool(
            getattr(args, "resume", None) and (args.resume or "").strip()
        )
        if _is_resume_with_task_ids:
            if getattr(args, "ai_tutorials_for_human_tutorial_tasks", False):
                test_all_meta = selected_meta
                logger.info(
                    "Resume + --ai_tutorials_for_human_tutorial_tasks: selected "
                    "%d task(s) across %d domain(s) exclusively; unrelated unfinished "
                    "tasks excluded.",
                    len(selected_task_pairs),
                    len(selected_meta),
                )
            else:
                logger.info(
                    "Resume + --task_ids: selected %d task(s) across %d domain(s) as rerun targets; "
                    "unfinished tasks from resumed run remain in queue.",
                    len(selected_task_pairs),
                    len(selected_meta),
                )
        else:
            test_all_meta = selected_meta
            logger.info(
                "Running only tasks from --task_ids: %d task(s) across %d domain(s).",
                len(selected_task_pairs),
                len(selected_meta),
            )

    # Run only a single task (e.g. --task_id chrome/9656a811-...)
    single_domain, single_id = None, None
    if getattr(args, "task_id", None) and args.task_id.strip():
        part = args.task_id.strip().split("/", 1)
        if len(part) == 2:
            single_domain, single_id = part[0].strip(), part[1].strip()
        else:
            single_id = part[0].strip()
            single_domain = None
            for dom, ids in test_all_meta.items():
                if single_id in ids:
                    single_domain = dom
                    break
            if single_domain is None:
                single_domain = find_task_domain(single_id, args.test_config_base_dir)
        if single_domain and single_id:
            if (
                single_domain in test_all_meta
                and single_id in test_all_meta[single_domain]
            ):
                test_all_meta = {single_domain: [single_id]}
                logger.info("Running single task only: %s/%s", single_domain, single_id)
            elif single_domain:
                test_all_meta = {single_domain: [single_id]}
                logger.info(
                    "Running single task only: %s/%s (resolved from examples)",
                    single_domain,
                    single_id,
                )
            else:
                logger.warning(
                    "task_id %s not found in meta (domain=%s); available domains: %s",
                    args.task_id,
                    single_domain,
                    list(test_all_meta.keys()),
                )
        else:
            logger.warning(
                "task_id %s not found in any domain in meta and no example file at "
                "examples/<domain>/<task_id>.json (use domain/task_id or a task id from the meta).",
                args.task_id,
            )
            single_domain, single_id = None, None

    _resume_fail = getattr(args, "resume_fail", False)

    # Determine rerun pairs
    rerun_pairs: list[tuple[str, str]] = []
    if getattr(args, "force_rerun_task", False):
        if single_domain is not None and single_id is not None:
            rerun_pairs = [(single_domain, single_id)]
        elif selected_task_pairs:
            rerun_pairs = selected_task_pairs
        selection_resolved = bool(rerun_pairs)
        if rerun_pairs and not _resume_fail:
            rerun_pairs = _clear_rerun_pairs_once(args, run_dir, rerun_pairs, logger)
        if rerun_pairs:
            if _resume_fail:
                logger.info(
                    "--force_rerun_task + --resume_fail: queued %d selected task(s) "
                    "without deleting existing artifacts.",
                    len(rerun_pairs),
                )
            else:
                logger.info(
                    "--force_rerun_task: queued %d selected task(s) for rerun while preserving "
                    "existing result.txt until rerun output is written.",
                    len(rerun_pairs),
                )
        elif not selection_resolved:
            logger.warning(
                "--force_rerun_task was set, but no explicit --task_id/--task_ids selection "
                "was resolved; nothing will be force-rerun."
            )
    elif (
        getattr(args, "resume", None)
        and (args.resume or "").strip()
        and selected_task_pairs
    ):
        logger.info(
            "Resume + --task_ids: auto-activating force_rerun for %d selected task(s).",
            len(selected_task_pairs),
        )
        if single_domain is not None and single_id is not None:
            rerun_pairs = [(single_domain, single_id)]
        else:
            rerun_pairs = selected_task_pairs
        if not _resume_fail:
            rerun_pairs = _clear_rerun_pairs_once(args, run_dir, rerun_pairs, logger)

    # Only tasks without result.txt in this run (remaining)
    tasks_to_run = get_unfinished(
        args.action_space,
        combined_model_name,
        args.observation_type,
        args.result_dir,
        run_name,
        test_all_meta,
        resume_fail=_resume_fail,
    )
    if _resume_fail:
        _n_to_run = sum(len(v) for v in tasks_to_run.values())
        logger.info(
            "--resume_fail: %d task(s) queued (unfinished + failed + error).", _n_to_run
        )

    if rerun_pairs:
        added_forced = 0
        for domain, example_id in rerun_pairs:
            existing = tasks_to_run.setdefault(domain, [])
            if example_id not in existing:
                existing.append(example_id)
                added_forced += 1
        logger.info(
            "--force_rerun_task: added %d selected task(s) to run queue regardless of prior completion state.",
            added_forced,
        )

    resumed_error_pairs: list[tuple[str, str]] = []
    resumed_failed_pairs: list[tuple[str, str]] = []
    marked_resume_fail_pairs: list[tuple[str, str]] = []
    unmarked_resume_fail_pairs: list[tuple[str, str]] = []
    if getattr(args, "resume", None) and (args.resume or "").strip():
        for domain, example_ids in tasks_to_run.items():
            for example_id in example_ids:
                result_marker = _read_task_result_marker(run_dir, domain, example_id)
                was_error = result_marker.upper() == "ERROR"
                was_failed = _is_failed_result_marker(result_marker)
                if _resume_fail:
                    if _mark_task_error_preserving_artifacts(
                        run_dir, domain, example_id, logger
                    ):
                        marked_resume_fail_pairs.append((domain, example_id))
                    else:
                        unmarked_resume_fail_pairs.append((domain, example_id))
                if was_error:
                    resumed_error_pairs.append((domain, example_id))
                    if not _resume_fail:
                        clear_task_artifacts(
                            run_dir,
                            domain,
                            example_id,
                            logger,
                            keep_result_txt=True,
                        )
                    continue
                if _resume_fail and was_failed:
                    resumed_failed_pairs.append((domain, example_id))
        if _resume_fail:
            logger.info(
                "--resume_fail: marked %d queued task(s) ERROR without deleting "
                "existing trajectory artifacts (%d previously failed 0.0 task(s)).",
                len(marked_resume_fail_pairs),
                len(resumed_failed_pairs),
            )
        elif resumed_error_pairs:
            logger.info(
                "Resume: cleared existing task artifacts for %d ERROR task(s).",
                len(resumed_error_pairs),
            )
        if unmarked_resume_fail_pairs:
            failed_keys = ", ".join(
                f"{domain}/{example_id}"
                for domain, example_id in unmarked_resume_fail_pairs
            )
            raise RuntimeError(
                "--resume_fail could not mark every queued task ERROR; refusing "
                f"to launch workers. Failed task(s): {failed_keys}"
            )
    args._resume_error_rerun_task_keys = tuple(
        f"{domain}/{example_id}" for domain, example_id in resumed_error_pairs
    )

    # Persist the rerun manifest so the monitor can distinguish stale result.txt
    if rerun_pairs:
        rerun_manifest_path = os.path.join(run_dir, "rerun_task_ids.json")
        rerun_manifest: dict[str, list[str]] = {}
        for domain, example_id in rerun_pairs:
            rerun_manifest.setdefault(domain, []).append(example_id)
        try:
            with open(rerun_manifest_path, "w", encoding="utf-8") as f:
                json.dump(rerun_manifest, f, indent=2)
            logger.info(
                "Wrote rerun manifest (%d task(s)) to %s",
                len(rerun_pairs),
                rerun_manifest_path,
            )
        except Exception as e:
            logger.warning("Could not write rerun manifest: %s", e)

    # Optional: when fixing R-WoM parse errors, also include tasks whose traj.jsonl
    # contains a ranking-parse error marker, even if they have result.txt.
    if (
        getattr(args, "fix_parse_error_rwom", False)
        and getattr(args, "rwom", False)
        and getattr(args, "resume", None)
        and args.resume.strip()
    ):
        error_tasks = get_rwom_ranker_error_tasks(
            args.action_space,
            combined_model_name,
            args.observation_type,
            args.result_dir,
            run_name,
        )
        if error_tasks:
            added = 0
            for domain, example_ids in error_tasks.items():
                existing = set(tasks_to_run.get(domain, []))
                for eid in example_ids:
                    if _resume_fail:
                        if not _mark_task_error_preserving_artifacts(
                            run_dir, domain, eid, logger
                        ):
                            raise RuntimeError(
                                "--resume_fail could not mark R-WoM parse-error task "
                                f"{domain}/{eid} ERROR; refusing to launch workers."
                            )
                    else:
                        clear_task_artifacts(run_dir, domain, eid, logger)
                    if eid not in existing:
                        tasks_to_run.setdefault(domain, []).append(eid)
                        added += 1
            logger.info(
                "fix_parse_error_rwom: added %d task(s) with R-WoM ranking parse errors to rerun set.",
                added,
            )

    if getattr(args, "skip_proxy_tasks", False):
        tasks_to_run = _filter_proxy_tasks(
            tasks_to_run,
            args.test_config_base_dir,
            logger,
        )

    left_info = ""
    for domain in tasks_to_run:
        left_info += f"{domain}: {len(tasks_to_run[domain])}\n"
    logger.info("Tasks to run (completed skipped):\n%s", left_info)

    return tasks_to_run


def _filter_proxy_tasks(
    tasks_to_run: dict,
    test_config_base_dir: str,
    logger: logging.Logger,
) -> dict:
    """Drop tasks whose example JSON has "proxy": true."""
    filtered: dict[str, list[str]] = {}
    skipped: list[tuple[str, str]] = []
    for domain, example_ids in tasks_to_run.items():
        kept: list[str] = []
        for eid in example_ids:
            path = resolve_task_config(domain, eid, test_config_base_dir)
            needs_proxy = False
            try:
                with open(path, "r", encoding="utf-8") as f:
                    needs_proxy = bool(json.load(f).get("proxy", False))
            except (OSError, json.JSONDecodeError) as e:
                logger.warning(
                    "--skip_proxy_tasks: could not read %s (%s); keeping task.",
                    path,
                    e,
                )
            if needs_proxy:
                skipped.append((domain, eid))
            else:
                kept.append(eid)
        if kept:
            filtered[domain] = kept
    if skipped:
        logger.info(
            "--skip_proxy_tasks: skipping %d proxy-dependent task(s): %s",
            len(skipped),
            ", ".join(f"{d}/{e}" for d, e in skipped),
        )
    else:
        logger.info("--skip_proxy_tasks: no proxy:true tasks in queue.")
    return filtered
