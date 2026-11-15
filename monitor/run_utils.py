"""Run-level utilities: paths, timestamps, log parsing, run summary, active tasks, cache helpers."""

from __future__ import annotations

import errno
import json
import math
import os
import re
import socket
import subprocess
import time
from datetime import datetime
from typing import Optional

from host_utils import _normalize_host_label

from state import (
    RESULTS_BASE_PATH,
    benchmark_base,
    TRASH_BASE_PATH,
    RUN_COMPLETION_CACHE,
    RUN_COMPLETION_HIGH_WATER,
    CURRENTLY_RUNNING_CACHE,
    CURRENTLY_RUNNING_CACHE_TTL,
    RUN_BRIEF_CACHE,
    RUN_TIME_CACHE,
    RUN_TIME_AGGREGATE_CACHE,
    save_run_completion_cache,
)


WORKER_TASK_STALE_THRESHOLD_SECONDS = 600
WORKER_TASK_ACTIVITY_FILES = ("traj.jsonl", "runtime.log")
WORKER_PID_PROBE_TIMEOUT_SECONDS = 2.0
RUN_TASK_ACTIVITY_GAP_TOLERANCE_SECONDS = 3600
STALE_SESSION_RUNTIME_SECONDS = 24 * 60 * 60
STALE_SESSION_ACTIVITY_EXTRA_SECONDS = 6 * 60 * 60
STALE_SESSION_ACTIVITY_RATIO = 3.0
MONITOR_RUN_SUMMARY_INDEX_FILENAME = "monitor_run_summary_index.json"
MONITOR_BRIEF_INDEX_FILENAME = "monitor_brief_index.json"
_MONITOR_RUN_SUMMARY_INDEX_VERSION = 1
_MONITOR_RUN_OVERVIEW_INDEX_FILENAMES = (
    MONITOR_BRIEF_INDEX_FILENAME,
    "monitor_aggregate_index.json",
    MONITOR_RUN_SUMMARY_INDEX_FILENAME,
)
_DONE_TASK_STATUSES = {
    "Done",
    "Done (Message Exit)",
    "Done (Max Steps)",
    "Done (Thought Exit)",
}
RUN_ID_NAME_RE = re.compile(r"^(?:run_)?\d{4}_?\d{2}_?\d{2}@\d{6}(?:[._-].*)?$")
_RUN_ID_PREFIX_RE = re.compile(r"^run_(\d{4})_?(\d{2})_?(\d{2})@")
_RUN_ID_DATE_RE = re.compile(r"^(\d{4})_?(\d{2})_?(\d{2})@")


def normalize_run_id(run_id: Optional[str]) -> Optional[str]:
    """Return canonical YYYY_MM_DD@HHMMSS... ids, accepting legacy run_ forms."""
    if run_id is None:
        return None
    text = str(run_id).strip()
    if not text:
        return text
    text = _RUN_ID_PREFIX_RE.sub(r"\1_\2_\3@", text, count=1)
    text = _RUN_ID_DATE_RE.sub(r"\1_\2_\3@", text, count=1)
    return text


def is_run_id_name(name: str) -> bool:
    """Return True for canonical or legacy run directory names."""
    return bool(RUN_ID_NAME_RE.match(str(name)))


def is_run_dir_entry(entry: os.DirEntry) -> bool:
    """Return True for real or symlinked run directories, excluding HPC mirrors."""
    # Hides stale mirror dirs left by the old HPC sync.
    return is_run_id_name(entry.name) and entry.is_dir() and not is_hpc_mirror(entry.path)


def run_dir_entry_mtime(entry: os.DirEntry) -> float:
    """Return target mtime for run directories, including symlinked runs."""
    try:
        return entry.stat().st_mtime
    except OSError:
        return 0.0


def get_run_latest_update_timestamp(run_path: str, *, fallback: float = 0.0) -> float:
    """Return the newest cheap update timestamp for a run.

    The run directory mtime alone misses updates inside task directories. Scanning
    task directory mtimes catches newly written result artifacts without opening
    every result file.
    """
    latest = float(fallback or 0.0)
    try:
        latest = max(latest, os.path.getmtime(run_path))
    except OSError:
        pass

    try:
        entries = list(os.scandir(run_path))
    except OSError:
        return latest

    for entry in entries:
        name = entry.name
        try:
            if entry.is_file() or name.startswith("worker_"):
                latest = max(latest, entry.stat().st_mtime)
                continue
            if not entry.is_dir() or name.startswith("."):
                continue
            latest = max(latest, entry.stat().st_mtime)
            try:
                task_entries = list(os.scandir(entry.path))
            except OSError:
                continue
            for task_entry in task_entries:
                try:
                    if task_entry.is_dir():
                        latest = max(latest, task_entry.stat().st_mtime)
                    elif task_entry.is_file():
                        latest = max(latest, task_entry.stat().st_mtime)
                except OSError:
                    continue
        except OSError:
            continue
    return latest


def get_results_path(
    action_space, observation_type, model_name, run_id=None, dataset=None
):
    """Build the results path, optionally including run_id.

    Structure: results/<dataset>/action_space/obs_type/model/[run_id]/
    """
    base_path = os.path.join(
        benchmark_base(RESULTS_BASE_PATH, dataset),
        action_space,
        observation_type,
        model_name,
    )
    if run_id:
        return os.path.join(base_path, normalize_run_id(run_id))
    return base_path


def _run_summary_index_path(results_path: str) -> str:
    return os.path.join(results_path, MONITOR_RUN_SUMMARY_INDEX_FILENAME)


def _normalized_task_list_for_index(task_list: dict) -> dict:
    return {
        str(task_type): [str(task_id) for task_id in task_ids]
        for task_type, task_ids in (task_list or {}).items()
        if isinstance(task_ids, list)
    }


def _summary_from_brief_index_payload(
    data: dict,
    task_list: Optional[dict] = None,
    *,
    results_path: Optional[str] = None,
    result_mtime_cutoff: Optional[float] = None,
) -> Optional[dict]:
    """Compute completion counts from an already-loaded brief-index payload.

    When `results_path`/`result_mtime_cutoff` are given, each task's result.txt
    mtime is checked against the scan-start cutoff recorded by the producer;
    a stale index is rejected (None). This costs one stat per task, so callers
    on the unbounded "every run in the config" path must NOT pass these — only
    pass them for a small, bounded set of runs (current + visible), where a
    post-completion rewrite (resume rerun, error-mark script) can otherwise
    leave a wrong count cached indefinitely.
    """
    # Version 2 refreshes task instructions; the status/count schema is unchanged.
    if not isinstance(data, dict) or data.get("version") not in (1, 2):
        return None
    if data.get("active_tasks"):
        return None

    if task_list is None:
        task_list = data.get("task_list")
        if not isinstance(task_list, dict):
            return None

    normalized_task_list = _normalized_task_list_for_index(task_list)
    if data.get("task_list") != normalized_task_list:
        return None

    payload = data.get("payload")
    if not isinstance(payload, dict):
        return None

    verify_mtimes = results_path is not None and result_mtime_cutoff is not None

    total_count = 0
    completed_count = 0
    for task_type, task_ids in normalized_task_list.items():
        items = payload.get(task_type)
        if not isinstance(items, list):
            return None
        item_by_id = {
            str(item.get("id")): item for item in items if isinstance(item, dict)
        }
        if set(item_by_id) != set(task_ids):
            return None
        total_count += len(task_ids)
        for task_id in task_ids:
            status = item_by_id[task_id].get("status")
            status_text = status.get("status") if isinstance(status, dict) else None
            if verify_mtimes:
                result_path = os.path.join(
                    results_path, str(task_type), str(task_id), "result.txt"
                )
                try:
                    if os.path.getmtime(result_path) > result_mtime_cutoff:
                        return None
                except OSError:
                    if status_text in _DONE_TASK_STATUSES:
                        return None
            if status_text in _DONE_TASK_STATUSES:
                completed_count += 1

    if total_count <= 0:
        return None
    return {"completed_count": completed_count, "total_count": total_count}


def _summary_from_brief_index(
    results_path: str,
    task_list: Optional[dict] = None,
    *,
    verify_result_mtimes: bool = False,
) -> Optional[dict]:
    path = os.path.join(results_path, MONITOR_BRIEF_INDEX_FILENAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    result_mtime_cutoff = None
    if verify_result_mtimes:
        raw_cutoff = data.get("scan_started_at") if isinstance(data, dict) else None
        if isinstance(raw_cutoff, bool):
            return None
        try:
            result_mtime_cutoff = float(raw_cutoff)
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(result_mtime_cutoff) or result_mtime_cutoff < 0:
            return None
    return _summary_from_brief_index_payload(
        data,
        task_list,
        results_path=results_path if verify_result_mtimes else None,
        result_mtime_cutoff=result_mtime_cutoff,
    )


def _read_run_completion_summary_index(
    results_path: str, *, no_googledrive: bool
) -> Optional[dict]:
    path = _run_summary_index_path(results_path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    if data.get("version") != _MONITOR_RUN_SUMMARY_INDEX_VERSION:
        return None
    if bool(data.get("no_googledrive")) != bool(no_googledrive):
        return None
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return None
    completed = summary.get("completed_count")
    total = summary.get("total_count")
    if not isinstance(completed, int) or not isinstance(total, int):
        return None
    if completed < 0 or total <= 0 or completed < total:
        return None
    if completed > total:
        return None
    return {"completed_count": completed, "total_count": total}


def get_run_completion_summary_sidecar(
    results_path: str,
    *,
    no_googledrive: bool = True,
    verify_result_mtimes: bool = False,
) -> Optional[dict]:
    """Return a completion summary from existing run-level sidecars only.

    Brief-index summaries can be checked against result artifact mtimes when
    requested. A present but stale brief index must not fall through to an
    older complete summary index.
    """
    if not results_path or not os.path.isdir(results_path):
        return None
    if no_googledrive:
        brief_path = os.path.join(results_path, MONITOR_BRIEF_INDEX_FILENAME)
        brief_summary = _summary_from_brief_index(
            results_path,
            verify_result_mtimes=verify_result_mtimes,
        )
        if brief_summary is not None:
            return brief_summary
        if verify_result_mtimes and os.path.isfile(brief_path):
            return None
    if verify_result_mtimes:
        return None
    return _read_run_completion_summary_index(results_path, no_googledrive=no_googledrive)


def _write_run_completion_summary_index(
    results_path: str,
    *,
    no_googledrive: bool,
    completed_count: int,
    total_count: int,
) -> None:
    if not results_path or not os.path.isdir(results_path):
        return
    if total_count <= 0 or completed_count < total_count:
        clear_run_completion_summary_index(results_path)
        return
    payload = {
        "version": _MONITOR_RUN_SUMMARY_INDEX_VERSION,
        "updated_at": time.time(),
        "no_googledrive": bool(no_googledrive),
        "summary": {
            "completed_count": int(completed_count),
            "total_count": int(total_count),
        },
    }
    path = _run_summary_index_path(results_path)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, separators=(",", ":"))
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def clear_run_completion_summary_index(results_path: str) -> None:
    if not results_path:
        return
    try:
        os.remove(_run_summary_index_path(results_path))
    except FileNotFoundError:
        pass
    except OSError:
        pass


def clear_run_overview_index_files(results_path: str) -> None:
    if not results_path:
        return
    for filename in _MONITOR_RUN_OVERVIEW_INDEX_FILENAMES:
        try:
            os.remove(os.path.join(results_path, filename))
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _clear_run_completion_high_water(
    action_space, observation_type, model_name, run_id, no_googledrive
) -> None:
    cache_key = (
        f"{run_id}:no_googledrive={no_googledrive}"
        if no_googledrive
        else run_id
    )
    RUN_COMPLETION_HIGH_WATER.pop(
        (f"{action_space}/{observation_type}/{model_name}", cache_key), None
    )


def get_run_completion_summary_cached(
    action_space,
    observation_type,
    model_name,
    run_id,
    *,
    force_refresh=False,
    no_googledrive=True,
    task_list=None,
    reset_high_water=False,
    verify_result_mtimes=True,
):
    """Return completed/total task counts, persisted per inactive run."""
    results_path = get_results_path(action_space, observation_type, model_name, run_id)
    from task_data import get_task_list_for_run

    if reset_high_water:
        _clear_run_completion_high_water(
            action_space, observation_type, model_name, run_id, no_googledrive
        )

    if task_list is None:
        task_list = (
            get_task_list_for_run(results_path, no_googledrive=no_googledrive)
            if results_path and os.path.isdir(results_path)
            else {}
        )
    if not force_refresh and results_path and os.path.isdir(results_path):
        brief_path = os.path.join(results_path, MONITOR_BRIEF_INDEX_FILENAME)
        brief_summary = _summary_from_brief_index(
            results_path,
            task_list,
            verify_result_mtimes=verify_result_mtimes,
        )
        if brief_summary is not None:
            if brief_summary["completed_count"] < brief_summary["total_count"]:
                clear_run_completion_summary_index(results_path)
            return brief_summary

        if not verify_result_mtimes and not os.path.isfile(brief_path):
            indexed = _read_run_completion_summary_index(
                results_path,
                no_googledrive=no_googledrive,
            )
            if indexed is not None:
                return indexed
        elif verify_result_mtimes:
            # A missing or invalid brief index makes run-level and persisted
            # completion caches unsafe to reuse.
            _clear_run_completion_high_water(
                action_space, observation_type, model_name, run_id, no_googledrive
            )
            force_refresh = True

    total_count = sum(
        len(task_ids) for task_ids in task_list.values() if isinstance(task_ids, list)
    )
    completed_count = get_run_completed_count_cached(
        action_space,
        observation_type,
        model_name,
        run_id,
        force_refresh=force_refresh,
        no_googledrive=no_googledrive,
        task_list=task_list,
    )
    summary = {
        "completed_count": int(completed_count),
        "total_count": int(total_count),
    }
    if not force_refresh and results_path and os.path.isdir(results_path):
        _write_run_completion_summary_index(
            results_path,
            no_googledrive=no_googledrive,
            completed_count=completed_count,
            total_count=total_count,
        )
    return summary


def get_trash_path_for_run(
    action_space: str, observation_type: str, model_name: str, run_id: str
) -> str:
    """Build the trash path for a run."""
    base_path = os.path.join(
        TRASH_BASE_PATH, action_space, observation_type, model_name
    )
    return os.path.join(base_path, normalize_run_id(run_id) or "")


def get_latest_run_path(base_path: str):
    """Return the path to the most recent run directory under base_path (by mtime), or None."""
    if not base_path or not os.path.isdir(base_path):
        return None
    latest_path = None
    latest_mtime = 0.0
    try:
        for name in os.listdir(base_path):
            run_path = os.path.join(base_path, name)
            if (
                os.path.isdir(run_path)
                and not name.startswith(".")
                and not is_hpc_mirror(run_path)
            ):
                mtime = os.path.getmtime(run_path)
                if mtime > latest_mtime:
                    latest_mtime = mtime
                    latest_path = run_path
    except OSError:
        pass
    return latest_path


def _project_root():
    """Project root for resolving relative paths."""
    return os.path.dirname(RESULTS_BASE_PATH)


_RUN_ID_TS_RE = re.compile(r"(?:run_)?(\d{4})_?(\d{2})_?(\d{2})@(\d{2})(\d{2})(\d{2})")


def _parse_run_id_timestamp(run_id: str) -> Optional[float]:
    """Extract start timestamp from run_id like '2026_03_27@015827_gpub'."""
    m = _RUN_ID_TS_RE.search(run_id)
    if not m:
        return None
    try:
        dt = datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )
        return dt.timestamp()
    except Exception:
        return None


def get_run_start_timestamp(results_path: str) -> Optional[float]:
    """Read persisted run start time (for correct running time across --resume)."""
    path = os.path.join(results_path, "run_start_timestamp.txt")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return float(f.read().strip())
    except Exception:
        return None


def get_run_session_runtime(
    results_path: str, now: Optional[float] = None
) -> Optional[dict]:
    """Compute runtime from sessions.jsonl.

    Closed sessions contribute ``end - start``. If the latest session is open,
    it contributes ``now - start``; older open rows are stale records from
    interrupted invocations.
    """
    sessions_path = os.path.join(results_path, "sessions.jsonl")
    if not os.path.isfile(sessions_path):
        return None
    now_ts = time.time() if now is None else float(now)
    closed_seconds = 0.0
    earliest_start: Optional[float] = None
    latest_update: Optional[float] = None
    latest_session_start: Optional[float] = None
    latest_session_is_open = False
    saw_session = False

    try:
        with open(sessions_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    session = json.loads(line)
                    session_start = float(session.get("start"))
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue

                session_end = session.get("end")
                if session_end is None:
                    end_ts = None
                else:
                    try:
                        end_ts = float(session_end)
                    except (TypeError, ValueError):
                        continue

                saw_session = True
                if earliest_start is None or session_start < earliest_start:
                    earliest_start = session_start
                if latest_session_start is None or session_start > latest_session_start:
                    latest_session_start = session_start
                    latest_session_is_open = end_ts is None

                if end_ts is None:
                    continue

                closed_seconds += max(0.0, end_ts - session_start)
                if latest_update is None or end_ts > latest_update:
                    latest_update = end_ts
    except Exception:
        return None

    if not saw_session:
        return None

    open_seconds = 0.0
    if latest_session_is_open and latest_session_start is not None:
        open_seconds = max(0.0, now_ts - latest_session_start)
        if latest_update is None or now_ts > latest_update:
            latest_update = now_ts

    return {
        "running_seconds": int(closed_seconds + open_seconds),
        "earliest_start": earliest_start,
        "latest_update": latest_update,
        "current_session_start": latest_session_start,
        "has_open_session": latest_session_is_open,
    }


def _latest_run_session_is_closed(results_path: str) -> bool:
    """Return True when sessions.jsonl exists and its newest session is closed."""
    return _latest_closed_session_end(results_path) is not None


def _latest_closed_session_end(results_path: str) -> Optional[float]:
    """Return latest closed session end when the newest session is closed."""
    session_runtime = get_run_session_runtime(results_path)
    if not session_runtime or session_runtime.get("has_open_session"):
        return None
    try:
        latest_update = session_runtime.get("latest_update")
        return float(latest_update) if latest_update is not None else None
    except (TypeError, ValueError):
        return None


def _worker_marker_payload_activity_timestamp(data: dict) -> Optional[float]:
    """Return worker-reported marker activity time, if present."""
    latest: Optional[float] = None
    for key in ("updated_at", "started_at"):
        try:
            value = float(data.get(key))
        except (TypeError, ValueError):
            continue
        if latest is None or value > latest:
            latest = value
    return latest


def _worker_marker_is_after_closed_session(
    data: dict, closed_session_end: Optional[float]
) -> bool:
    if closed_session_end is None:
        return True
    payload_activity = _worker_marker_payload_activity_timestamp(data)
    return payload_activity is not None and payload_activity > closed_session_end


def _worker_task_latest_activity_mtime(
    marker_path: str,
    results_path: str,
    task_type: str,
    task_id: str,
    *,
    marker_mtime: Optional[float] = None,
) -> float:
    """Return the newest marker/task-log mtime used for live-worker freshness."""
    latest_mtime = marker_mtime
    if latest_mtime is None:
        latest_mtime = os.path.getmtime(marker_path)

    task_dir = os.path.join(results_path, task_type, task_id)
    for filename in WORKER_TASK_ACTIVITY_FILES:
        candidate = os.path.join(task_dir, filename)
        if os.path.isfile(candidate):
            latest_mtime = max(latest_mtime, os.path.getmtime(candidate))
    return latest_mtime


def compute_run_running_seconds(results_path: str) -> int:
    """Compute accumulated running time (seconds) for a single run directory.

    Uses sessions.jsonl when plausible and falls back to task activity when a
    closed session row clearly spans stale idle time.
    """
    runtime = get_effective_run_runtime(results_path, now=time.time())
    return int(runtime["running_seconds"]) if runtime is not None else 0


def _parse_action_timestamp(value) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y%m%d@%H%M%S").timestamp()
    except Exception:
        return None


def _first_last_action_timestamp_from_traj(
    traj_path: str,
) -> tuple[Optional[float], Optional[float]]:
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    try:
        with open(traj_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                parsed = _parse_action_timestamp(payload.get("action_timestamp"))
                if parsed is None:
                    continue
                if first_ts is None:
                    first_ts = parsed
                last_ts = parsed
    except OSError:
        return None, None
    return first_ts, last_ts


def _get_task_activity_interval(
    task_dir: str,
) -> tuple[Optional[float], Optional[float]]:
    runtime_log = os.path.join(task_dir, "runtime.log")
    if os.path.isfile(runtime_log):
        start_ts, end_ts = _first_last_timestamp_from_log(runtime_log)
        if start_ts is not None and end_ts is not None:
            return start_ts, end_ts

    traj_file = os.path.join(task_dir, "traj.jsonl")
    if os.path.isfile(traj_file):
        start_ts, end_ts = _first_last_action_timestamp_from_traj(traj_file)
        if start_ts is not None and end_ts is not None:
            return start_ts, end_ts
        try:
            return os.path.getctime(traj_file), os.path.getmtime(traj_file)
        except OSError:
            return None, None

    return None, None


def _merge_activity_intervals(
    intervals: list[tuple[float, float]],
    *,
    gap_tolerance: int = RUN_TASK_ACTIVITY_GAP_TOLERANCE_SECONDS,
) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start_ts, end_ts in sorted(intervals):
        if end_ts < start_ts:
            end_ts = start_ts
        if merged and start_ts <= merged[-1][1] + gap_tolerance:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end_ts))
        else:
            merged.append((start_ts, end_ts))
    return merged


def get_run_task_activity_runtime(
    results_path: str,
    *,
    now: Optional[float] = None,
    extend_active_to_now: bool = False,
) -> Optional[dict]:
    """Compute run duration from task activity logs/trajs with idle gaps removed."""
    intervals: list[tuple[float, float]] = []
    try:
        for domain in os.listdir(results_path):
            domain_path = os.path.join(results_path, domain)
            if not os.path.isdir(domain_path) or domain == "args.json":
                continue
            for task_id in os.listdir(domain_path):
                task_dir = os.path.join(domain_path, task_id)
                if not os.path.isdir(task_dir):
                    continue
                start_ts, end_ts = _get_task_activity_interval(task_dir)
                if start_ts is None or end_ts is None:
                    continue
                intervals.append((float(start_ts), float(end_ts)))
    except OSError:
        return None

    if not intervals:
        return None

    now_ts = time.time() if now is None else float(now)
    normalized = [(start_ts, max(start_ts, end_ts)) for start_ts, end_ts in intervals]
    latest_update = max(end_ts for _start_ts, end_ts in normalized)
    merged = _merge_activity_intervals(normalized)
    if (
        extend_active_to_now
        and merged
        and latest_update is not None
        and 0 <= (now_ts - latest_update) <= 300
    ):
        start_ts, _end_ts = merged[-1]
        merged[-1] = (start_ts, max(latest_update, now_ts))
        latest_update = now_ts

    return {
        "running_seconds": int(sum(end_ts - start_ts for start_ts, end_ts in merged)),
        "earliest_start": min(start_ts for start_ts, _end_ts in normalized),
        "latest_update": latest_update,
        "current_session_start": None,
        "has_open_session": False,
        "source": "task_activity",
    }


def _session_runtime_is_stale_against_task_activity(
    session_runtime: Optional[dict],
    task_activity_runtime: Optional[dict],
) -> bool:
    if not session_runtime or not task_activity_runtime:
        return False
    if session_runtime.get("has_open_session"):
        return False
    try:
        session_seconds = int(session_runtime.get("running_seconds") or 0)
        task_seconds = int(task_activity_runtime.get("running_seconds") or 0)
    except (TypeError, ValueError):
        return False
    if session_seconds < STALE_SESSION_RUNTIME_SECONDS or task_seconds <= 0:
        return False
    return (
        session_seconds >= task_seconds + STALE_SESSION_ACTIVITY_EXTRA_SECONDS
        and session_seconds >= int(task_seconds * STALE_SESSION_ACTIVITY_RATIO)
    )


def get_effective_run_runtime(
    results_path: str,
    *,
    now: Optional[float] = None,
) -> Optional[dict]:
    """Return the best runtime source for a run, guarding stale closed sessions."""
    now_ts = time.time() if now is None else float(now)
    session_runtime = get_run_session_runtime(results_path, now=now_ts)
    task_activity_runtime = None
    if session_runtime is None or (
        not session_runtime.get("has_open_session")
        and int(session_runtime.get("running_seconds") or 0)
        >= STALE_SESSION_RUNTIME_SECONDS
    ):
        task_activity_runtime = get_run_task_activity_runtime(
            results_path,
            now=now_ts,
            extend_active_to_now=session_runtime is None,
        )

    if _session_runtime_is_stale_against_task_activity(
        session_runtime,
        task_activity_runtime,
    ):
        runtime = dict(task_activity_runtime)
        runtime["ignored_session_seconds"] = int(
            session_runtime.get("running_seconds") or 0
        )
        return runtime

    if session_runtime is not None:
        runtime = dict(session_runtime)
        runtime["source"] = "sessions"
        return runtime
    if task_activity_runtime is not None:
        return dict(task_activity_runtime)
    return None


def get_latest_session_start(results_path: str) -> Optional[float]:
    """Return the start timestamp of the most recent session from sessions.jsonl."""
    sessions_path = os.path.join(results_path, "sessions.jsonl")
    if not os.path.isfile(sessions_path):
        return get_run_start_timestamp(results_path)
    latest_start = None
    try:
        with open(sessions_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                s = json.loads(line)
                s_start = s.get("start")
                if s_start is not None:
                    latest_start = s_start
    except Exception:
        pass
    return (
        latest_start
        if latest_start is not None
        else get_run_start_timestamp(results_path)
    )


_LOG_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3}\s")


def _parse_log_timestamp_line(line: str) -> Optional[float]:
    """Parse '[YYYY-MM-DD HH:MM:SS,mmm ...' timestamp from one log line."""
    m = _LOG_TS_RE.match(line)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:
        return None


def _first_last_timestamp_from_log(
    log_path: str,
) -> tuple[Optional[float], Optional[float]]:
    """Get first/last parsed timestamp from a log file efficiently."""
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                ts = _parse_log_timestamp_line(line)
                if ts is not None:
                    first_ts = ts
                    break
    except Exception:
        return None, None

    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            buf = b""
            pos = size
            chunk_size = 8192
            while pos > 0:
                read_size = min(chunk_size, pos)
                pos -= read_size
                f.seek(pos)
                buf = f.read(read_size) + buf
                lines = buf.splitlines()
                if pos > 0 and lines:
                    buf = lines[0]
                    lines = lines[1:]
                else:
                    buf = b""
                for raw in reversed(lines):
                    try:
                        s = raw.decode("utf-8", errors="replace")
                    except Exception:
                        continue
                    ts = _parse_log_timestamp_line(s)
                    if ts is not None:
                        last_ts = ts
                        break
                if last_ts is not None:
                    break
            if last_ts is None and buf:
                try:
                    s = buf.decode("utf-8", errors="replace")
                    last_ts = _parse_log_timestamp_line(s)
                except Exception:
                    pass
    except Exception:
        return first_ts, None

    return first_ts, last_ts


def get_run_runtime_from_logs(run_id: Optional[str]) -> Optional[dict]:
    """Compute cumulative running time across resumed sessions."""
    if not run_id:
        return None
    logs_dir = os.path.join(_project_root(), "logs")
    if not os.path.isdir(logs_dir):
        return None

    run_id_str = str(run_id)
    run_id_noprefix = run_id_str[4:] if run_id_str.startswith("run_") else run_id_str

    try:
        candidates = []
        for name in os.listdir(logs_dir):
            if not (name.startswith("normal-") and name.endswith(".log")):
                continue
            if run_id_str not in name and run_id_noprefix not in name:
                continue
            candidates.append(os.path.join(logs_dir, name))
    except Exception:
        return None

    if not candidates:
        return None

    now = time.time()
    active_window_s = 300
    total_seconds = 0.0
    earliest_start: Optional[float] = None
    latest_update: Optional[float] = None
    current_session_start: Optional[float] = None
    newest_mtime = -1.0

    for path in candidates:
        start_ts, last_ts = _first_last_timestamp_from_log(path)
        if start_ts is None or last_ts is None:
            continue
        try:
            mtime = os.path.getmtime(path)
        except Exception:
            mtime = 0.0
        end_ts = now if (now - mtime) <= active_window_s else last_ts
        if end_ts < start_ts:
            end_ts = last_ts
        duration = max(0.0, end_ts - start_ts)
        total_seconds += duration
        if earliest_start is None or start_ts < earliest_start:
            earliest_start = start_ts
        if latest_update is None or last_ts > latest_update:
            latest_update = last_ts
        if mtime >= newest_mtime:
            newest_mtime = mtime
            current_session_start = start_ts

    if total_seconds <= 0:
        return None
    return {
        "running_seconds": int(round(total_seconds)),
        "latest_update": latest_update,
        "current_session_start": current_session_start,
        "earliest_start": earliest_start,
    }


def get_run_summary(
    action_space,
    observation_type,
    model_name,
    run_id,
    no_googledrive: bool = True,
):
    """Return a summary dict for a run: total, done, passed, failed, incomplete, total_score."""
    from task_data import load_task_list, get_task_list_for_run

    results_path = get_results_path(action_space, observation_type, model_name, run_id)
    task_list = (
        get_task_list_for_run(results_path, no_googledrive=no_googledrive)
        if results_path and os.path.isdir(results_path)
        else load_task_list()
    )
    total = 0
    done = 0
    passed = 0
    failed = 0
    total_score = 0.0
    for task_type, task_ids in task_list.items():
        for task_id in task_ids:
            total += 1
            result_dir = os.path.join(results_path, task_type, task_id)
            result_file = os.path.join(result_dir, "result.txt")
            if not os.path.isfile(result_file):
                continue
            try:
                with open(result_file, "r", encoding="utf-8", errors="replace") as f:
                    line = (f.readline() or "").strip()
                if line.upper() == "ERROR":
                    # CAPTCHA/verification blocked — treat as incomplete, not done
                    continue
                score = float(line) if line else 0.0
            except (ValueError, OSError):
                score = 0.0
            done += 1
            total_score += score
            if score > 0:
                passed += 1
            else:
                failed += 1
    incomplete = total - done
    return {
        "total": total,
        "done": done,
        "passed": passed,
        "failed": failed,
        "incomplete": incomplete,
        "total_score": round(total_score, 2),
    }


def _get_global_fix_status_dir(task_type: str, task_id: str) -> str:
    """Return the global (run-independent) directory used to store fix status for a task."""
    from state import GLOBAL_TASK_FIX_STATUS_DIR

    return os.path.join(GLOBAL_TASK_FIX_STATUS_DIR, task_type, task_id)


# ---------------------------------------------------------------------------
# Currently running tasks
# ---------------------------------------------------------------------------


_WORKER_PID_HOST_RE = re.compile(r"^[A-Za-z0-9_.:%-]+$")


def _worker_marker_pid(data: dict) -> Optional[int]:
    value = data.get("pid")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        pid = value
    elif isinstance(value, str) and value.strip().isdigit():
        pid = int(value.strip())
    else:
        return None
    return pid if 1 <= pid <= 2_147_483_647 else None


def _worker_marker_pid_host(data: dict) -> Optional[str]:
    value = data.get("pid_host")
    if "pid_host" not in data:
        value = data.get("host")
    if not isinstance(value, str):
        return None
    host = value.strip()
    if (
        not host
        or host.startswith("-")
        or len(host) > 253
        or not _WORKER_PID_HOST_RE.fullmatch(host)
    ):
        return None
    return host


def _is_local_pid_host(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    if normalized in {"local", "localhost", "127.0.0.1", "::1"}:
        return True
    local_names = {socket.gethostname()}
    local_names.update(name.split(".", 1)[0] for name in tuple(local_names) if name)
    return normalized in {name.rstrip(".").lower() for name in local_names if name}


def _probe_local_worker_pid(pid: int) -> Optional[bool]:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        if exc.errno == errno.EPERM:
            return True
        return None
    return True


def _probe_remote_worker_pids(host: str, pids: set[int]) -> dict[int, bool]:
    """Return conclusive remote PID states; failures return no states."""
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=2",
        "-o",
        "ConnectionAttempts=1",
        "-o",
        "ServerAliveInterval=1",
        "-o",
        "ServerAliveCountMax=1",
        host,
        "ps",
        "-p",
        ",".join(str(pid) for pid in sorted(pids)),
        "-o",
        "pid=",
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=WORKER_PID_PROBE_TIMEOUT_SECONDS,
        )
    except Exception:
        return {}
    returncode = getattr(result, "returncode", None)
    if returncode not in (0, 1):
        return {}
    if returncode == 1 and str(getattr(result, "stderr", "") or "").strip():
        return {}

    live_pids: set[int] = set()
    for line in str(getattr(result, "stdout", "") or "").splitlines():
        token = line.strip().split(maxsplit=1)[0] if line.strip() else ""
        if token.isdigit():
            live_pids.add(int(token))
    return {pid: pid in live_pids for pid in pids}


def _iter_live_worker_tasks(fresh_tasks: list[dict]):
    remote_pids: dict[str, set[int]] = {}
    states: dict[tuple[str, int], bool] = {}
    for data in fresh_tasks:
        pid = _worker_marker_pid(data)
        host = _worker_marker_pid_host(data)
        if pid is None or host is None:
            # Missing/invalid ownership data stays active until freshness expires.
            continue
        if _is_local_pid_host(host):
            state = _probe_local_worker_pid(pid)
            if state is not None:
                states[(host, pid)] = state
        else:
            remote_pids.setdefault(host, set()).add(pid)

    for host, pids in remote_pids.items():
        for pid, state in _probe_remote_worker_pids(host, pids).items():
            states[(host, pid)] = state

    for data in fresh_tasks:
        pid = _worker_marker_pid(data)
        host = _worker_marker_pid_host(data)
        if pid is not None and host is not None and states.get((host, pid)) is False:
            continue
        yield data


def _iter_fresh_worker_tasks(results_path: str):
    """Yield fresh worker-task marker entries for the run.

    A worker writes `worker_*_task.json` when it starts a task, but that file is
    not touched on every subsequent step. Long-running tasks therefore need to be
    considered active if the task directory is still moving (for example via
    `traj.jsonl` or `runtime.log`), even when the small worker marker file itself
    is older than the stale threshold.

    PID liveness is checked separately by `get_active_worker_snapshot`; other
    callers retain freshness-only, fail-closed behavior.
    """
    import glob as _glob

    closed_session_end = _latest_closed_session_end(results_path)

    now = time.time()
    for path in _glob.glob(os.path.join(results_path, "worker_*_task.json")):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            task_type = data.get("task_type")
            task_id = data.get("task_id")
            if not task_type or not task_id:
                continue
            if not _worker_marker_is_after_closed_session(data, closed_session_end):
                continue

            latest_mtime = _worker_task_latest_activity_mtime(
                path,
                results_path,
                task_type,
                task_id,
            )
            if (now - latest_mtime) > WORKER_TASK_STALE_THRESHOLD_SECONDS:
                continue

            yield data
        except (OSError, json.JSONDecodeError, TypeError):
            pass


def _get_currently_running_tasks_uncached(results_path: str):
    """Read worker_*_task.json in run dir; return set of (task_type, task_id) currently running."""
    out = set()
    for data in _iter_fresh_worker_tasks(results_path):
        out.add((data.get("task_type"), data.get("task_id")))
    return out


def get_currently_running_tasks(results_path: str):
    """Cached wrapper around _get_currently_running_tasks_uncached."""
    now = time.time()
    cached = CURRENTLY_RUNNING_CACHE.get(results_path)
    if cached:
        active_set, cached_at = cached
        if (now - cached_at) < CURRENTLY_RUNNING_CACHE_TTL:
            return active_set
    active_set = _get_currently_running_tasks_uncached(results_path)
    CURRENTLY_RUNNING_CACHE[results_path] = (active_set, now)
    return active_set


def get_active_worker_snapshot(results_path: str):
    """Return active task ids and host counts from one worker-marker scan."""
    active_set = set()
    host_counts: dict[str, int] = {}
    fresh_tasks = list(_iter_fresh_worker_tasks(results_path))
    for data in _iter_live_worker_tasks(fresh_tasks):
        task_type = data.get("task_type")
        task_id = data.get("task_id")
        if not task_type or not task_id:
            continue
        active_set.add((task_type, task_id))
        host = _normalize_host_label(str(data.get("host") or "")) or "unknown"
        host_counts[host] = host_counts.get(host, 0) + 1
    return active_set, host_counts


def has_worker_task_markers(results_path: str) -> bool:
    """Return whether a run has fresh worker marker activity."""
    if not results_path or not os.path.isdir(results_path):
        return False
    closed_session_end = _latest_closed_session_end(results_path)
    now = time.time()
    try:
        with os.scandir(results_path) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith("worker_") and name.endswith("_task.json"):
                    try:
                        marker_mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    if (
                        closed_session_end is None
                        and (now - marker_mtime) <= WORKER_TASK_STALE_THRESHOLD_SECONDS
                    ):
                        return True
                    try:
                        with open(entry.path, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        task_type = data.get("task_type")
                        task_id = data.get("task_id")
                        if not task_type or not task_id:
                            continue
                        if not _worker_marker_is_after_closed_session(
                            data, closed_session_end
                        ):
                            continue
                        latest_mtime = _worker_task_latest_activity_mtime(
                            entry.path,
                            results_path,
                            task_type,
                            task_id,
                            marker_mtime=marker_mtime,
                        )
                    except (OSError, json.JSONDecodeError, TypeError):
                        continue
                    if (now - latest_mtime) <= WORKER_TASK_STALE_THRESHOLD_SECONDS:
                        return True
    except OSError:
        pass
    return False


def get_task_worker_phase(
    results_path: str, task_type: str, task_id: str
) -> str | None:
    """Return the live worker phase for a task, if a fresh worker marker exists."""
    for data in _iter_fresh_worker_tasks(results_path):
        if data.get("task_type") == task_type and data.get("task_id") == task_id:
            return data.get("phase", "stepping")
    return None


def get_task_worker_phase_map(results_path: str) -> dict[tuple[str, str], str]:
    """Return live worker phases keyed by (task_type, task_id) with one marker scan."""
    out: dict[tuple[str, str], str] = {}
    for data in _iter_fresh_worker_tasks(results_path):
        task_type = data.get("task_type")
        task_id = data.get("task_id")
        if task_type and task_id:
            out[(task_type, task_id)] = data.get("phase", "stepping")
    return out


def get_worker_phase_counts(results_path: str) -> dict:
    """Count workers by phase from worker_*_task.json files."""
    preparing = 0
    stepping = 0
    evaluating = 0
    for data in _iter_fresh_worker_tasks(results_path):
        phase = data.get("phase", "stepping")
        if phase == "preparing":
            preparing += 1
        elif phase == "evaluating":
            evaluating += 1
        else:
            stepping += 1
    return {"preparing": preparing, "stepping": stepping, "evaluating": evaluating}


def get_worker_provider_counts(results_path: str) -> dict:
    """Count active workers by provider from worker_*_task.json files."""
    counts: dict[str, int] = {}
    for data in _iter_fresh_worker_tasks(results_path):
        provider = data.get("provider", "") or "unknown"
        counts[provider] = counts.get(provider, 0) + 1
    return counts


def get_active_worker_host_counts(results_path: str) -> dict:
    """Count active workers by execution host from worker_*_task.json files."""
    counts: dict[str, int] = {}
    for data in _iter_fresh_worker_tasks(results_path):
        host = str(data.get("host") or "").strip() or "unknown"
        counts[host] = counts.get(host, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# Run overview cache helpers
# ---------------------------------------------------------------------------


def _get_run_overview_cache_ttl(
    results_path: Optional[str], active_ttl: int, idle_ttl: int
) -> int:
    """Use a short TTL for active runs and a longer TTL for completed runs."""
    if not results_path or not os.path.isdir(results_path):
        return 0
    return active_ttl if get_currently_running_tasks(results_path) else idle_ttl


def _get_cached_run_overview_payload(
    cache: dict, cache_key: tuple, ttl: int, *, run_is_active: bool = False
):
    if ttl <= 0:
        return None
    cached = cache.get(cache_key)
    if not cached:
        return None
    payload, cached_at, was_active = cached if len(cached) == 3 else (*cached, None)
    if was_active and not run_is_active:
        cache.pop(cache_key, None)
        return None
    if (time.time() - cached_at) < ttl:
        return payload
    cache.pop(cache_key, None)
    return None


def _store_cached_run_overview_payload(
    cache: dict, cache_key: tuple, ttl: int, payload, *, run_is_active: bool = False
):
    if ttl > 0:
        cache[cache_key] = (payload, time.time(), run_is_active)


def _clear_run_overview_caches(
    action_space: str,
    observation_type: str,
    model_name: str,
    run_id: Optional[str] = None,
):
    prefix = (action_space, observation_type, model_name)
    run_id_key = run_id or ""
    for cache in (RUN_BRIEF_CACHE, RUN_TIME_CACHE, RUN_TIME_AGGREGATE_CACHE):
        for key in list(cache.keys()):
            if key[:3] != prefix:
                continue
            if run_id is not None and (len(key) < 4 or key[3] != run_id_key):
                continue
            cache.pop(key, None)
    if run_id is not None:
        clear_run_overview_index_files(
            get_results_path(action_space, observation_type, model_name, run_id)
        )


# ---------------------------------------------------------------------------
# Completion count cache
# ---------------------------------------------------------------------------


# Hides stale mirror dirs left in results/ by the old HPC sync.
HPC_MIRROR_MARKER = ".hpc_mirror"


def is_hpc_mirror(results_path) -> bool:
    """True for a run dir carrying the .hpc_mirror marker."""
    return bool(results_path) and os.path.isfile(
        os.path.join(results_path, HPC_MIRROR_MARKER)
    )


def get_run_completed_count_cached(
    action_space,
    observation_type,
    model_name,
    run_id,
    force_refresh=False,
    no_googledrive=True,
    task_list=None,
):
    """Get completed task count for a run, using cache if available.
    If force_refresh=True (e.g. for the current running run), bypass cache and compute fresh.
    When no_googledrive=True (default), exclude Google Drive tasks from counts.
    If task_list is provided, reuse it instead of loading the run task list again.
    """
    from task_data import load_task_list, get_task_list_for_run

    config_key = f"{action_space}/{observation_type}/{model_name}"
    cache_key = (
        f"{run_id}:no_googledrive={no_googledrive}" if no_googledrive else run_id
    )
    task_list_total = None
    if task_list is not None:
        task_list_total = sum(
            len(task_ids)
            for task_ids in task_list.values()
            if isinstance(task_ids, list)
        )

    # Use cache unless force_refresh (e.g. current in-progress run)
    if not force_refresh and config_key in RUN_COMPLETION_CACHE:
        if cache_key in RUN_COMPLETION_CACHE[config_key]:
            cached_count = RUN_COMPLETION_CACHE[config_key][cache_key]
            if task_list_total is None or cached_count >= task_list_total:
                return cached_count

    # Cache miss or force refresh - compute it
    if run_id:
        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        if task_list is None:
            task_list = (
                get_task_list_for_run(results_path, no_googledrive=no_googledrive)
                if results_path and os.path.isdir(results_path)
                else load_task_list()
            )
    else:
        results_path = None
        if task_list is None:
            task_list = load_task_list()

    # Fast path: when we have a specific run, count completed by result.txt existence
    completed_count = 0
    if results_path and os.path.isdir(results_path):
        for task_type, task_ids in task_list.items():
            for task_id in task_ids if isinstance(task_ids, list) else []:
                _rf = os.path.join(results_path, task_type, task_id, "result.txt")
                if os.path.isfile(_rf):
                    try:
                        with open(_rf, "r") as _f:
                            if _f.readline().strip().upper() == "ERROR":
                                continue
                    except Exception:
                        pass
                    completed_count += 1
    else:
        from task_status import get_task_status_brief_with_config

        for task_type, task_ids in task_list.items():
            for task_id in task_ids:
                task_status = get_task_status_brief_with_config(
                    task_type,
                    task_id,
                    action_space,
                    observation_type,
                    model_name,
                    run_id,
                )
                if task_status.get("status", "").startswith("Done"):
                    completed_count += 1

    # Active-run monotonic floor: a fresh count from an active run is computed
    # by a non-atomic stat sweep of every task dir; on Lustre a transient
    # isfile() failure is swallowed and undercounts, making the displayed count
    # dip then recover. Hold the per-run high-water mark on the active
    # (force_refresh) path so the count never moves backward. Reset when the
    # task set changes (rerun) and clear when the run goes idle so the fresh
    # count becomes authoritative again.
    hw_key = (config_key, cache_key)
    total_for_floor = sum(
        len(task_ids) for task_ids in task_list.values() if isinstance(task_ids, list)
    )
    if force_refresh:
        prev = RUN_COMPLETION_HIGH_WATER.get(hw_key)
        if prev is not None:
            prev_count, prev_total = prev
            if prev_total is not None and prev_total != total_for_floor:
                prev_count = 0
            if completed_count < prev_count:
                completed_count = prev_count
        RUN_COMPLETION_HIGH_WATER[hw_key] = (completed_count, total_for_floor)
    else:
        RUN_COMPLETION_HIGH_WATER.pop(hw_key, None)

    # Only cache when the run is not active (force_refresh=False).
    # Active-run counts are always recomputed fresh; caching them here would
    # leave a stale entry that gets served once the run finishes and
    # force_refresh flips back to False.
    if not force_refresh:
        if config_key not in RUN_COMPLETION_CACHE:
            RUN_COMPLETION_CACHE[config_key] = {}
        RUN_COMPLETION_CACHE[config_key][cache_key] = completed_count

        # Save cache periodically (every 10 updates to avoid too frequent disk writes)
        if sum(len(runs) for runs in RUN_COMPLETION_CACHE.values()) % 10 == 0:
            save_run_completion_cache()

    return completed_count
