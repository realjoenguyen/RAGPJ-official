"""Run API routes: /api/active-runs, /api/available-runs, /api/delete-run,
/api/refresh-run-completion-cache
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor

from flask import copy_current_request_context, jsonify, request
from host_utils import _normalize_host_label

from state import (
    BENCHMARKS,
    active_benchmark,
    RESULTS_BASE_PATH,
    benchmark_base,
    RUN_COMPLETION_CACHE,
    save_run_completion_cache,
)
from run_utils import (
    get_results_path,
    clear_run_completion_summary_index,
    get_run_completion_summary_cached,
    get_run_completion_summary_sidecar,
    MONITOR_BRIEF_INDEX_FILENAME,
    get_trash_path_for_run,
    get_currently_running_tasks,
    get_active_worker_snapshot,
    get_latest_session_start,
    has_worker_task_markers,
    is_run_dir_entry,
    is_run_id_name,
    run_dir_entry_mtime,
    _parse_run_id_timestamp,
    _clear_run_overview_caches,
)

# Cache: key -> (timestamp, payload)
_AVAILABLE_RUNS_CACHE: dict[tuple, tuple[float, list]] = {}
_AVAILABLE_RUNS_CACHE_LOCK = threading.RLock()
_AVAILABLE_RUNS_CACHE_TTL_ACTIVE = int(
    os.getenv("MONITOR_AVAILABLE_RUNS_CACHE_TTL_ACTIVE", "60")
)  # seconds when a run is active
_AVAILABLE_RUNS_CACHE_TTL_IDLE = int(
    os.getenv("MONITOR_AVAILABLE_RUNS_CACHE_TTL_IDLE", "300")
)  # seconds when idle
_AVAILABLE_RUNS_CACHE_MAXSIZE = int(
    os.getenv("MONITOR_AVAILABLE_RUNS_CACHE_MAXSIZE", "64")
)
# scan_root -> (scan_time, payload), independently retained for every scope.
_ACTIVE_RUNS_CACHE: dict[str, tuple[float, list]] = {}
_ACTIVE_RUNS_CACHE_TTL = int(os.getenv("MONITOR_ACTIVE_RUNS_CACHE_TTL", "15"))
# Base dirs with a background rescan in flight. A stale cache is served at once
# while one rescan refreshes it, so a slow scan never blocks a page load.
_ACTIVE_RUNS_REFRESHING: set[str] = set()
_ACTIVE_RUNS_REFRESH_LOCK = threading.Lock()
# Unique scan tokens prevent refreshes from overwriting newer scans or
# republishing results after a cache clear (e.g. a run delete).
_ACTIVE_RUNS_GENERATION = 0
_ACTIVE_RUNS_SCOPE_GENERATIONS: dict[str, int] = {}
_ACTIVE_RUNS_PUBLISH_LOCK = threading.Lock()

_DELETE_RUN_CHILD_CODE = r"""
import glob
import os
import shutil
import sys

source, destination, remove_worker_markers = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
if remove_worker_markers:
    for marker_path in glob.glob(os.path.join(source, "worker_*_task.json")):
        try:
            os.remove(marker_path)
        except OSError:
            pass
shutil.move(source, destination)
"""


def _start_run_trash_move(
    results_path: str,
    final_trash_path: str,
    *,
    remove_worker_markers: bool = False,
    wait_timeout_s: float = 0.05,
) -> subprocess.Popen:
    """Move a run to trash in a child so stuck filesystem I/O cannot trap monitor."""
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _DELETE_RUN_CHILD_CODE,
            results_path,
            final_trash_path,
            "1" if remove_worker_markers else "0",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )
    try:
        returncode = proc.wait(timeout=wait_timeout_s)
    except subprocess.TimeoutExpired:
        return proc
    if returncode != 0:
        raise RuntimeError(f"trash move child exited with code {returncode}")
    return proc


def _run_has_partial_summary(run: dict) -> bool:
    completed = run.get("completed_count") if isinstance(run, dict) else None
    total = run.get("total_count") if isinstance(run, dict) else None
    return (
        isinstance(completed, int)
        and isinstance(total, int)
        and total > 0
        and completed < total
    )


def _available_runs_cache_ttl(payload: list) -> int:
    # A partial run (completed < total) used to force TTL=0 (uncacheable), which
    # made every poll + cache-warmer pass recompute the active run's count via a
    # full per-task Lustre stat sweep — slow and, because the sweep is
    # non-atomic, flaky. Cache active/partial runs at the active TTL instead so
    # the sweep runs at most once per window; the server-side monotonic floor in
    # get_run_completed_count_cached keeps the count from moving backward.
    has_active = any(r.get("is_running") for r in payload)
    has_partial = any(_run_has_partial_summary(run) for run in payload)
    has_stale_sidecar = any(
        isinstance(run, dict) and run.get("_completion_summary_stale") is True
        for run in payload
    )
    return (
        _AVAILABLE_RUNS_CACHE_TTL_ACTIVE
        if (has_active or has_partial or has_stale_sidecar)
        else _AVAILABLE_RUNS_CACHE_TTL_IDLE
    )


def _public_run_payload(payload: list) -> list:
    """Remove internal cache markers before returning run-list JSON."""
    public_payload = []
    for item in payload:
        if not isinstance(item, dict):
            public_payload.append(item)
            continue
        public_item = {
            key: value for key, value in item.items() if not key.startswith("_")
        }
        if item.get("_completion_summary_stale") is True:
            public_item.pop("completed_count", None)
            public_item.pop("total_count", None)
            public_item["completion_summary_stale"] = True
        public_payload.append(public_item)
    return public_payload


def _refresh_cached_partial_run_counts(
    payload: list, *, validated_run_ids: set[str] | None = None
) -> tuple[list, bool]:
    """Promote cached partial run-list counts from cheap sidecar summaries.

    Partial available-runs payloads are cached briefly to avoid repeated full
    result-tree scans. If a run finishes during that TTL, the run-level
    monitor_brief_index.json sidecar can already have the final count while the
    cached payload still says e.g. 352/360. Refresh upward from valid sidecars;
    remove cached counts when a present brief sidecar is stale.
    """
    if not isinstance(payload, list):
        return payload, False

    validated_run_ids = set(validated_run_ids or ())
    refreshed: list | None = None
    for index, run in enumerate(payload):
        run_id = run.get("run_id") if isinstance(run, dict) else None
        targeted_summary = run_id in validated_run_ids
        has_stale_marker = (
            isinstance(run, dict) and run.get("_completion_summary_stale") is True
        )
        if (
            not _run_has_partial_summary(run)
            and not has_stale_marker
            and not targeted_summary
        ):
            continue
        run_path = run.get("path") if isinstance(run, dict) else None
        if not isinstance(run_path, str) or not run_path:
            continue
        summary = get_run_completion_summary_sidecar(
            run_path,
            no_googledrive=True,
            verify_result_mtimes=targeted_summary,
        )
        if (
            summary is not None
            and _run_has_partial_summary(summary)
            and not targeted_summary
        ):
            summary = None
        if summary is None:
            brief_index_path = os.path.join(run_path, MONITOR_BRIEF_INDEX_FILENAME)
            is_known_stale = targeted_summary or (
                os.path.isfile(brief_index_path)
                and (_run_has_partial_summary(run) or has_stale_marker)
            )
            if is_known_stale:
                next_run = dict(run)
                next_run.pop("completed_count", None)
                next_run.pop("total_count", None)
                next_run["_completion_summary_stale"] = True
                if next_run != run:
                    if refreshed is None:
                        refreshed = [
                            dict(item) if isinstance(item, dict) else item
                            for item in payload
                        ]
                    refreshed[index] = next_run
            continue
        completed = summary.get("completed_count")
        total = summary.get("total_count")
        if not isinstance(completed, int) or not isinstance(total, int) or total <= 0:
            continue
        current_completed = run.get("completed_count")
        current_total = run.get("total_count")
        if (
            isinstance(current_completed, int)
            and isinstance(current_total, int)
            and completed == current_completed
            and total == current_total
            and not has_stale_marker
        ):
            continue
        if (
            run.get("is_running") is True
            and isinstance(current_completed, int)
            and completed < current_completed
            and total == current_total
            and not has_stale_marker
        ):
            continue

        if refreshed is None:
            refreshed = [
                dict(item) if isinstance(item, dict) else item for item in payload
            ]
        refreshed[index]["completed_count"] = completed
        refreshed[index]["total_count"] = total
        refreshed[index].pop("_completion_summary_stale", None)

    return (refreshed, True) if refreshed is not None else (payload, False)


def _truthy_query_arg(value: str | None, *, default: bool = True) -> bool:
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _int_query_arg(value: str | None) -> int | None:
    if value is None or value.strip() == "":
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _csv_query_arg(value: str | None, *, limit: int = 32) -> list[str]:
    if value is None:
        return []
    out = []
    seen = set()
    for raw in value.split(","):
        item = raw.strip()
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
        if len(out) >= limit:
            break
    return out


def _clear_available_runs_cache(
    action_space: str, observation_type: str, model_name: str
) -> None:
    prefix = (action_space, observation_type, model_name)
    with _AVAILABLE_RUNS_CACHE_LOCK:
        for key in list(_AVAILABLE_RUNS_CACHE.keys()):
            if key[:3] == prefix:
                _AVAILABLE_RUNS_CACHE.pop(key, None)


def _store_available_runs_cache(cache_key: tuple, payload: list) -> None:
    with _AVAILABLE_RUNS_CACHE_LOCK:
        _AVAILABLE_RUNS_CACHE[cache_key] = (_time.time(), payload)
        maxsize = max(1, _AVAILABLE_RUNS_CACHE_MAXSIZE)
        while len(_AVAILABLE_RUNS_CACHE) > maxsize:
            oldest_key = min(
                _AVAILABLE_RUNS_CACHE,
                key=lambda key: _AVAILABLE_RUNS_CACHE[key][0],
            )
            _AVAILABLE_RUNS_CACHE.pop(oldest_key, None)


def _clear_active_runs_cache() -> None:
    with _ACTIVE_RUNS_PUBLISH_LOCK:
        _ACTIVE_RUNS_CACHE.clear()
        _ACTIVE_RUNS_SCOPE_GENERATIONS.clear()


def _clear_configs_cache() -> None:
    import routes.config_api as _config_api_mod

    cache = getattr(_config_api_mod, "_CONFIGS_CACHE", None)
    if isinstance(cache, dict):
        cache.clear()
    else:
        _config_api_mod._CONFIGS_CACHE = {}


def _read_active_run_args(run_path: str) -> dict:
    args_file = os.path.join(run_path, "args.json")
    try:
        with open(args_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def _run_list_sort_timestamp(
    run_id: str, run_path: str, fallback: float
) -> tuple[float, float | None]:
    """Return Select Run sort timestamp and latest session start if available."""
    latest_session_start = get_latest_session_start(run_path)
    if latest_session_start is not None:
        try:
            session_start = float(latest_session_start)
            return session_start, session_start
        except (TypeError, ValueError):
            pass

    parsed_start = _parse_run_id_timestamp(run_id)
    if parsed_start is not None:
        return float(parsed_start), None

    return float(fallback or 0.0), None


def _classify_active_run_flag(model_args: dict | None) -> str:
    if not isinstance(model_args, dict):
        return "vanilla"
    try:
        from routes.flag_summary import _classify_run_flags

        return _classify_run_flags(model_args)
    except Exception:
        return "vanilla"


def _active_run_arg_filters(model_args: dict | None, dataset=None) -> dict[str, str]:
    if not isinstance(model_args, dict):
        return {}
    try:
        from routes.flag_summary import _get_arg_filter_value, _load_arg_filter_keys

        filters = {}
        for spec in _load_arg_filter_keys(dataset):
            key = spec.get("key")
            if not key:
                continue
            fallback = spec.get("not_set", "(not set)")
            value = _get_arg_filter_value(model_args, key)
            filters[key] = str(value) if value is not None else fallback
        return filters
    except Exception:
        return {}


def _append_active_run_rows(active_runs: list[dict], base_run: dict) -> None:
    active_hosts = base_run.get("active_hosts")
    if not isinstance(active_hosts, dict) or not active_hosts:
        active_runs.append(base_run)
        return

    host_rows = [
        (str(host), int(count))
        for host, count in active_hosts.items()
        if str(host).strip() and int(count) > 0
    ]
    if not host_rows:
        active_runs.append(base_run)
        return

    host_rows.sort(key=lambda item: (-item[1], item[0]))
    for host, count in host_rows:
        row = dict(base_run)
        row["active_host"] = host
        row["active_task_count"] = count
        active_runs.append(row)


def _refresh_active_runs_in_background(base_path: str) -> None:
    with _ACTIVE_RUNS_REFRESH_LOCK:
        if base_path in _ACTIVE_RUNS_REFRESHING:
            return
        _ACTIVE_RUNS_REFRESHING.add(base_path)

    generation = _ACTIVE_RUNS_SCOPE_GENERATIONS.get(base_path)

    # Preserve the requested benchmark scope for the background scan.
    @copy_current_request_context
    def work():
        try:
            runs = _scan_active_runs()
            with _ACTIVE_RUNS_PUBLISH_LOCK:
                if generation is not None and generation == _ACTIVE_RUNS_SCOPE_GENERATIONS.get(base_path):
                    _ACTIVE_RUNS_CACHE[base_path] = (_time.time(), runs)
        except Exception as exc:
            print(f"Error refreshing active runs: {exc}")
        finally:
            with _ACTIVE_RUNS_REFRESH_LOCK:
                _ACTIVE_RUNS_REFRESHING.discard(base_path)

    threading.Thread(target=work, daemon=True).start()


def _scan_active_runs() -> list[dict]:
    datasets = BENCHMARKS if request.args.get("scope") == "all" else [active_benchmark()]
    runs = [run for dataset in datasets for run in _scan_benchmark_active_runs(dataset)]
    runs.sort(key=lambda run: run.get("mtime", 0), reverse=True)
    return runs


def _scan_benchmark_active_runs(dataset: str) -> list[dict]:
    active_runs: list[dict] = []
    active_runs_by_real_path: dict[str, dict] = {}
    candidates: list[tuple] = []
    base_path = benchmark_base(RESULTS_BASE_PATH, dataset)
    if not os.path.isdir(base_path):
        return active_runs

    try:
        with os.scandir(base_path) as action_entries:
            for action_entry in action_entries:
                if not action_entry.is_dir():
                    continue
                action_space = action_entry.name
                with os.scandir(action_entry.path) as obs_entries:
                    for obs_entry in obs_entries:
                        if not obs_entry.is_dir():
                            continue
                        observation_type = obs_entry.name
                        with os.scandir(obs_entry.path) as model_entries:
                            for model_entry in model_entries:
                                if not model_entry.is_dir():
                                    continue
                                model_name = model_entry.name
                                try:
                                    with os.scandir(model_entry.path) as run_entries:
                                        for run_entry in run_entries:
                                            if not is_run_dir_entry(run_entry):
                                                continue
                                            run_path = run_entry.path
                                            if not has_worker_task_markers(run_path):
                                                continue
                                            candidates.append(
                                                (
                                                    action_space,
                                                    observation_type,
                                                    model_name,
                                                    run_entry,
                                                )
                                            )
                                except OSError:
                                    continue
    except OSError as exc:
        print(f"Error scanning active runs: {exc}")

    def _snapshot(candidate):
        try:
            return get_active_worker_snapshot(candidate[3].path)
        except OSError:
            return set(), {}

    # Remote runs need one ssh PID probe each (~1s); probe them concurrently.
    with ThreadPoolExecutor(max_workers=min(16, len(candidates) or 1)) as pool:
        snapshots = list(pool.map(_snapshot, candidates))
    for (action_space, observation_type, model_name, run_entry), (
        active_tasks,
        active_hosts,
    ) in zip(candidates, snapshots):
        run_path = run_entry.path
        real_run_path = os.path.realpath(run_path)
        if not active_tasks:
            continue
        model_args = _read_active_run_args(run_path)
        flag_label = _classify_active_run_flag(
            model_args
        )
        arg_filters = _active_run_arg_filters(
            model_args, dataset
        )
        batch_command_key = ""
        server = ""
        if isinstance(model_args, dict):
            batch_command_key = str(
                model_args.get("batch_command_key")
                or ""
            ).strip()
            # ssh alias (vmhost2), not hostname (himeji)
            server = (
                _normalize_host_label(
                    str(
                        model_args.get("current_server")
                        or model_args.get("server")
                        or ""
                    )
                )
                or ""
            )
        base_run = {
            "dataset": dataset,
            "action_space": action_space,
            "observation_type": observation_type,
            "model_name": model_name,
            "run_id": run_entry.name,
            "timestamp": run_entry.name.replace(
                "run_", "", 1
            ),
            "path": run_path,
            "mtime": run_dir_entry_mtime(run_entry),
            "is_running": True,
            "active_task_count": len(active_tasks),
            "active_hosts": active_hosts,
            "batch_command_key": batch_command_key,
            "flag_label": flag_label,
            "arg_filters": arg_filters,
            "server": server,
        }
        existing = active_runs_by_real_path.get(
            real_run_path
        )
        if existing is None or (
            os.path.islink(existing.get("path", ""))
            and not os.path.islink(run_path)
        ):
            active_runs_by_real_path[
                real_run_path
            ] = base_run

    for run in active_runs_by_real_path.values():
        _append_active_run_rows(active_runs, run)

    return active_runs


def register_run_api_routes(app):
    """Register run API route handlers on the app."""

    @app.route("/api/active-runs")
    def api_active_runs():
        """Return active runs across configs; scope=all includes every benchmark."""
        global _ACTIVE_RUNS_GENERATION
        force_refresh = _truthy_query_arg(
            request.args.get("force_refresh"), default=False
        )
        scan_enabled = _truthy_query_arg(request.args.get("scan"), default=True)
        base_path = (
            RESULTS_BASE_PATH if request.args.get("scope") == "all"
            else benchmark_base(RESULTS_BASE_PATH)
        )
        cached = _ACTIVE_RUNS_CACHE.get(base_path)
        if cached is not None and not force_refresh:
            cached_time, cached_payload = cached
            stale = _time.time() - cached_time >= _ACTIVE_RUNS_CACHE_TTL
            if stale and scan_enabled:
                _refresh_active_runs_in_background(base_path)
            resp = jsonify(cached_payload)
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp

        if not scan_enabled:
            resp = jsonify([])
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp

        with _ACTIVE_RUNS_PUBLISH_LOCK:
            _ACTIVE_RUNS_GENERATION += 1  # an older background scan must not overwrite this
            generation = _ACTIVE_RUNS_GENERATION
            _ACTIVE_RUNS_SCOPE_GENERATIONS[base_path] = generation
        runs = _scan_active_runs()
        with _ACTIVE_RUNS_PUBLISH_LOCK:
            if generation == _ACTIVE_RUNS_SCOPE_GENERATIONS.get(base_path):
                _ACTIVE_RUNS_CACHE[base_path] = (_time.time(), runs)
        resp = jsonify(runs)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    @app.route("/api/available-runs")
    def api_available_runs():
        """Get all available run timestamps within a specific configuration"""
        runs = []

        action_space = request.args.get("action_space")
        observation_type = request.args.get("observation_type")
        model_name = request.args.get("model_name")
        include_summary = _truthy_query_arg(request.args.get("summary"), default=True)
        force_refresh = _truthy_query_arg(
            request.args.get("force_refresh"), default=False
        )
        summary_limit = _int_query_arg(request.args.get("summary_limit"))
        explicit_summary_run_ids = set(
            _csv_query_arg(request.args.get("summary_run_ids"))
        )

        if not all([action_space, observation_type, model_name]):
            return jsonify([])

        config_path = os.path.join(
            benchmark_base(RESULTS_BASE_PATH),
            action_space,
            observation_type,
            model_name,
        )

        # Check cache
        cache_key = (
            action_space,
            observation_type,
            model_name,
            include_summary,
            summary_limit if include_summary else None,
            tuple(sorted(explicit_summary_run_ids)) if include_summary else None,
        )
        stale_cached_summary_run_ids: set[str] = set()
        with _AVAILABLE_RUNS_CACHE_LOCK:
            cached = _AVAILABLE_RUNS_CACHE.get(cache_key)
        if cached is not None and not force_refresh:
            cached_time, cached_payload = cached
            ttl = _available_runs_cache_ttl(cached_payload)
            if ttl > 0 and _time.time() - cached_time < ttl:
                original_cached_payload = cached_payload
                cached_validation_run_ids = set(explicit_summary_run_ids)
                if include_summary and summary_limit is not None:
                    cached_validation_run_ids.update(
                        item.get("run_id")
                        for item in cached_payload[:summary_limit]
                        if isinstance(item, dict)
                        and item.get("run_id")
                    )
                cached_payload, refreshed_counts = _refresh_cached_partial_run_counts(
                    cached_payload,
                    validated_run_ids=cached_validation_run_ids,
                )
                stale_cached_count_removed = False
                if refreshed_counts:
                    refreshed_by_run_id = {
                        item.get("run_id"): item
                        for item in cached_payload
                        if isinstance(item, dict) and item.get("run_id")
                    }
                    stale_cached_count_removed = any(
                        isinstance(item, dict)
                        and item.get("run_id")
                        and (
                            (
                                item.get("_completion_summary_stale") is True
                                and refreshed_by_run_id.get(item.get("run_id"), {}).get(
                                    "_completion_summary_stale"
                                )
                                is True
                            )
                            or (
                                isinstance(item.get("completed_count"), int)
                                and not isinstance(
                                    refreshed_by_run_id.get(item.get("run_id"), {}).get(
                                        "completed_count"
                                    ),
                                    int,
                                )
                            )
                        )
                        for item in original_cached_payload
                    )
                    stale_cached_summary_run_ids.update(
                        item.get("run_id")
                        for item in original_cached_payload
                        if isinstance(item, dict)
                        and item.get("run_id")
                        and (
                            (
                                item.get("_completion_summary_stale") is True
                                and refreshed_by_run_id.get(item.get("run_id"), {}).get(
                                    "_completion_summary_stale"
                                )
                                is True
                            )
                            or (
                                isinstance(item.get("completed_count"), int)
                                and not isinstance(
                                    refreshed_by_run_id.get(item.get("run_id"), {}).get(
                                        "completed_count"
                                    ),
                                    int,
                                )
                            )
                        )
                    )

                if refreshed_counts and not stale_cached_count_removed:
                    _store_available_runs_cache(cache_key, cached_payload)
                if not stale_cached_count_removed:
                    resp = jsonify(_public_run_payload(cached_payload))
                    resp.headers["Cache-Control"] = (
                        "no-cache, no-store, must-revalidate"
                    )
                    return resp
                if not include_summary:
                    # Keep the short-lived internal marker so the next fast
                    # poll can notice when the sidecar becomes authoritative.
                    _store_available_runs_cache(cache_key, cached_payload)
                    resp = jsonify(_public_run_payload(cached_payload))
                    resp.headers["Cache-Control"] = (
                        "no-cache, no-store, must-revalidate"
                    )
                    return resp
                # A full summary response must not return a row with its
                # count removed: the frontend intentionally preserves counts
                # from the preceding fast response while the summary request
                # is in flight. Fall through to recompute the stale row.
                with _AVAILABLE_RUNS_CACHE_LOCK:
                    _AVAILABLE_RUNS_CACHE.pop(cache_key, None)

        if os.path.exists(config_path):
            try:
                run_dirs = []
                with os.scandir(config_path) as entries:
                    for entry in entries:
                        if not is_run_dir_entry(entry):
                            continue
                        mtime = run_dir_entry_mtime(entry)
                        latest_update, latest_session_start = _run_list_sort_timestamp(
                            entry.name,
                            entry.path,
                            mtime,
                        )
                        is_running = has_worker_task_markers(entry.path)
                        run_dirs.append(
                            (
                                entry.name,
                                entry.path,
                                mtime,
                                latest_update,
                                latest_session_start,
                                is_running,
                            )
                        )

                run_dirs.sort(key=lambda x: x[3], reverse=True)
                summary_run_ids = None
                if include_summary and (
                    summary_limit is not None or explicit_summary_run_ids
                ):
                    summary_run_ids = set(explicit_summary_run_ids)
                    if summary_limit is not None:
                        summary_run_ids.update(
                            run_entry[0] for run_entry in run_dirs[:summary_limit]
                        )

                def _collect_run_info(run_entry):
                    (
                        item,
                        item_path,
                        mtime,
                        latest_update,
                        latest_session_start,
                        is_running,
                    ) = run_entry
                    timestamp = item.replace("run_", "")
                    run_info = {
                        "run_id": item,
                        "timestamp": timestamp,
                        "path": item_path,
                        "mtime": mtime,
                        "latest_update": latest_update,
                        "latest_session_start": latest_session_start,
                        "is_running": is_running,
                    }
                    if not include_summary:
                        targeted_summary = item in explicit_summary_run_ids
                        summary = get_run_completion_summary_sidecar(
                            item_path,
                            no_googledrive=True,
                            verify_result_mtimes=targeted_summary,
                        )
                        brief_path = os.path.join(
                            item_path, MONITOR_BRIEF_INDEX_FILENAME
                        )
                        stale_sidecar = False
                        if (
                            summary is not None
                            and _run_has_partial_summary(summary)
                            and not targeted_summary
                        ):
                            stale_sidecar = True
                        elif summary is None and (
                            targeted_summary or os.path.isfile(brief_path)
                        ):
                            stale_sidecar = True
                        if stale_sidecar:
                            run_info["_completion_summary_stale"] = True
                            summary = None
                        if summary is not None:
                            run_info.update(
                                {
                                    "completed_count": summary["completed_count"],
                                    "total_count": summary["total_count"],
                                }
                            )
                        return run_info

                    if summary_run_ids is not None and item not in summary_run_ids:
                        return run_info

                    targeted_summary = (
                        summary_run_ids is not None and item in summary_run_ids
                    )
                    summary = get_run_completion_summary_cached(
                        action_space,
                        observation_type,
                        model_name,
                        item,
                        force_refresh=(
                            is_running
                            or (force_refresh and item in explicit_summary_run_ids)
                            or item in stale_cached_summary_run_ids
                        ),
                        reset_high_water=item in stale_cached_summary_run_ids,
                        verify_result_mtimes=targeted_summary,
                        no_googledrive=True,
                    )
                    run_info.update(
                        {
                            "completed_count": summary["completed_count"],
                            "total_count": summary["total_count"],
                        }
                    )
                    return run_info

                # Pool threads have no request context, so active_benchmark()
                # would fall back to the default benchmark and count 0/0 for
                # e.g. ScienceBoard runs. Give each worker its own context.
                environ = request.environ

                def _collect_run_info_in_request(run_entry):
                    with app.request_context(environ):
                        return _collect_run_info(run_entry)

                with ThreadPoolExecutor(max_workers=min(8, len(run_dirs) or 1)) as pool:
                    runs = list(pool.map(_collect_run_info_in_request, run_dirs))
            except Exception as e:
                print(f"Error scanning for runs: {e}")

        if _available_runs_cache_ttl(runs) > 0:
            _store_available_runs_cache(cache_key, runs)
        else:
            with _AVAILABLE_RUNS_CACHE_LOCK:
                _AVAILABLE_RUNS_CACHE.pop(cache_key, None)

        resp = jsonify(_public_run_payload(runs))
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    @app.route("/api/delete-run", methods=["POST"])
    def api_delete_run():
        """Move a run's results directory into TRASH_BASE_PATH."""
        action_space = request.form.get("action_space")
        observation_type = request.form.get("observation_type")
        model_name = request.form.get("model_name")
        run_id = request.form.get("run_id")
        force = request.form.get("force", "").lower() in ("1", "true", "yes")

        if not action_space or not observation_type or not model_name or not run_id:
            return jsonify({"error": "Missing required parameters"}), 400

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        if not os.path.isdir(results_path):
            return jsonify(
                {
                    "error": "Results directory not found for run",
                    "results_path": results_path,
                }
            )

        active_set = get_currently_running_tasks(results_path)
        if active_set and not force:
            return (
                jsonify(
                    {
                        "error": "Cannot delete a RUNNING run. Stop the run first, or force-delete.",
                        "is_running": True,
                        "active_task_count": len(active_set),
                    }
                ),
                409,
            )
        trash_path = get_trash_path_for_run(
            action_space=action_space,
            observation_type=observation_type,
            model_name=model_name,
            run_id=run_id,
        )
        try:
            os.makedirs(os.path.dirname(trash_path), exist_ok=True)
            final_trash_path = trash_path
            suffix = 1
            while os.path.exists(final_trash_path):
                final_trash_path = f"{trash_path}_v{suffix}"
                suffix += 1
            move_proc = _start_run_trash_move(
                results_path,
                final_trash_path,
                remove_worker_markers=bool(active_set and force),
            )
            _clear_run_overview_caches(
                action_space, observation_type, model_name, run_id=run_id
            )
            # Invalidate available-runs, flag-summary, and configs caches
            _clear_available_runs_cache(action_space, observation_type, model_name)
            _clear_active_runs_cache()
            from routes.flag_summary import (
                _FLAG_SUMMARY_CACHE,
                _COMPLETED_RUN_SUMMARY_CACHE,
            )

            _FLAG_SUMMARY_CACHE.clear()
            for key in list(_COMPLETED_RUN_SUMMARY_CACHE):
                if key[0] == results_path:
                    del _COMPLETED_RUN_SUMMARY_CACHE[key]
            _clear_configs_cache()
        except Exception as e:
            return jsonify({"error": f"Failed to move run to trash: {e}"})

        return jsonify(
            {
                "ok": True,
                "run_id": run_id,
                "results_path": results_path,
                "trash_path": final_trash_path,
                "delete_pid": move_proc.pid,
                "delete_in_progress": move_proc.poll() is None,
                "next_run_id": None,
                "remaining_run_count": None,
            }
        )

    @app.route("/api/delete-config", methods=["POST"])
    def api_delete_config():
        """Move ALL runs in a config to trash."""
        action_space = request.form.get("action_space")
        observation_type = request.form.get("observation_type")
        model_name = request.form.get("model_name")

        if not action_space or not observation_type or not model_name:
            return jsonify({"error": "Missing required parameters"}), 400

        config_path = get_results_path(action_space, observation_type, model_name)
        if not os.path.isdir(config_path):
            return jsonify({"error": "Config directory not found"}), 404

        # Move the entire config directory to trash
        from state import TRASH_BASE_PATH

        trash_path = os.path.join(
            TRASH_BASE_PATH, action_space, observation_type, model_name
        )
        try:
            os.makedirs(os.path.dirname(trash_path), exist_ok=True)
            final_trash_path = trash_path
            suffix = 1
            while os.path.exists(final_trash_path):
                final_trash_path = f"{trash_path}_v{suffix}"
                suffix += 1
            shutil.move(config_path, final_trash_path)
            _clear_run_overview_caches(action_space, observation_type, model_name)
            _clear_available_runs_cache(action_space, observation_type, model_name)
            _clear_active_runs_cache()
            from routes.flag_summary import (
                _FLAG_SUMMARY_CACHE,
                _COMPLETED_RUN_SUMMARY_CACHE,
            )

            _FLAG_SUMMARY_CACHE.clear()
            config_prefix = config_path + os.sep
            for key in list(_COMPLETED_RUN_SUMMARY_CACHE):
                if key[0].startswith(config_prefix):
                    del _COMPLETED_RUN_SUMMARY_CACHE[key]
            _clear_configs_cache()
        except Exception as e:
            return jsonify({"error": f"Failed to move config to trash: {e}"}), 500

        return jsonify(
            {
                "ok": True,
                "moved": len(
                    [d for d in os.listdir(final_trash_path) if is_run_id_name(d)]
                )
                if os.path.isdir(final_trash_path)
                else 0,
                "errors": [],
            }
        )

    @app.route("/api/refresh-run-completion-cache", methods=["POST"])
    def api_refresh_run_completion_cache():
        """Refresh run completion cache for current configuration"""
        action_space = request.args.get("action_space")
        observation_type = request.args.get("observation_type")
        model_name = request.args.get("model_name")

        if not all([action_space, observation_type, model_name]):
            return jsonify({"error": "Missing config parameters"}), 400

        config_key = f"{action_space}/{observation_type}/{model_name}"
        config_path = get_results_path(action_space, observation_type, model_name)

        if config_key in RUN_COMPLETION_CACHE:
            del RUN_COMPLETION_CACHE[config_key]
            save_run_completion_cache()
        cleared_indexes = 0
        try:
            with os.scandir(config_path) as entries:
                for entry in entries:
                    if not is_run_dir_entry(entry):
                        continue
                    clear_run_completion_summary_index(entry.path)
                    cleared_indexes += 1
        except OSError:
            pass

        from routes.flag_summary import (
            _FLAG_SUMMARY_CACHE,
            _COMPLETED_RUN_SUMMARY_CACHE,
        )

        for key in list(_FLAG_SUMMARY_CACHE):
            _, key_action_space, key_observation_type, key_model_name, _ = key
            if (
                key_action_space == action_space
                and key_observation_type == observation_type
                and key_model_name == model_name
            ):
                del _FLAG_SUMMARY_CACHE[key]
        config_prefix = config_path + os.sep
        for key in list(_COMPLETED_RUN_SUMMARY_CACHE):
            if key[0].startswith(config_prefix):
                del _COMPLETED_RUN_SUMMARY_CACHE[key]

        return jsonify(
            {
                "message": f"Cache cleared for {config_key}. It will be rebuilt on next access.",
                "cleared_index_runs": cleared_indexes,
            }
        )
