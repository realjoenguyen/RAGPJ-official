"""Aggregate running-time route and cache helpers."""

import json
import os
import time

from flask import jsonify, request

from state import (
    RUN_TIME_AGGREGATE_CACHE,
    RUN_TIME_AGGREGATE_CACHE_ACTIVE_TTL,
    RUN_TIME_AGGREGATE_CACHE_IDLE_TTL,
)
from runtime_utils import format_duration
from run_utils import (
    get_results_path,
    get_currently_running_tasks,
    get_worker_phase_counts,
    get_worker_provider_counts,
    get_run_start_timestamp,
    get_latest_session_start,
    get_run_runtime_from_logs,
    _get_cached_run_overview_payload,
    _store_cached_run_overview_payload,
    normalize_run_id,
)
from model_args import get_default_config, get_model_args

from routes.route_helpers import (
    _count_active_vms_by_host,
    _find_deferred_post_task_vms,
    _get_extra_host_infos,
    _get_monitor_host_info,
    _read_autoscaler_state,
)
from routes.timing_aggregate import (
    read_current_aws_instances,
    summarize_run_task_completion,
)
from routes.timing_aggregate_payload import build_aggregate_payload
from routes.timing_aggregate_scan import (
    scan_aggregate_task_timings,
    scan_completed_gt_rollout_state_counts,
)
from routes.timing_rollout_keys import (
    ROLLOUT_DISPLAY_KEYS as _ROLLOUT_DISPLAY_KEYS,
    ROLLOUT_SUB_KEYS as _ROLLOUT_SUB_KEYS,
)

MONITOR_AGGREGATE_INDEX_FILENAME = "monitor_aggregate_index.json"
# v2: completed-task walls fixed; ETA fields added.
_MONITOR_AGGREGATE_INDEX_VERSION = 2


def _aggregate_index_path(results_path: str) -> str:
    return os.path.join(results_path, MONITOR_AGGREGATE_INDEX_FILENAME)


def _file_fingerprint(path: str):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size}


def _aggregate_index_fingerprint(results_path: str) -> dict:
    return {
        "args": _file_fingerprint(os.path.join(results_path, "args.json")),
        "sessions": _file_fingerprint(os.path.join(results_path, "sessions.jsonl")),
    }


def _same_optional_float(left, right) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return abs(float(left) - float(right)) < 0.001
    except (TypeError, ValueError):
        return False


def _read_run_aggregate_index(
    results_path: str,
    *,
    no_googledrive: bool,
    since_ts: float,
    latest_session_start_epoch,
    fingerprint: dict,
) -> dict | None:
    try:
        with open(_aggregate_index_path(results_path), "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    if data.get("version") != _MONITOR_AGGREGATE_INDEX_VERSION:
        return None
    if data.get("fingerprint") != fingerprint:
        return None
    if data.get("active_tasks"):
        return None
    request_meta = data.get("request") or {}
    if bool(request_meta.get("no_googledrive")) != bool(no_googledrive):
        return None
    if not _same_optional_float(request_meta.get("since_ts", 0.0), since_ts):
        return None
    if not _same_optional_float(
        request_meta.get("latest_session_start_epoch"),
        latest_session_start_epoch,
    ):
        return None
    payload = data.get("payload")
    return payload if isinstance(payload, dict) else None


def _write_run_aggregate_index(
    results_path: str,
    *,
    no_googledrive: bool,
    since_ts: float,
    latest_session_start_epoch,
    fingerprint: dict,
    active_set,
    payload: dict,
) -> None:
    if active_set or not results_path or not os.path.isdir(results_path):
        return
    index_payload = {
        "version": _MONITOR_AGGREGATE_INDEX_VERSION,
        "updated_at": time.time(),
        "request": {
            "no_googledrive": bool(no_googledrive),
            "since_ts": float(since_ts or 0.0),
            "latest_session_start_epoch": latest_session_start_epoch,
        },
        "fingerprint": fingerprint,
        "active_tasks": [],
        "payload": payload,
    }
    path = _aggregate_index_path(results_path)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(index_payload, f, separators=(",", ":"))
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def _gt_rollout_payload_needs_state_counts(payload: dict) -> bool:
    if not isinstance(payload, dict) or not payload.get("gt_rollout_run"):
        return False
    if (
        "gt_rollout_total_states" not in payload
        or "gt_rollout_mismatch_states" not in payload
        or "gt_rollout_mismatch_state_percent" not in payload
    ):
        return True
    try:
        total_states = int(payload.get("gt_rollout_total_states") or 0)
        completed_tasks = payload.get("completed_tasks")
        completed_tasks = int(completed_tasks) if completed_tasks is not None else None
    except (TypeError, ValueError):
        return True
    return total_states <= 0 and (completed_tasks is None or completed_tasks > 0)


def _refresh_gt_rollout_state_counts_if_needed(
    payload: dict,
    *,
    model_args,
    results_path: str,
) -> dict:
    if not (
        isinstance(model_args, dict)
        and model_args.get("gt_rollout")
        and _gt_rollout_payload_needs_state_counts(payload)
        and os.path.isdir(results_path)
    ):
        return payload

    total_states, mismatch_states = scan_completed_gt_rollout_state_counts(results_path)
    refreshed = dict(payload)
    refreshed["gt_rollout_run"] = True
    refreshed["gt_rollout_total_states"] = total_states
    refreshed["gt_rollout_mismatch_states"] = mismatch_states
    refreshed["gt_rollout_mismatch_state_percent"] = (
        round((mismatch_states / total_states) * 100.0, 2) if total_states > 0 else None
    )
    return refreshed


def _refresh_indexed_aggregate_payload(
    payload: dict,
    *,
    model_args,
    results_path: str,
    run_id: str,
    active_set,
    worker_active_set,
    deferred_set,
) -> tuple[dict, list]:
    refreshed = dict(payload)
    active_vm_by_host = _count_active_vms_by_host(
        results_path,
        active_set,
        model_args=model_args if isinstance(model_args, dict) else None,
    )
    monitor_host_info = _get_monitor_host_info()
    extra_host_infos = _get_extra_host_infos(
        model_args,
        monitor_host_info,
        active_vm_by_host=active_vm_by_host,
    )
    refreshed["current_aws_instances"] = read_current_aws_instances(
        results_path, run_id
    )
    refreshed["active_vm_count"] = len(active_set)
    refreshed["active_worker_vm_count"] = len(worker_active_set)
    refreshed["deferred_vm_count"] = len(deferred_set)
    refreshed["worker_phase_counts"] = (
        get_worker_phase_counts(results_path) if os.path.isdir(results_path) else {}
    )
    refreshed["worker_provider_counts"] = (
        get_worker_provider_counts(results_path) if os.path.isdir(results_path) else {}
    )
    refreshed["active_vm_by_host"] = active_vm_by_host
    refreshed["monitor_host_info"] = monitor_host_info
    refreshed["extra_host_infos"] = extra_host_infos
    refreshed["autoscaler"] = _read_autoscaler_state(results_path)
    refreshed = _refresh_gt_rollout_state_counts_if_needed(
        refreshed,
        model_args=model_args,
        results_path=results_path,
    )
    return refreshed, extra_host_infos


def _handle_running_time_aggregate_request():
    """Aggregate running time, summed task wall time, and summed LLM time."""
    action_space = request.args.get("action_space")
    observation_type = request.args.get("observation_type")
    model_name = request.args.get("model_name")
    if not all((action_space, observation_type, model_name)):
        default_config = get_default_config()
        action_space = action_space or default_config["action_space"]
        observation_type = observation_type or default_config["observation_type"]
        model_name = model_name or default_config["model_name"]
    run_id = request.args.get("run_id")
    no_googledrive = request.args.get("no_googledrive", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    # Optional: only include tasks whose traj.jsonl was created after this
    # Unix timestamp.  Used to see stats for resumed runs only.
    # `since=latest` resolves to the latest sessions.jsonl start timestamp so
    # the browser can default to resume-session stats on its first request.
    since_ts_str = request.args.get("since", "").strip()
    since_latest = since_ts_str.lower() in ("latest", "resume", "session")
    since_ts = 0.0
    if since_ts_str and not since_latest:
        try:
            since_ts = float(since_ts_str)
        except ValueError:
            since_ts = 0.0
    run_id = normalize_run_id(run_id)

    results_path = get_results_path(action_space, observation_type, model_name, run_id)
    latest_session_start_epoch = (
        get_latest_session_start(results_path)
        if results_path and os.path.exists(results_path)
        else None
    )
    if since_latest and latest_session_start_epoch is not None:
        try:
            since_ts = float(latest_session_start_epoch)
        except (TypeError, ValueError):
            since_ts = 0.0
    model_args = get_model_args(action_space, observation_type, model_name, run_id)
    overlap_post_task_enabled = bool(
        isinstance(model_args, dict) and model_args.get("overlap_post_task")
    )
    rwom_run = bool(isinstance(model_args, dict) and model_args.get("rwom"))
    gt_rollout_run = bool(isinstance(model_args, dict) and model_args.get("gt_rollout"))
    _rp_for_cache = results_path if run_id else None
    _cache_worker_active_set = (
        get_currently_running_tasks(_rp_for_cache)
        if _rp_for_cache and os.path.isdir(_rp_for_cache)
        else set()
    )
    _cache_deferred_set = set()
    if overlap_post_task_enabled and _rp_for_cache and os.path.isdir(_rp_for_cache):
        _cache_deferred_set = _find_deferred_post_task_vms(
            _rp_for_cache, _cache_worker_active_set
        )
    _cache_active_set = _cache_worker_active_set | _cache_deferred_set
    _run_is_active = bool(_rp_for_cache and _cache_active_set)
    force_refresh = request.args.get("force_refresh", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    cache_key = (
        action_space,
        observation_type,
        model_name,
        run_id or "",
        bool(no_googledrive),
        since_ts,
    )
    if _rp_for_cache:
        cache_ttl = (
            RUN_TIME_AGGREGATE_CACHE_ACTIVE_TTL
            if _run_is_active
            else RUN_TIME_AGGREGATE_CACHE_IDLE_TTL
        )
    else:
        cache_ttl = 0
    if not force_refresh:
        cached_payload = _get_cached_run_overview_payload(
            RUN_TIME_AGGREGATE_CACHE,
            cache_key,
            cache_ttl,
            run_is_active=_run_is_active,
        )
        if cached_payload is not None:
            cached_payload = _refresh_gt_rollout_state_counts_if_needed(
                cached_payload,
                model_args=model_args,
                results_path=results_path,
            )
            return jsonify(cached_payload)

    if not os.path.exists(results_path):
        return jsonify(
            {
                "running_time": None,
                "wall_time": None,
                "llm_time": None,
                "total_llm_tokens": None,
                "llm_inspected_tasks": None,
                "llm_inspected_total_tasks": None,
                "current_aws_instances": None,
                "message": "No results found",
            }
        )

    aggregate_index_fingerprint = _aggregate_index_fingerprint(results_path)
    if not force_refresh and run_id and not _run_is_active:
        indexed_payload = _read_run_aggregate_index(
            results_path,
            no_googledrive=no_googledrive,
            since_ts=since_ts,
            latest_session_start_epoch=latest_session_start_epoch,
            fingerprint=aggregate_index_fingerprint,
        )
        if indexed_payload is not None:
            indexed_payload, indexed_extra_host_infos = (
                _refresh_indexed_aggregate_payload(
                    indexed_payload,
                    model_args=model_args,
                    results_path=results_path,
                    run_id=run_id,
                    active_set=set(),
                    worker_active_set=set(),
                    deferred_set=set(),
                )
            )
            indexed_remote_host_probe_pending = any(
                isinstance(info, dict) and info.get("pending")
                for info in indexed_extra_host_infos
            )
            if not indexed_remote_host_probe_pending:
                _store_cached_run_overview_payload(
                    RUN_TIME_AGGREGATE_CACHE,
                    cache_key,
                    cache_ttl,
                    indexed_payload,
                    run_is_active=_run_is_active,
                )
            return jsonify(indexed_payload)

    scan_context = scan_aggregate_task_timings(
        results_path=results_path,
        run_id=run_id,
        since_ts=since_ts,
        model_args=model_args,
        overlap_post_task_enabled=overlap_post_task_enabled,
        rwom_run=rwom_run,
        gt_rollout_run=gt_rollout_run,
        worker_active_set_override=_cache_worker_active_set if run_id else None,
        deferred_set_override=_cache_deferred_set if run_id else None,
    )
    if scan_context.get("_error"):
        return jsonify({"running_time": None, "error": scan_context["_error"]})

    payload_context = {
        "_ROLLOUT_SUB_KEYS": _ROLLOUT_SUB_KEYS,
        "_ROLLOUT_DISPLAY_KEYS": _ROLLOUT_DISPLAY_KEYS,
        "_count_active_vms_by_host": _count_active_vms_by_host,
        "_get_extra_host_infos": _get_extra_host_infos,
        "_get_monitor_host_info": _get_monitor_host_info,
        "_read_autoscaler_state": _read_autoscaler_state,
        "format_duration": format_duration,
        "get_run_runtime_from_logs": get_run_runtime_from_logs,
        "get_run_start_timestamp": get_run_start_timestamp,
        "get_worker_phase_counts": get_worker_phase_counts,
        "get_worker_provider_counts": get_worker_provider_counts,
        "gt_rollout_run": gt_rollout_run,
        "latest_session_start_epoch": latest_session_start_epoch,
        "model_args": model_args,
        "no_googledrive": no_googledrive,
        "os": os,
        "read_current_aws_instances": read_current_aws_instances,
        "results_path": results_path,
        "run_id": run_id,
        "rwom_run": rwom_run,
        "since_ts": since_ts,
        "summarize_run_task_completion": summarize_run_task_completion,
        "time": time,
    }
    payload_context.update(scan_context)
    payload, extra_host_infos = build_aggregate_payload(payload_context)
    remote_host_probe_pending = any(
        isinstance(info, dict) and info.get("pending") for info in extra_host_infos
    )
    if run_id and not _run_is_active:
        _write_run_aggregate_index(
            results_path,
            no_googledrive=no_googledrive,
            since_ts=since_ts,
            latest_session_start_epoch=latest_session_start_epoch,
            fingerprint=aggregate_index_fingerprint,
            active_set=scan_context["active_set"],
            payload=payload,
        )
    if not remote_host_probe_pending:
        _store_cached_run_overview_payload(
            RUN_TIME_AGGREGATE_CACHE,
            cache_key,
            cache_ttl,
            payload,
            run_is_active=_run_is_active,
        )
    return jsonify(payload)
