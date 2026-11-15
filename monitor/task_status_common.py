"""Shared helpers for monitor task status payloads."""

import json
import os
from datetime import datetime
from typing import Optional

from diagnosis_utils import load_saved_llm_diagnosis
from diagnosis_text_utils import (
    sanitize_explanation_text as _diagnosis_sanitize_explanation_text,
)
from diagnosis_text_utils import (
    load_task_llm_diagnosis as _diagnosis_load_task_llm_diagnosis,
)
from diagnosis_text_utils import (
    load_task_llm_diagnosis_brief as _diagnosis_load_task_llm_diagnosis_brief,
)
from state1_mismatch import (
    task_has_state1_mismatch as _task_has_state1_mismatch,
)
from task_data import get_task_info
from wrong_data import task_wrong_data_flags as _task_wrong_data_flags

MONITOR_STATUS_SNAPSHOT_FILENAME = "monitor_status.json"


def _task_status_extra_flags(result_dir: str) -> dict:
    """Wrong-data flags + GT-rollout mismatch flag, merged for task-status payloads."""
    flags = dict(_task_wrong_data_flags(result_dir))
    flags["state1_mismatch"] = _task_has_state1_mismatch(result_dir)
    return flags


_EMPTY_EXTRA_FLAGS = {
    "llm_wrong_data": False,
    "llm_wrong_data_tutorial": False,
    "llm_wrong_data_evaluation": False,
    "state1_mismatch": False,
}


def _status_for_worker_phase(default_status: str, worker_phase: Optional[str]) -> str:
    """Prefer the live worker phase label when the monitor knows it.

    A claimed task may still be waiting on VM creation. Only the explicit
    ``stepping`` phase means the agent loop has started.
    """
    if worker_phase == "preparing":
        return "Preparing"
    if worker_phase == "evaluating":
        return "Evaluating"
    if worker_phase == "stepping" and default_status in ("Preparing", "Initializing"):
        return "Running"
    return default_status


def _get_live_activity_last_update(
    result_dir: str, fallback: Optional[str] = None
) -> Optional[str]:
    """Prefer a fresh activity timestamp for active tasks over stale result.txt mtimes."""
    latest_mtime = None
    for filename in ("runtime.log", "traj.jsonl"):
        path = os.path.join(result_dir, filename)
        if not os.path.isfile(path):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        latest_mtime = mtime if latest_mtime is None else max(latest_mtime, mtime)

    if latest_mtime is None:
        return fallback

    return datetime.fromtimestamp(latest_mtime).strftime("%Y-%m-%d %H:%M:%S")


def _sanitize_explanation_text(
    text: Optional[str],
    task_type: Optional[str] = None,
    task_id: Optional[str] = None,
    truncate: bool = True,
) -> Optional[str]:
    return _diagnosis_sanitize_explanation_text(
        text,
        task_type=task_type,
        task_id=task_id,
        truncate=truncate,
        get_task_info_fn=get_task_info,
    )


def _load_task_llm_diagnosis(result_dir: str) -> Optional[dict]:
    return _diagnosis_load_task_llm_diagnosis(
        result_dir,
        load_saved_llm_diagnosis_fn=load_saved_llm_diagnosis,
        get_task_info_fn=get_task_info,
    )


def _load_task_llm_diagnosis_brief(result_dir: str) -> Optional[dict]:
    return _diagnosis_load_task_llm_diagnosis_brief(
        result_dir,
        load_saved_llm_diagnosis_fn=load_saved_llm_diagnosis,
        get_task_info_fn=get_task_info,
    )


def _read_last_line_fast(path: str, max_bytes: int = 16384) -> Optional[str]:
    """Read the last complete non-empty line without assuming short JSONL lines."""
    try:
        with open(path, "rb") as f:
            size = os.path.getsize(path)
            if size == 0:
                return None
            window = max(1, max_bytes)
            while True:
                start = max(0, size - window)
                f.seek(start)
                data = f.read(size - start)
                end = len(data.rstrip(b"\r\n"))
                if end <= 0:
                    if start == 0:
                        return None
                    window = min(size, window * 2)
                    continue

                line_start = data.rfind(b"\n", 0, end)
                if line_start >= 0:
                    line = data[line_start + 1 : end].strip()
                    return line.decode("utf-8", errors="replace") if line else None
                if start == 0:
                    line = data[:end].strip()
                    return line.decode("utf-8", errors="replace") if line else None
                window = min(size, window * 2)
    except Exception:
        return None


def _format_action_timestamp(ts: Optional[str]) -> Optional[str]:
    """Convert action_timestamp (YYYYMMDD@HHMMSS) to display string."""
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y%m%d@%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _parse_last_step_snapshot(last_line: Optional[str]) -> dict:
    """Parse minimal fields from the last traj.jsonl line."""
    out = {
        "step_num": 0,
        "action_timestamp": None,
        "done": False,
        "error": False,
    }
    if not last_line:
        return out
    try:
        step = json.loads(last_line)
    except Exception:
        return out

    step_num = step.get("step_num")
    parsed_step_num = 0
    try:
        if isinstance(step_num, (int, float)):
            parsed_step_num = int(step_num)
        elif isinstance(step_num, str) and step_num.strip():
            parsed_step_num = int(float(step_num.strip()))
    except Exception:
        parsed_step_num = 0

    out["step_num"] = max(0, parsed_step_num)
    out["action_timestamp"] = step.get("action_timestamp")
    out["done"] = bool(step.get("done"))
    out["error"] = bool(step.get("Error"))
    return out


def _read_monitor_status_snapshot(result_dir: str) -> Optional[dict]:
    """Read the worker-written monitor status sidecar if it is usable."""
    path = os.path.join(result_dir, MONITOR_STATUS_SNAPSHOT_FILENAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    out = {
        "step_num": 0,
        "action_timestamp": data.get("action_timestamp"),
        "done": bool(data.get("done")),
        "error": bool(data.get("error")),
    }
    try:
        step_num = data.get("step_num")
        if isinstance(step_num, (int, float)):
            out["step_num"] = max(0, int(step_num))
        elif isinstance(step_num, str) and step_num.strip():
            out["step_num"] = max(0, int(float(step_num.strip())))
    except Exception:
        out["step_num"] = 0

    return out


def _read_traj_stats_fast(path: str) -> tuple[int, Optional[str], Optional[str]]:
    """Read traj.jsonl in one pass. Return (line_count, last_line, last_action_timestamp)."""
    try:
        count = 0
        last_line = None
        last_ts = None
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    count += 1
                    last_line = line
                    try:
                        obj = json.loads(line)
                        ts = obj.get("action_timestamp")
                        if ts:
                            last_ts = ts
                    except Exception:
                        pass
                if count > 10000:
                    break
        return (count, last_line, last_ts)
    except Exception:
        return (0, None, None)


_IMAGE_VARIANT_SUFFIXES = (".png", ".webp")


def resolve_image_variant(result_dir: str, name: str) -> Optional[str]:
    """Return an existing screenshot basename for ``name``, trying both
    lossless container formats.

    Step screenshots were originally written as PNG; the archive converter
    rewrites them to lossless WebP. Trajectories and older reports still
    reference the ``.png`` spelling, so every reader resolves through here.
    """
    if not result_dir or not name:
        return None
    if os.path.exists(os.path.join(result_dir, name)):
        return name
    stem, _, ext = name.rpartition(".")
    if not stem or "/" in ext:
        return None
    for suffix in _IMAGE_VARIANT_SUFFIXES:
        if suffix == "." + ext:
            continue
        candidate = stem + suffix
        if os.path.exists(os.path.join(result_dir, candidate)):
            return candidate
    return None


def _find_initial_screenshot(result_dir: str) -> Optional[str]:
    """Find the best available screenshot file for a task result directory.

    `post_setup.png` is produced by --setup_only sweeps (no agent loop, no
    final_state). Falling through to it lets the monitor render those runs.
    """
    for name in (
        "final_state.png",
        "initial_state.png",
        "step_0.png",
        "post_setup.png",
    ):
        resolved = resolve_image_variant(result_dir, name)
        if resolved:
            return resolved
    return None


def _read_recording_unavailable_reason(result_dir: str) -> Optional[str]:
    """Read recording_unavailable.txt if present."""
    path = os.path.join(result_dir, "recording_unavailable.txt")
    if not os.path.isfile(path):
        return None
    try:
        text = open(path, "r", encoding="utf-8", errors="replace").read().strip()
        return text or None
    except Exception:
        return None


def _format_duration(seconds: Optional[float]) -> Optional[str]:
    """Format seconds into human-readable duration string."""
    if seconds is None:
        return None
    try:
        seconds_float = max(0.0, float(seconds))
    except Exception:
        return None
    if 0.0 < seconds_float < 1.0:
        if seconds_float < 0.01:
            return "<0.01s"
        return f"{seconds_float:.2f}s"
    total = int(round(seconds_float))
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"
