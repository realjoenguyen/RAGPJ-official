"""Active-VM and running-time route helpers."""

from __future__ import annotations

import os
import time
from datetime import datetime

from flask import jsonify, request

from model_args import get_default_config
from routes.route_helpers import (
    _count_active_vms_by_host,
    _find_deferred_post_task_vms,
    _read_autoscaler_state,
)
from run_utils import (
    _get_cached_run_overview_payload,
    _parse_run_id_timestamp,
    _store_cached_run_overview_payload,
    get_currently_running_tasks,
    get_effective_run_runtime,
    get_latest_run_path,
    get_results_path,
    get_worker_phase_counts,
    get_worker_provider_counts,
)
from state import (
    RUN_TIME_CACHE,
    RUN_TIME_CACHE_ACTIVE_TTL,
    RUN_TIME_CACHE_IDLE_TTL,
)


def _parse_num_envs(model_args):
    if not isinstance(model_args, dict):
        return None
    raw = model_args.get("num_envs")
    if raw is None:
        return None
    try:
        return int(raw) if isinstance(raw, (int, float)) else int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _build_active_vm_payload(results_path: str, run_id: str | None, model_args) -> dict:
    """Build active-VM status without scanning traj files or sampling host pressure."""
    vm_results_path = results_path
    if not run_id:
        latest_run_path = get_latest_run_path(results_path)
        if latest_run_path:
            vm_results_path = latest_run_path

    if os.path.isdir(vm_results_path):
        worker_active_set = get_currently_running_tasks(vm_results_path)
    else:
        worker_active_set = set()

    deferred_set: set = set()
    overlap_post_task_enabled = bool(
        isinstance(model_args, dict) and model_args.get("overlap_post_task")
    )
    if overlap_post_task_enabled and os.path.isdir(vm_results_path):
        deferred_set = _find_deferred_post_task_vms(vm_results_path, worker_active_set)

    active_set = worker_active_set | deferred_set
    model_args_payload = model_args if isinstance(model_args, dict) else {}
    return {
        "num_envs": _parse_num_envs(model_args),
        "active_vm_count": len(active_set),
        "active_worker_vm_count": len(worker_active_set),
        "deferred_vm_count": len(deferred_set),
        "worker_phase_counts": get_worker_phase_counts(vm_results_path)
        if os.path.isdir(vm_results_path)
        else {},
        "worker_provider_counts": get_worker_provider_counts(vm_results_path)
        if os.path.isdir(vm_results_path)
        else {},
        "active_vm_by_host": _count_active_vms_by_host(
            vm_results_path,
            active_set,
            model_args=model_args_payload,
        )
        if os.path.isdir(vm_results_path)
        else {},
        "autoscaler": _read_autoscaler_state(results_path),
        "model_args": model_args_payload,
    }


def _handle_running_time_request():
    """Get the running time for the current configuration"""
    action_space = request.args.get("action_space")
    observation_type = request.args.get("observation_type")
    model_name = request.args.get("model_name")
    if not all((action_space, observation_type, model_name)):
        default_config = get_default_config()
        action_space = action_space or default_config["action_space"]
        observation_type = observation_type or default_config["observation_type"]
        model_name = model_name or default_config["model_name"]
    run_id = request.args.get("run_id")

    results_path = get_results_path(action_space, observation_type, model_name, run_id)
    rp_for_cache = results_path if run_id else None
    run_is_active = bool(rp_for_cache and get_currently_running_tasks(rp_for_cache))
    force_refresh = request.args.get("force_refresh", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    cache_key = (action_space, observation_type, model_name, run_id or "")
    cache_ttl = (
        (RUN_TIME_CACHE_ACTIVE_TTL if run_is_active else RUN_TIME_CACHE_IDLE_TTL)
        if rp_for_cache
        else 0
    )
    if not force_refresh:
        cached_payload = _get_cached_run_overview_payload(
            RUN_TIME_CACHE, cache_key, cache_ttl, run_is_active=run_is_active
        )
        if cached_payload is not None:
            return jsonify(cached_payload)

    if not os.path.exists(results_path):
        return jsonify(
            {
                "running_time": None,
                "start_time": None,
                "run_id": run_id,
                "message": "No results found",
            }
        )

    now = time.time()
    runtime = get_effective_run_runtime(results_path, now=now)
    if runtime is None:
        return jsonify(
            {
                "running_time": None,
                "run_id": run_id,
                "message": "No trajectory files found",
            }
        )

    start_time = runtime.get("earliest_start")
    latest_update = runtime.get("latest_update")
    running_seconds = int(runtime.get("running_seconds") or 0)
    hours = running_seconds // 3600
    minutes = (running_seconds % 3600) // 60
    seconds = running_seconds % 60

    if hours > 0:
        running_time_str = f"{hours}h {minutes}m {seconds}s"
    elif minutes > 0:
        running_time_str = f"{minutes}m {seconds}s"
    else:
        running_time_str = f"{seconds}s"

    display_start = _parse_run_id_timestamp(run_id) if run_id else None
    start_time_str = datetime.fromtimestamp(
        display_start if display_start is not None else start_time
    ).strftime("%Y-%m-%d %H:%M:%S")
    last_update_ts = latest_update if latest_update is not None else now
    last_update_str = datetime.fromtimestamp(last_update_ts).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    payload = {
        "running_time": running_time_str,
        "running_seconds": running_seconds,
        "start_time": start_time_str,
        "last_update": last_update_str,
        "run_id": run_id,
    }
    _store_cached_run_overview_payload(
        RUN_TIME_CACHE, cache_key, cache_ttl, payload, run_is_active=run_is_active
    )
    return jsonify(payload)
