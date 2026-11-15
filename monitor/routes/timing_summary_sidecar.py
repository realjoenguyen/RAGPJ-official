from __future__ import annotations

import json
import os
import time
from typing import Any

MONITOR_TIMING_SUMMARY_FILENAME = "monitor_timing_summary.json"
MONITOR_TIMING_SUMMARY_VERSION = 2


def _traj_stat(traj_file: str) -> os.stat_result | None:
    try:
        return os.stat(traj_file)
    except OSError:
        return None


def _summary_path(task_dir: str) -> str:
    return os.path.join(task_dir, MONITOR_TIMING_SUMMARY_FILENAME)


def _valid_summary_payload(
    payload: Any,
    traj_stat: os.stat_result | None,
    *,
    allow_stale: bool,
) -> dict | None:
    if not isinstance(payload, dict):
        return None
    if payload.get("version") != MONITOR_TIMING_SUMMARY_VERSION:
        return None

    summary = payload.get("summary")
    if not isinstance(summary, dict):
        return None

    if traj_stat is None:
        return summary

    source_size = payload.get("source_size")
    source_mtime_ns = payload.get("source_mtime_ns")

    if allow_stale:
        try:
            if source_size is not None and int(source_size) > int(traj_stat.st_size):
                return None
        except (TypeError, ValueError):
            return None
        return summary

    try:
        if int(source_size) != int(traj_stat.st_size):
            return None
        if int(source_mtime_ns) != int(traj_stat.st_mtime_ns):
            return None
    except (TypeError, ValueError):
        return None
    return summary


def read_monitor_timing_summary(
    task_dir: str,
    traj_file: str,
    *,
    allow_stale: bool = False,
) -> dict | None:
    """Read a compact per-task timing summary if it matches traj.jsonl."""
    path = _summary_path(task_dir)
    if not os.path.isfile(path):
        return None
    traj_stat = _traj_stat(traj_file)
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return _valid_summary_payload(payload, traj_stat, allow_stale=allow_stale)


def write_monitor_timing_summary(
    task_dir: str,
    traj_file: str,
    summary: dict,
) -> None:
    """Atomically write a compact per-task timing summary for monitor reads."""
    if not task_dir or not isinstance(summary, dict):
        return
    traj_stat = _traj_stat(traj_file)
    payload = {
        "version": MONITOR_TIMING_SUMMARY_VERSION,
        "source_size": int(traj_stat.st_size) if traj_stat is not None else None,
        "source_mtime_ns": (
            int(traj_stat.st_mtime_ns) if traj_stat is not None else None
        ),
        "updated_at": time.time(),
        "summary": summary,
    }
    final_path = _summary_path(task_dir)
    tmp_path = os.path.join(
        task_dir, f".{MONITOR_TIMING_SUMMARY_FILENAME}.tmp.{os.getpid()}"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp_path, final_path)
    except OSError:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
