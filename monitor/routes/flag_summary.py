"""Flag summary API: /api/flag-summary

Groups runs in a config by their policy/RAG flags and returns mean ± std scores.
"""

from __future__ import annotations

import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

from flask import jsonify, request

from model_args import get_model_args
from state import RESULTS_BASE_PATH, active_benchmark, benchmark_base
from task_data import get_task_list_for_run, _get_googledrive_task_ids
from run_utils import (
    MONITOR_BRIEF_INDEX_FILENAME,
    get_currently_running_tasks,
    compute_run_running_seconds,
    is_run_id_name,
)

# Cache: key -> (timestamp, payload, is_volatile, run_snapshot)
_FLAG_SUMMARY_CACHE: dict[tuple, tuple[float, dict, bool, tuple]] = {}
_FLAG_SUMMARY_CACHE_TTL_ACTIVE = 30  # seconds when run is active
_FLAG_SUMMARY_CACHE_TTL_IDLE = 300  # seconds when no run is active
_FLAG_SUMMARY_MAX_WORKERS = 10
_FLAG_SUMMARY_SCOPED_CACHE_MAX = 128

# Per-run summary cache, keyed by (run_path, no_googledrive). Values contain
# the monitor brief-index identity plus the cached summary. A completed run
# can still be rewritten by resume/error-mark workflows, so cache identity
# must be checked before reusing a completed summary.
_COMPLETED_RUN_SUMMARY_CACHE: dict[
    tuple[str, bool], tuple[tuple[int, int], dict]
] = {}

_MONITOR_INDEX_VERSION = 1
_DONE_TASK_STATUSES = {
    "Done",
    "Done (Message Exit)",
    "Done (Max Steps)",
    "Done (Thought Exit)",
}


def _config_results_path(
    action_space: str,
    observation_type: str,
    model_name: str,
    *,
    dataset: str | None = None,
) -> str:
    return os.path.join(
        benchmark_base(RESULTS_BASE_PATH, dataset),
        action_space,
        observation_type,
        model_name,
    )


def _payload_has_partial_completion(payload: dict) -> bool:
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        return False
    for group in groups:
        runs = group.get("runs") if isinstance(group, dict) else None
        if not isinstance(runs, list):
            continue
        for run in runs:
            if not isinstance(run, dict):
                continue
            completed = run.get("completed_count")
            total = run.get("total_count")
            if (
                isinstance(completed, int)
                and isinstance(total, int)
                and total > 0
                and completed < total
            ):
                return True
    return False


def _classify_run_flags(args: dict) -> str:
    """Return a human-readable flag label from a run's args.json.

    A --tutorial_model run gets its own label, so runs on a different tutorial
    set are never pooled with the older ones.
    """
    label = _classify_mode_flags(args)
    if args.get("sb_flat_max_steps"):
        label += f" flat_steps={args.get('max_steps')}"
    tutorial_model = args.get("tutorial_model")
    return f"{label} [{tutorial_model}]" if tutorial_model else label


def _classify_mode_flags(args: dict) -> str:
    rag_policy = bool(args.get("rag_policy"))
    rag_judge = bool(args.get("rag_judge"))
    policy_only = bool(args.get("policy_only"))
    policy_judge = bool(args.get("policy_judge"))
    rwom = bool(args.get("rwom"))
    gt_rollout = bool(args.get("gt_rollout"))

    if gt_rollout:
        return "gt_rollout"
    if rwom:
        # RWoM without tutorial retrieval (e.g. --vanilla_policy_judge).
        if not (rag_policy or rag_judge):
            return "no-tutorial rwom"
        return "rwom"
    if args.get("webdreamer"):
        n = args.get("webdreamer_value_samples", 10)
        return "webdreamer" if n in (None, 10) else f"webdreamer n={n}"
    if rag_policy and rag_judge:
        return "rag_policy + rag_judge"
    if rag_policy and policy_only:
        return "rag_policy"
    if rag_judge:
        return "rag_judge"
    if policy_judge:
        return "policy_judge"
    if policy_only:
        return "policy_only"
    return "vanilla"


def _read_json_dict(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _completed_run_summary_cache_identity(
    run_path: str,
) -> tuple[int, int] | None:
    """Return cheap identity for the sidecar that tracks run task status."""
    try:
        stat_result = os.stat(os.path.join(run_path, MONITOR_BRIEF_INDEX_FILENAME))
    except OSError:
        return None
    return (stat_result.st_mtime_ns, stat_result.st_size)


def _path_identity(path: str) -> tuple[int, int] | None:
    try:
        stat_result = os.stat(path)
    except OSError:
        return None
    return (stat_result.st_mtime_ns, stat_result.st_size)


def _flag_summary_run_snapshot(
    config_path: str,
    run_ids: tuple[str, ...] | None = None,
) -> tuple[list[str], tuple, bool] | None:
    """Return run names plus cheap identities for aggregate-cache validation."""
    run_dirs: list[str] = []
    identities = []
    cacheable = True
    try:
        if run_ids is None:
            with os.scandir(config_path) as directory_entries:
                entries = [
                    (entry.name, entry.path)
                    for entry in directory_entries
                    if is_run_id_name(entry.name) and entry.is_dir()
                ]
        else:
            entries = [
                (run_id, os.path.join(config_path, run_id))
                for run_id in run_ids
                if is_run_id_name(run_id)
                and os.path.basename(run_id) == run_id
                and os.path.isdir(os.path.join(config_path, run_id))
            ]
        for run_id, run_path in entries:
            run_dirs.append(run_id)
            try:
                run_stat = os.stat(run_path)
            except OSError:
                return None
            brief_identity = _path_identity(
                os.path.join(run_path, MONITOR_BRIEF_INDEX_FILENAME)
            )
            if brief_identity is None:
                # Without a brief sidecar, result.txt rewrites cannot be
                # detected cheaply, so only reuse the aggregate for the
                # short active-run TTL.
                cacheable = False
            identities.append(
                (
                    run_id,
                    (run_stat.st_mtime_ns, run_stat.st_size),
                    _path_identity(os.path.join(run_path, "args.json")),
                    brief_identity,
                )
            )
    except OSError:
        return None
    return run_dirs, tuple(sorted(identities)), cacheable


def _coerce_brief_result_score(status: dict) -> float | None:
    result_value = status.get("result")
    if isinstance(result_value, str) and result_value.strip().upper() == "ERROR":
        return 0.0

    for value in (status.get("result_score"), result_value):
        if value is None:
            continue
        try:
            score = float(str(value).strip())
        except (TypeError, ValueError):
            continue
        if math.isfinite(score):
            return score
    return None


def _collect_run_sidecar_summary(run_path: str, *, no_googledrive: bool) -> dict | None:
    """Read score and completion metadata from monitor_brief_index.json.

    The brief index is generated by the task-list route and already contains
    per-task status plus result_score.  Using it avoids hundreds of NFS
    result.txt stats per inactive run.
    """
    if not no_googledrive:
        return None

    brief_index_path = os.path.join(run_path, MONITOR_BRIEF_INDEX_FILENAME)
    try:
        brief_index_mtime = os.path.getmtime(brief_index_path)
    except OSError:
        return None
    try:
        if os.path.getmtime(os.path.join(run_path, "args.json")) > brief_index_mtime:
            return None
    except OSError:
        return None

    data = _read_json_dict(brief_index_path)
    if not data or data.get("version") != _MONITOR_INDEX_VERSION:
        return None
    if data.get("active_tasks"):
        return None

    task_list = data.get("task_list")
    payload = data.get("payload")
    if not isinstance(task_list, dict) or not isinstance(payload, dict):
        return None
    if task_list != get_task_list_for_run(
        run_path, no_googledrive=no_googledrive
    ):
        return None

    gd_tasks = _get_googledrive_task_ids() if no_googledrive else set()
    total_count = 0
    completed_count = 0
    score_total = 0
    score = 0.0

    for task_type, task_ids in task_list.items():
        if not isinstance(task_ids, list):
            return None
        items = payload.get(task_type)
        if not isinstance(items, list):
            return None
        item_by_id = {
            str(item.get("id")): item for item in items if isinstance(item, dict)
        }
        normalized_ids = [str(task_id) for task_id in task_ids]
        if set(item_by_id) != set(normalized_ids):
            return None

        for task_id in normalized_ids:
            if no_googledrive and (str(task_type), task_id) in gd_tasks:
                continue
            result_path = os.path.join(run_path, str(task_type), task_id, "result.txt")
            try:
                if os.path.getmtime(result_path) > brief_index_mtime:
                    return None
            except OSError:
                pass
            total_count += 1
            item = item_by_id[task_id]
            status = item.get("status")
            if not isinstance(status, dict):
                continue
            status_text = status.get("status")
            if status_text in _DONE_TASK_STATUSES:
                completed_count += 1
            result_score = _coerce_brief_result_score(status)
            if result_score is not None:
                score_total += 1
                score += result_score

    if score_total <= 0:
        return None

    return {
        "score": {
            "total": score_total,
            "score": score,
            "pct": score / score_total * 100,
        },
        "completion": {
            "completed_count": completed_count,
            "total_count": total_count,
            "is_complete": total_count > 0 and completed_count >= total_count,
        },
    }


def _collect_run_result_summary(
    run_path: str, *, no_googledrive: bool = True
) -> dict | None:
    """Compute score and completion from current result files in one pass."""
    task_list = get_task_list_for_run(run_path, no_googledrive=no_googledrive)
    gd_tasks = _get_googledrive_task_ids() if no_googledrive else set()
    total_count = 0
    completed_count = 0
    score_total = 0
    score = 0.0

    for task_type, task_ids in task_list.items():
        if not isinstance(task_ids, list):
            continue
        for task_id in task_ids:
            task_type_str = str(task_type)
            task_id_str = str(task_id)
            if no_googledrive and (task_type_str, task_id_str) in gd_tasks:
                continue
            total_count += 1
            result_path = os.path.join(
                run_path, task_type_str, task_id_str, "result.txt"
            )
            if not os.path.isfile(result_path):
                continue
            try:
                with open(result_path, encoding="utf-8", errors="replace") as f:
                    val = f.readline().strip()
            except OSError:
                val = ""
            if val.upper() == "ERROR":
                result_score = 0.0
            else:
                completed_count += 1
                try:
                    result_score = float(val)
                except (TypeError, ValueError):
                    result_score = 0.0
            score_total += 1
            score += result_score

    if score_total <= 0:
        return None

    return {
        "score": {
            "total": score_total,
            "score": score,
            "pct": score / score_total * 100,
        },
        "completion": {
            "completed_count": completed_count,
            "total_count": total_count,
            "is_complete": total_count > 0 and completed_count >= total_count,
        },
    }


def _collect_flag_summary_run(
    action_space: str,
    observation_type: str,
    model_name: str,
    item: str,
    item_path: str,
    *,
    no_googledrive: bool = True,
) -> tuple[str, dict, bool] | None:
    """Collect the flag-summary payload for a single run directory.

    Completed, inactive runs are cached in _COMPLETED_RUN_SUMMARY_CACHE: their
    result.txt files cannot change again, so we scan them at most once ever
    instead of on every _FLAG_SUMMARY_CACHE TTL expiry.
    """
    args_file = os.path.join(item_path, "args.json")
    if not os.path.isfile(args_file):
        return None

    try:
        with open(args_file, "r") as f:
            run_args = json.load(f)
    except Exception:
        return None

    try:
        label = _classify_run_flags(run_args)
        is_active = len(get_currently_running_tasks(item_path)) > 0
        cache_key = (item_path, no_googledrive)
        cache_identity = _completed_run_summary_cache_identity(item_path)
        # Do not cache sidecar-less completed runs: directory metadata does not
        # reliably change when an existing result.txt is rewritten.
        if is_active:
            # A run can go from complete back to active (e.g. force-rerun of
            # specific tasks), so drop any stale cached summary.
            _COMPLETED_RUN_SUMMARY_CACHE.pop(cache_key, None)
        else:
            cached = _COMPLETED_RUN_SUMMARY_CACHE.get(cache_key)
            if cached is not None:
                cached_identity, cached_score = cached
                if cache_identity is not None and cached_identity == cache_identity:
                    return label, dict(cached_score), False
                _COMPLETED_RUN_SUMMARY_CACHE.pop(cache_key, None)

        sidecar_summary = (
            None
            if is_active
            else _collect_run_sidecar_summary(item_path, no_googledrive=no_googledrive)
        )
        if sidecar_summary is not None:
            run_score = sidecar_summary["score"]
            completion_meta = sidecar_summary["completion"]
        else:
            result_summary = _collect_run_result_summary(
                item_path,
                no_googledrive=no_googledrive,
            )
            if result_summary is None:
                return None
            run_score = result_summary["score"]
            completion_meta = result_summary["completion"]
        running_seconds = (
            compute_run_running_seconds(item_path)
            if completion_meta.get("is_complete")
            else 0
        )
        run_score["run_id"] = item
        run_score["running_seconds"] = running_seconds
        run_score.update(completion_meta)
        if (
            not is_active
            and completion_meta.get("is_complete")
            and cache_identity is not None
        ):
            _COMPLETED_RUN_SUMMARY_CACHE[cache_key] = (cache_identity, dict(run_score))
        return label, run_score, is_active
    except Exception:
        return None


def _get_flag_labels_for_config(config_path: str) -> dict[str, list[str]]:
    """Fast: classify every run by flag using only args.json (no result scanning).

    Returns {label: [run_id, ...]} — ~15 ms for 15 runs on NFS.
    """
    flag_runs: dict[str, list[str]] = {}
    try:
        items = os.listdir(config_path)
    except OSError:
        return flag_runs
    for item in items:
        item_path = os.path.join(config_path, item)
        if not is_run_id_name(item):
            continue
        args_file = os.path.join(item_path, "args.json")
        try:
            with open(args_file, "r") as f:
                run_args = json.load(f)
        except Exception:
            continue
        label = _classify_run_flags(run_args)
        flag_runs.setdefault(label, []).append(item)
    return flag_runs


def _normalize_flag_summary_run_ids(
    config_path: str,
    requested: str | None,
) -> tuple[str, ...] | None:
    """Normalize an optional run scope, retaining only existing run folders."""
    if requested is None:
        return None
    run_ids = {part.strip() for part in requested.split(",") if part.strip()}
    return tuple(
        sorted(
            run_id
            for run_id in run_ids
            if is_run_id_name(run_id)
            and os.path.basename(run_id) == run_id
            and os.path.isdir(os.path.join(config_path, run_id))
        )
    )


_ARG_FILTER_KEYS_FILE = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "arg_filter_keys.txt"
)
_ARG_FILTER_LEGACY_KEY_ALIASES = {
    "rollout_horizon": ("rollout_steps",),
}


def _parse_arg_filter_key_spec(line: str) -> dict[str, str] | None:
    """Parse one arg-filter config line.

    Supported forms:
      key
      key, default=value
      key, not_set=value
    """
    parts = [part.strip() for part in line.split(",") if part.strip()]
    if not parts:
        return None

    spec = {"key": parts[0], "not_set": "(not set)"}
    for option in parts[1:]:
        if "=" not in option:
            continue
        name, value = option.split("=", 1)
        option_name = name.strip()
        if option_name == "not_set":
            spec["not_set"] = value.strip()
        elif option_name == "default":
            spec["default"] = value.strip()
    return spec


def _load_arg_filter_keys(dataset=None) -> list[dict[str, str]]:
    """Read arg filter key specs from arg_filter_keys.txt."""
    try:
        with open(_ARG_FILTER_KEYS_FILE) as f:
            specs = []
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                spec = _parse_arg_filter_key_spec(line)
                if spec:
                    specs.append(spec)
    except OSError:
        return []
    return specs


def _is_scienceboard_run(run_args: dict) -> bool:
    dataset = str(run_args.get("dataset") or "").strip().lower()
    return dataset.replace("_", "").replace("-", "") == "scienceboard"


def _get_arg_filter_value(run_args: dict, key: str):
    """Return an arg-filter value, including legacy key aliases.

    ScienceBoard tasks use their own "steps" budget and ignore --max_steps
    unless --sb_flat_max_steps is set, so max_steps reads "default" there and
    the flat value (e.g. 20) on the step-budget ablation runs.
    """
    if (
        key == "max_steps"
        and _is_scienceboard_run(run_args)
        and not run_args.get("sb_flat_max_steps")
    ):
        return "default"
    value = run_args.get(key)
    if value is not None:
        return value
    for legacy_key in _ARG_FILTER_LEGACY_KEY_ALIASES.get(key, ()):
        legacy_value = run_args.get(legacy_key)
        if legacy_value is not None:
            return legacy_value
    return None


def _get_run_args_for_config(
    action_space: str,
    observation_type: str,
    model_name: str,
    config_path: str,
    allowed_keys: list[dict[str, str]],
) -> list[dict]:
    """Read args.json for every run and return [{run_id, args}, ...]."""
    runs = []
    try:
        items = os.listdir(config_path)
    except OSError:
        return runs
    for item in sorted(items):
        if not is_run_id_name(item):
            continue
        run_args = get_model_args(action_space, observation_type, model_name, item)
        if not isinstance(run_args, dict):
            continue
        # Include all allowed keys; use configured not_set fallback for missing/null values.
        filtered = {}
        for spec in allowed_keys:
            key = spec["key"]
            fallback = spec.get("not_set", "(not set)")
            v = _get_arg_filter_value(run_args, key)
            filtered[key] = str(v) if v is not None else fallback
        runs.append({"run_id": item, "args": filtered})
    return runs


def register_flag_summary_routes(app):
    """Register flag summary route handlers on the app."""

    @app.route("/api/run-args")
    def api_run_args():
        """Return arg keys, their distinct values, and per-run args for a config."""
        action_space = request.args.get("action_space")
        observation_type = request.args.get("observation_type")
        model_name = request.args.get("model_name")

        if not all([action_space, observation_type, model_name]):
            return jsonify({"keys": [], "runs": []})

        config_path = _config_results_path(action_space, observation_type, model_name)
        if not os.path.isdir(config_path):
            return jsonify({"keys": [], "runs": []})

        allowed_key_specs = _load_arg_filter_keys()
        if not allowed_key_specs:
            return jsonify({"keys": [], "runs": []})

        runs = _get_run_args_for_config(
            action_space,
            observation_type,
            model_name,
            config_path,
            allowed_key_specs,
        )

        # Build {key: set_of_values} across runs
        key_values: dict[str, set] = {}
        for r in runs:
            for k, v in r["args"].items():
                key_values.setdefault(k, set()).add(v)

        allowed_keys = [spec["key"] for spec in allowed_key_specs]
        present_keys = [k for k in allowed_keys if k in key_values]
        key_val_map = {k: sorted(key_values[k]) for k in present_keys}
        key_defaults = {
            spec["key"]: spec["default"]
            for spec in allowed_key_specs
            if spec["key"] in present_keys and spec.get("default") is not None
        }

        resp = jsonify(
            {
                "keys": present_keys,
                "key_values": key_val_map,
                "key_defaults": key_defaults,
                "runs": runs,
            }
        )
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    @app.route("/api/flag-labels")
    def api_flag_labels():
        """Fast endpoint: return just the flag labels and their run_ids (no scoring)."""
        action_space = request.args.get("action_space")
        observation_type = request.args.get("observation_type")
        model_name = request.args.get("model_name")

        if not all([action_space, observation_type, model_name]):
            return jsonify({"labels": []})

        config_path = _config_results_path(action_space, observation_type, model_name)
        if not os.path.isdir(config_path):
            return jsonify({"labels": []})

        flag_runs = _get_flag_labels_for_config(config_path)
        labels = [
            {
                "label": label,
                "n_runs": len(run_ids),
                "run_ids": sorted(run_ids, reverse=True),
            }
            for label, run_ids in sorted(flag_runs.items())
        ]
        resp = jsonify({"labels": labels})
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    @app.route("/api/flag-summary")
    def api_flag_summary():
        """Group all runs in a config by policy flags.

        Mean/std/time aggregates are computed from completed runs only, while
        the per-group run list still includes incomplete runs so the UI can
        keep showing them in the selector.
        """
        action_space = request.args.get("action_space")
        observation_type = request.args.get("observation_type")
        model_name = request.args.get("model_name")
        requested_run_ids = request.args.get("run_ids")
        no_googledrive = request.args.get(
            "no_googledrive", "1"
        ).strip().lower() not in (
            "0",
            "false",
            "no",
        )

        if not all([action_space, observation_type, model_name]):
            return jsonify({"groups": []})

        dataset = active_benchmark()
        config_path = _config_results_path(
            action_space, observation_type, model_name, dataset=dataset
        )
        if not os.path.isdir(config_path):
            return jsonify({"groups": []})

        run_ids = _normalize_flag_summary_run_ids(config_path, requested_run_ids)

        # Check cache (use short TTL; invalidate when run metadata changes).
        cache_key = (
            dataset,
            action_space,
            observation_type,
            model_name,
            no_googledrive,
            run_ids,
        )
        run_snapshot = _flag_summary_run_snapshot(config_path, run_ids)
        cached = _FLAG_SUMMARY_CACHE.get(cache_key)
        if cached is not None and run_snapshot is not None:
            cached_time, cached_payload, cached_is_volatile, cached_snapshot = cached
            ttl = (
                _FLAG_SUMMARY_CACHE_TTL_ACTIVE
                if cached_is_volatile
                else _FLAG_SUMMARY_CACHE_TTL_IDLE
            )
            if (
                cached_snapshot == run_snapshot[1]
                and ttl > 0
                and time.time() - cached_time < ttl
            ):
                resp = jsonify(cached_payload)
                resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                return resp

        # Collect runs grouped by flag label
        flag_runs: dict[str, list[dict]] = {}
        has_active_run = False
        run_dirs = run_snapshot[0] if run_snapshot is not None else []
        max_workers = min(_FLAG_SUMMARY_MAX_WORKERS, len(run_dirs) or 1)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for result in pool.map(
                lambda item: _collect_flag_summary_run(
                    action_space,
                    observation_type,
                    model_name,
                    item,
                    os.path.join(config_path, item),
                    no_googledrive=no_googledrive,
                ),
                run_dirs,
            ):
                if result is None:
                    continue
                label, run_score, is_active = result
                has_active_run = has_active_run or is_active
                flag_runs.setdefault(label, []).append(run_score)

        # Compute mean ± std for each group from completed runs only.
        groups = []
        for label, runs in sorted(flag_runs.items()):
            completed_runs = [r for r in runs if r.get("is_complete")]
            pcts = [r["pct"] for r in completed_runs]
            n = len(pcts)
            mean_pct = sum(pcts) / n if n else 0
            if n > 1:
                variance = sum((p - mean_pct) ** 2 for p in pcts) / (n - 1)
                std_pct = math.sqrt(variance)
            else:
                std_pct = 0.0
            total_running_seconds = sum(
                r.get("running_seconds", 0) for r in completed_runs
            )
            avg_running_seconds = total_running_seconds // n if n else 0
            groups.append(
                {
                    "label": label,
                    "n_runs": n,
                    "total_runs": len(runs),
                    "mean_pct": round(mean_pct, 1),
                    "std_pct": round(std_pct, 1),
                    "total_running_seconds": total_running_seconds,
                    "avg_running_seconds": avg_running_seconds,
                    "runs": [
                        {
                            "run_id": r["run_id"],
                            "score": round(r["score"], 1),
                            "total": r["total"],
                            "pct": round(r["pct"], 1),
                            "running_seconds": r.get("running_seconds", 0),
                            "completed_count": r.get("completed_count"),
                            "total_count": r.get("total_count"),
                            "is_complete": bool(r.get("is_complete")),
                        }
                        for r in sorted(runs, key=lambda x: x["pct"], reverse=True)
                    ],
                }
            )
        # Sort groups by mean_pct descending
        groups.sort(key=lambda g: g["mean_pct"], reverse=True)

        payload = {"groups": groups}
        is_volatile = (
            has_active_run
            or _payload_has_partial_completion(payload)
            or (run_snapshot is not None and not run_snapshot[2])
        )
        if run_snapshot is not None:
            if run_ids is not None and cache_key not in _FLAG_SUMMARY_CACHE:
                scoped_keys = [
                    key
                    for key in _FLAG_SUMMARY_CACHE
                    if len(key) > 5 and key[-1] is not None
                ]
                if scoped_keys and len(scoped_keys) >= _FLAG_SUMMARY_SCOPED_CACHE_MAX:
                    oldest_key = min(
                        scoped_keys,
                        key=lambda key: _FLAG_SUMMARY_CACHE[key][0],
                    )
                    _FLAG_SUMMARY_CACHE.pop(oldest_key, None)
            _FLAG_SUMMARY_CACHE[cache_key] = (
                time.time(),
                payload,
                is_volatile,
                run_snapshot[1],
            )

        resp = jsonify(payload)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp
