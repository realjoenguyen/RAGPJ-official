"""Brief task status, homepage scans, and ordered task navigation."""

import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional

from diagnosis_utils import LLM_FAILURE_ANALYSIS_JSON_FILENAME
from host_utils import _get_task_vm_host_label
from run_utils import (
    get_results_path,
    get_currently_running_tasks,
    get_task_worker_phase_map,
)
from scoring import parse_result_score as _parse_result_score
from state import (
    MAX_STEPS,
    TASK_STATUS_CACHE,
    DONE_STABILITY_PERIOD,
    ORDERED_LIST_CACHE,
    ORDERED_LIST_CACHE_TTL,
)
from state1_mismatch import (
    task_has_state1_mismatch_fast as _task_has_state1_mismatch_fast,
)
from task_data import (
    load_task_list,
    get_task_info,
    get_task_info_from_results,
    get_task_infos_for_list,
    get_task_list_for_run,
    task_max_steps,
)
from task_filtering import normalize_task_filter as _normalize_task_filter
from task_status_common import (
    _EMPTY_EXTRA_FLAGS,
    _format_action_timestamp,
    _get_live_activity_last_update,
    _load_task_llm_diagnosis,
    _parse_last_step_snapshot,
    _read_last_line_fast,
    _read_monitor_status_snapshot,
    _read_recording_unavailable_reason,
    _read_traj_stats_fast,
    _status_for_worker_phase,
    _task_status_extra_flags,
    resolve_image_variant,
)
from wrong_data import task_has_wrong_data_diagnosis as _task_has_wrong_data_diagnosis
from wrong_data import task_wrong_data_flags as _task_wrong_data_flags


MONITOR_BRIEF_INDEX_FILENAME = "monitor_brief_index.json"
_MONITOR_BRIEF_INDEX_VERSION = 2


def _brief_task_item(task_type, task_id, task_status, results_path=None):
    task_info = get_task_info(task_type, task_id)
    if not task_info and results_path:
        task_info = get_task_info_from_results(task_type, task_id, results_path)
    instruction = (
        task_info.get("instruction", "No instruction provided")
        if task_info
        else "No task info available"
    )
    return {"id": task_id, "instruction": instruction, "status": task_status}


def _task_result_paths(results_path: str, task_type: str, task_id: str):
    result_dir = os.path.join(results_path, task_type, task_id)
    return (
        result_dir,
        os.path.join(result_dir, "result.txt"),
        os.path.join(result_dir, "traj.jsonl"),
    )


def _read_result_file_status(result_file: str) -> Optional[tuple[str, str]]:
    if not os.path.isfile(result_file):
        return None
    try:
        with open(result_file, "r", encoding="utf-8", errors="replace") as f:
            content = f.read().strip()
        if content.upper() == "ERROR":
            return ("Error (CAPTCHA/Verification)", "ERROR")
        m = re.search(r"-?\d+\.?\d*", content)
        return ("Done", m.group(0) if m else "0")
    except Exception:
        return ("Done", "0")


def _task_key_list(task_list: dict) -> list[tuple[str, str]]:
    keys: list[tuple[str, str]] = []
    for task_type, task_ids in (task_list or {}).items():
        if not isinstance(task_ids, list):
            continue
        for task_id in task_ids:
            keys.append((task_type, task_id))
    return keys


def _normalized_task_list_for_index(task_list: dict) -> dict:
    return {
        str(task_type): [str(task_id) for task_id in task_ids]
        for task_type, task_ids in (task_list or {}).items()
        if isinstance(task_ids, list)
    }


def _brief_index_path(results_path: str) -> str:
    return os.path.join(results_path, MONITOR_BRIEF_INDEX_FILENAME)


def _brief_index_active_set(raw_active_tasks) -> set[tuple[str, str]]:
    active_set: set[tuple[str, str]] = set()
    if not isinstance(raw_active_tasks, list):
        return active_set
    for item in raw_active_tasks:
        if not isinstance(item, dict):
            continue
        task_type = item.get("task_type")
        task_id = item.get("task_id")
        if task_type and task_id:
            active_set.add((str(task_type), str(task_id)))
    return active_set


def _payload_covers_task_list(payload: dict, task_list: dict) -> bool:
    if not isinstance(payload, dict):
        return False
    for task_type, task_ids in _normalized_task_list_for_index(task_list).items():
        items = payload.get(task_type)
        if not isinstance(items, list):
            return False
        seen = {str(item.get("id")) for item in items if isinstance(item, dict)}
        if seen != set(task_ids):
            return False
    return True


def _read_run_brief_index(results_path: str, task_list: dict) -> Optional[dict]:
    path = _brief_index_path(results_path)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") != _MONITOR_BRIEF_INDEX_VERSION:
        return None
    if data.get("task_list") != _normalized_task_list_for_index(task_list):
        return None
    payload = data.get("payload")
    if not _payload_covers_task_list(payload, task_list):
        return None
    return data


def _write_run_brief_index(
    results_path: str,
    task_list: dict,
    payload: dict,
    active_set: set[tuple[str, str]],
    scan_started_at: Optional[float] = None,
) -> None:
    if not results_path or not os.path.isdir(results_path):
        return
    path = _brief_index_path(results_path)
    tmp_path = f"{path}.tmp"
    data = {
        "version": _MONITOR_BRIEF_INDEX_VERSION,
        "created_at": time.time(),
        "scan_started_at": scan_started_at,
        "task_list": _normalized_task_list_for_index(task_list),
        "active_tasks": [
            {"task_type": task_type, "task_id": task_id}
            for task_type, task_id in sorted(active_set)
        ],
        "payload": payload,
    }
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=True, separators=(",", ":"))
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except Exception:
            pass


def get_task_status_brief_with_config(
    task_type, task_id, action_space, observation_type, model_name, run_id=None
):
    """
    Get brief status info for a task, without detailed step data, for fast homepage loading.
    """
    from model_args import get_model_args

    results_path = get_results_path(action_space, observation_type, model_name, run_id)
    max_steps = MAX_STEPS

    model_args = get_model_args(action_space, observation_type, model_name, run_id)
    if model_args and "max_steps" in model_args:
        max_steps = model_args["max_steps"]
    max_steps = task_max_steps(task_type, task_id, max_steps, model_args)

    cache_key = f"{task_type}_{task_id}_{action_space}_{observation_type}_{model_name}"

    current_time = time.time()
    last_cache_time = None
    if (
        results_path in TASK_STATUS_CACHE
        and cache_key in TASK_STATUS_CACHE[results_path]
    ):
        cached_status, cached_time = TASK_STATUS_CACHE[results_path][cache_key]
        last_cache_time = cached_time
        if cached_status["status"].startswith("Done"):
            if current_time - cached_time >= DONE_STABILITY_PERIOD:
                result_dir = os.path.join(results_path, task_type, task_id)
                result_file = os.path.join(result_dir, "result.txt")
                if os.path.isfile(result_file):
                    try:
                        with open(result_file, "r", encoding="utf-8") as f:
                            fresh_result = f.read().strip()
                        out = dict(cached_status)
                        out["result"] = fresh_result
                        out["llm_diagnosis"] = None
                        out.update(_task_status_extra_flags(result_dir))
                        return out
                    except Exception:
                        pass
                out = dict(cached_status)
                out["llm_diagnosis"] = None
                out.update(_task_status_extra_flags(result_dir))
                return out

    result_dir = os.path.join(results_path, task_type, task_id)

    if not os.path.exists(result_dir):
        return {
            "status": "Not Started",
            "progress": 0,
            "max_steps": max_steps,
            "last_update": None,
            "vm_host": None,
            "result": None,
            "result_score": None,
            "evaluation_details": None,
            "llm_diagnosis": None,
            **_EMPTY_EXTRA_FLAGS,
        }

    traj_file = os.path.join(result_dir, "traj.jsonl")
    log_file = os.path.join(result_dir, "runtime.log")
    result_file = os.path.join(result_dir, "result.txt")
    vm_host = _get_task_vm_host_label(result_dir, model_args=model_args)

    if not os.path.exists(traj_file):
        return {
            "status": "Preparing",
            "progress": 0,
            "max_steps": max_steps,
            "last_update": datetime.fromtimestamp(
                os.path.getmtime(result_dir)
            ).strftime("%Y-%m-%d %H:%M:%S"),
            "vm_host": vm_host,
            "result": None,
            "result_score": None,
            "evaluation_details": None,
            "llm_diagnosis": None,
            **_task_status_extra_flags(result_dir),
        }

    last_line = _read_last_line_fast(traj_file)
    last_snapshot = _parse_last_step_snapshot(last_line)
    step_count = last_snapshot.get("step_num") or 0
    last_step_data = None
    if not last_snapshot or (
        step_count == 0
        and not last_snapshot.get("done")
        and not last_snapshot.get("error")
        and not last_snapshot.get("action_timestamp")
    ):
        return {
            "status": "Initializing",
            "progress": 0,
            "max_steps": max_steps,
            "last_update": datetime.fromtimestamp(os.path.getmtime(traj_file)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "vm_host": vm_host,
            "result": None,
            "result_score": None,
            "evaluation_details": None,
            "llm_diagnosis": None,
            **_task_status_extra_flags(result_dir),
        }
    try:
        if last_line:
            last_step_data = json.loads(last_line)
    except Exception:
        last_step_data = None

    status = "Running"

    if last_step_data:
        if last_step_data.get("done", False):
            status = "Done"
        elif last_step_data.get("Error", False):
            status = "Error"

    if os.path.exists(log_file) and status == "Running":
        try:
            result = subprocess.run(
                ["tail", "-n", "2", log_file],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                log_tail = result.stdout
                if "message_exit: True" in log_tail:
                    status = "Done (Message Exit)"
                elif "thought_exit: True" in log_tail:
                    status = "Done (Thought Exit)"
        except Exception:
            pass

    if step_count >= max_steps:
        status = "Done (Max Steps)"

    last_update = "None"
    if last_step_data and "action_timestamp" in last_step_data:
        formatted = _format_action_timestamp(last_step_data.get("action_timestamp"))
        if formatted:
            last_update = formatted

    result_content = None
    result_score = None
    evaluation_details = None
    if status.startswith("Done") and os.path.exists(result_file):
        try:
            with open(result_file, "r") as f:
                result_content = f.read().strip()
        except Exception:
            result_content = "Result file not found"
        # Detect ERROR marker (e.g. CAPTCHA/verification blocked tasks)
        if result_content and result_content.upper() == "ERROR":
            status = "Error (CAPTCHA/Verification)"
        result_score = _parse_result_score(result_content)
        if not (result_score is not None and result_score > 0.9):
            for detail_file in ("evaluation_details.txt", "evaluation_feedback.txt"):
                detail_path = os.path.join(result_dir, detail_file)
                if os.path.isfile(detail_path):
                    try:
                        with open(
                            detail_path, "r", encoding="utf-8", errors="replace"
                        ) as f:
                            evaluation_details = f.read().strip()
                        if evaluation_details:
                            break
                    except Exception:
                        pass

    if result_score is None:
        result_score = _parse_result_score(result_content)
    status_dict = {
        "status": status,
        "progress": step_count,
        "max_steps": max_steps,
        "last_update": last_update,
        "vm_host": vm_host,
        "result": result_content,
        "result_score": result_score,
        "evaluation_details": evaluation_details,
        "llm_diagnosis": None,
        **_task_status_extra_flags(result_dir),
    }

    if results_path not in TASK_STATUS_CACHE:
        TASK_STATUS_CACHE[results_path] = {}

    if status.startswith("Done") or status == "Error":
        current_time = last_cache_time if last_cache_time else current_time
        TASK_STATUS_CACHE[results_path][cache_key] = (status_dict, current_time)

    return status_dict


def get_task_status_brief(task_type, task_id):
    from model_args import get_default_config

    default_config = get_default_config()
    return get_task_status_brief_with_config(
        task_type,
        task_id,
        default_config["action_space"],
        default_config["observation_type"],
        default_config["model_name"],
    )


def _prescan_task_dir_files(task_dir: str) -> dict:
    task_data = {
        "has_result": False,
        "has_traj": False,
        "result_mtime": None,
        "has_analysis": False,
    }
    try:
        with os.scandir(task_dir) as files:
            for f in files:
                if f.name == "result.txt":
                    task_data["has_result"] = True
                    try:
                        task_data["result_mtime"] = f.stat(
                            follow_symlinks=False
                        ).st_mtime
                    except OSError:
                        pass
                elif f.name == "traj.jsonl":
                    task_data["has_traj"] = True
                elif f.name == LLM_FAILURE_ANALYSIS_JSON_FILENAME:
                    task_data["has_analysis"] = True
    except OSError:
        pass
    return task_data


def _prescan_task_type_dir(task_type_path: str) -> dict:
    """Pre-scan a task_type directory with os.scandir() to batch NFS readdir calls."""
    index = {}
    if not os.path.isdir(task_type_path):
        return index
    try:
        with os.scandir(task_type_path) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                index[entry.name] = _prescan_task_dir_files(entry.path)
    except OSError:
        pass
    return index


def _monitor_task_scan_worker_count(task_type_count: int) -> int:
    if task_type_count <= 0:
        return 0
    try:
        configured = int(os.getenv("MONITOR_TASK_SCAN_WORKERS", "8"))
    except (TypeError, ValueError):
        configured = 8
    return max(1, min(configured, task_type_count))


def _monitor_task_item_worker_count(task_count: int) -> int:
    if task_count <= 0:
        return 0
    try:
        configured = int(os.getenv("MONITOR_TASK_ITEM_WORKERS", "16"))
    except (TypeError, ValueError):
        configured = 16
    return max(1, min(configured, task_count))


def _prescan_task_type_dirs(results_path: str, task_list: dict) -> dict:
    """Pre-scan task-type result directories with bounded I/O parallelism."""
    task_types = [
        task_type
        for task_type, task_ids in (task_list or {}).items()
        if isinstance(task_ids, list)
    ]
    if not task_types:
        return {}

    def _scan(task_type: str):
        task_type_path = os.path.join(results_path, task_type)
        return task_type, _prescan_task_type_dir(task_type_path)

    max_workers = _monitor_task_scan_worker_count(len(task_types))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return dict(pool.map(_scan, task_types))


def _prescan_task_dirs_for_keys(
    results_path: str,
    task_keys: set[tuple[str, str]],
) -> dict:
    prescans: dict[str, dict] = {}
    for task_type, task_id in task_keys:
        task_dir = os.path.join(results_path, task_type, task_id)
        prescans.setdefault(task_type, {})[task_id] = _prescan_task_dir_files(task_dir)
    return prescans


def _get_task_status_for_filter_fast_prescanned(
    results_path: str,
    task_type: str,
    task_id: str,
    prescan: dict,
    *,
    prefer_live_traj: bool = False,
) -> tuple:
    """Like _get_task_status_for_filter_fast but uses prescanned dir data."""
    task_data = prescan.get(task_id)
    result_dir = os.path.join(results_path, task_type, task_id)
    traj_file = os.path.join(result_dir, "traj.jsonl")

    if task_data is None:
        return ("Preparing", None, 0, None)

    if prefer_live_traj and task_data["has_traj"]:
        traj_status = _get_task_status_from_traj_fast(traj_file)
        if traj_status is not None:
            return traj_status

    if task_data["has_result"]:
        result_file = os.path.join(result_dir, "result.txt")
        try:
            with open(result_file, "r", encoding="utf-8", errors="replace") as f:
                content = f.read().strip()
            if content.upper() == "ERROR":
                last_update = (
                    datetime.fromtimestamp(task_data["result_mtime"]).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                    if task_data["result_mtime"]
                    else None
                )
                return ("Error (CAPTCHA/Verification)", "ERROR", 0, last_update)
            m = re.search(r"-?\d+\.?\d*", content)
            score_str = m.group(0) if m else "0"
            last_update = (
                datetime.fromtimestamp(task_data["result_mtime"]).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                if task_data["result_mtime"]
                else None
            )
            return ("Done", score_str, 0, last_update)
        except Exception:
            return ("Done", "0", 0, None)

    if not task_data["has_traj"]:
        return ("Preparing", None, 0, None)

    traj_status = _get_task_status_from_traj_fast(traj_file)
    if traj_status is not None:
        return traj_status
    return ("Initializing", None, 0, None)


def _get_task_status_from_traj_fast(
    traj_file: str,
) -> Optional[tuple[str, Optional[str], int, Optional[str]]]:
    """Read progress/status directly from traj.jsonl for active homepage cards."""
    if not os.path.isfile(traj_file):
        return None

    result_dir = os.path.dirname(traj_file)
    last_snapshot = _read_monitor_status_snapshot(result_dir)
    if last_snapshot is None:
        last_snapshot = _parse_last_step_snapshot(_read_last_line_fast(traj_file))
    progress = last_snapshot.get("step_num") or 0

    if (
        progress == 0
        and not last_snapshot.get("done")
        and not last_snapshot.get("error")
        and not last_snapshot.get("action_timestamp")
    ):
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(traj_file)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except OSError:
            mtime = None
        return ("Initializing", None, 0, mtime)

    last_update = _format_action_timestamp(last_snapshot.get("action_timestamp"))
    if not last_update:
        _, _, last_action_ts = _read_traj_stats_fast(traj_file)
        last_update = _format_action_timestamp(last_action_ts)

    if progress <= 0:
        try:
            if os.path.getsize(traj_file) <= 256 * 1024:
                step_count, _, _ = _read_traj_stats_fast(traj_file)
                progress = step_count
        except OSError:
            pass

    if last_snapshot.get("done"):
        return ("Done", None, progress, last_update)
    if last_snapshot.get("error"):
        return ("Error", None, progress, last_update)
    return ("Running", None, progress, last_update)


def _build_prescanned_task_brief_item(
    *,
    results_path: str,
    task_type: str,
    task_id: str,
    prescan: dict,
    active_set: set[tuple[str, str]],
    worker_phase_by_task: dict,
    max_steps: int,
    model_args: Optional[dict],
    gt_rollout_run: bool,
    task_info_by_key: dict,
) -> dict:
    is_running = (task_type, task_id) in active_set
    status, result_content, progress, last_update = (
        _get_task_status_for_filter_fast_prescanned(
            results_path,
            task_type,
            task_id,
            prescan,
            prefer_live_traj=is_running,
        )
    )
    result_score = _parse_result_score(result_content)
    task_info = task_info_by_key.get((task_type, task_id)) or get_task_info_from_results(
        task_type, task_id, results_path
    )
    instruction = (
        task_info.get("instruction", "No instruction provided")
        if task_info
        else "No task info available"
    )
    task_prescan = prescan.get(task_id)
    task_result_dir = os.path.join(results_path, task_type, task_id)
    if task_prescan and not task_prescan.get("has_analysis"):
        wrong_data = {
            "llm_wrong_data": False,
            "llm_wrong_data_tutorial": False,
            "llm_wrong_data_evaluation": False,
        }
    else:
        wrong_data = _task_wrong_data_flags(task_result_dir)
    wrong_data["state1_mismatch"] = (
        _task_has_state1_mismatch_fast(task_result_dir)
        if gt_rollout_run and task_prescan and task_prescan.get("has_traj")
        else False
    )
    worker_phase = worker_phase_by_task.get((task_type, task_id))
    # When a task is currently being re-run (resumed run),
    # override stale status from old result.txt.
    if (
        is_running
        and status
        and (status.startswith("Done") or status.startswith("Error"))
    ):
        status = _status_for_worker_phase("Preparing", worker_phase)
        result_content = None
        result_score = None
    elif is_running:
        status = _status_for_worker_phase(status, worker_phase)
    if is_running:
        last_update = _get_live_activity_last_update(
            task_result_dir, fallback=last_update
        )
    status_dict = {
        "status": status,
        "progress": progress,
        "max_steps": task_max_steps(task_type, task_id, max_steps, model_args),
        "last_update": last_update,
        "vm_host": _get_task_vm_host_label(task_result_dir, model_args=model_args),
        "result": result_content,
        "result_score": result_score,
        "evaluation_details": None,
        "llm_diagnosis": None,
        **wrong_data,
        "currently_running": is_running,
    }
    return {"id": task_id, "instruction": instruction, "status": status_dict}


def _build_task_brief_items_for_keys(
    *,
    results_path: str,
    task_list: dict,
    prescans: dict,
    active_set: set[tuple[str, str]],
    worker_phase_by_task: dict,
    max_steps: int,
    model_args: Optional[dict],
    gt_rollout_run: bool,
    task_info_by_key: dict,
    task_keys: Optional[set[tuple[str, str]]] = None,
) -> dict[tuple[str, str], dict]:
    jobs = [
        (task_type, task_id)
        for task_type, task_id in _task_key_list(task_list)
        if task_keys is None or (task_type, task_id) in task_keys
    ]
    if not jobs:
        return {}

    def _build(job: tuple[str, str]) -> tuple[tuple[str, str], dict]:
        task_type, task_id = job
        item = _build_prescanned_task_brief_item(
            results_path=results_path,
            task_type=task_type,
            task_id=task_id,
            prescan=prescans.get(task_type, {}),
            active_set=active_set,
            worker_phase_by_task=worker_phase_by_task,
            max_steps=max_steps,
            model_args=model_args,
            gt_rollout_run=gt_rollout_run,
            task_info_by_key=task_info_by_key,
        )
        return (task_type, task_id), item

    max_workers = _monitor_task_item_worker_count(len(jobs))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return dict(pool.map(_build, jobs))


def _payload_from_task_items(task_list: dict, items_by_key: dict) -> dict:
    payload: dict = {}
    for task_type, task_ids in (task_list or {}).items():
        payload[task_type] = []
        for task_id in task_ids if isinstance(task_ids, list) else []:
            item = items_by_key.get((task_type, task_id))
            if item is not None:
                payload[task_type].append(item)
    return payload


def _merge_brief_index_payload(
    indexed_payload: dict,
    task_list: dict,
    overlay_items_by_key: dict[tuple[str, str], dict],
) -> Optional[dict]:
    if not _payload_covers_task_list(indexed_payload, task_list):
        return None
    payload: dict = {}
    for task_type, task_ids in (task_list or {}).items():
        payload[task_type] = []
        indexed_items = indexed_payload.get(task_type, [])
        indexed_by_id = {
            str(item.get("id")): item
            for item in indexed_items
            if isinstance(item, dict) and item.get("id") is not None
        }
        for task_id in task_ids if isinstance(task_ids, list) else []:
            key = (task_type, task_id)
            item = overlay_items_by_key.get(key) or indexed_by_id.get(str(task_id))
            if item is None:
                return None
            payload[task_type].append(item)
    return payload


def get_all_tasks_status_brief_with_config(
    action_space,
    observation_type,
    model_name,
    run_id=None,
    no_googledrive=True,
    use_brief_index=True,
):
    """Get brief status info for all tasks, for fast homepage loading."""
    from model_args import get_model_args

    results_path = (
        get_results_path(action_space, observation_type, model_name, run_id)
        if run_id
        else None
    )
    if run_id and results_path and os.path.isdir(results_path):
        task_list = get_task_list_for_run(results_path, no_googledrive=no_googledrive)
    else:
        task_list = load_task_list()
        if no_googledrive:
            from task_data import _filter_googledrive

            task_list = _filter_googledrive(task_list)
    result = {}

    if results_path and os.path.isdir(results_path):
        worker_phase_by_task = get_task_worker_phase_map(results_path)
        active_set = set(worker_phase_by_task)
        indexed_payload = None
        indexed_active_set: set[tuple[str, str]] = set()
        if use_brief_index:
            brief_index = _read_run_brief_index(results_path, task_list)
            if brief_index is not None and "scan_started_at" not in brief_index:
                # Rebuild legacy indexes once so their freshness cutoff is
                # captured before the payload scan begins.
                brief_index = None
            if brief_index is not None:
                indexed_payload = brief_index.get("payload")
                indexed_active_set = _brief_index_active_set(
                    brief_index.get("active_tasks")
                )
                overlay_set = active_set | indexed_active_set
                if not overlay_set:
                    return indexed_payload

        max_steps = MAX_STEPS
        model_args = get_model_args(action_space, observation_type, model_name, run_id)
        if model_args and "max_steps" in model_args:
            max_steps = model_args["max_steps"]
        gt_rollout_run = bool(
            isinstance(model_args, dict) and model_args.get("gt_rollout")
        )
        task_info_by_key = get_task_infos_for_list(task_list)

        if indexed_payload is not None:
            overlay_set = active_set | indexed_active_set
            index_scan_started_at = brief_index.get("scan_started_at")
            prescans = _prescan_task_dirs_for_keys(results_path, overlay_set)
            overlay_items = _build_task_brief_items_for_keys(
                results_path=results_path,
                task_list=task_list,
                prescans=prescans,
                active_set=active_set,
                worker_phase_by_task=worker_phase_by_task,
                max_steps=max_steps,
                model_args=model_args,
                gt_rollout_run=gt_rollout_run,
                task_info_by_key=task_info_by_key,
                task_keys=overlay_set,
            )
            merged_payload = _merge_brief_index_payload(
                indexed_payload, task_list, overlay_items
            )
            if merged_payload is not None:
                _write_run_brief_index(
                    results_path,
                    task_list,
                    merged_payload,
                    active_set,
                    scan_started_at=index_scan_started_at,
                )
                return merged_payload

        scan_started_at = time.time()
        prescans = _prescan_task_type_dirs(results_path, task_list)
        items_by_key = _build_task_brief_items_for_keys(
            results_path=results_path,
            task_list=task_list,
            prescans=prescans,
            active_set=active_set,
            worker_phase_by_task=worker_phase_by_task,
            max_steps=max_steps,
            model_args=model_args,
            gt_rollout_run=gt_rollout_run,
            task_info_by_key=task_info_by_key,
        )
        result = _payload_from_task_items(task_list, items_by_key)
        _write_run_brief_index(
            results_path,
            task_list,
            result,
            active_set,
            scan_started_at=scan_started_at,
        )
        return result

    for task_type, task_ids in task_list.items():
        result[task_type] = []
        for task_id in task_ids:
            task_status = get_task_status_brief_with_config(
                task_type, task_id, action_space, observation_type, model_name, run_id
            )
            result[task_type].append(
                _brief_task_item(task_type, task_id, task_status, results_path)
            )

    if run_id and results_path:
        worker_phase_by_task = get_task_worker_phase_map(results_path)
        active_set = set(worker_phase_by_task)
        for task_type, items in result.items():
            for item in items:
                st = item["status"]
                is_active = (task_type, item["id"]) in active_set
                worker_phase = worker_phase_by_task.get((task_type, item["id"]))
                # If a task is currently running (has worker file) but its
                # result.txt says ERROR (e.g. from a prior CAPTCHA timeout),
                # override the status to "Preparing" since it's being re-run.
                cur_st = st.get("status") or ""
                if is_active and (
                    cur_st.startswith("Done") or cur_st.startswith("Error")
                ):
                    st = {
                        **st,
                        "status": _status_for_worker_phase("Preparing", worker_phase),
                        "result": None,
                        "result_score": None,
                    }
                elif is_active:
                    st = {
                        **st,
                        "status": _status_for_worker_phase(cur_st, worker_phase),
                    }
                if is_active:
                    st = {
                        **st,
                        "last_update": _get_live_activity_last_update(
                            os.path.join(results_path, task_type, item["id"]),
                            fallback=st.get("last_update"),
                        ),
                    }
                item["status"] = {
                    **st,
                    "currently_running": is_active,
                }

    return result


def get_all_tasks_status_brief():
    task_list = load_task_list()
    result = {}
    for task_type, task_ids in task_list.items():
        result[task_type] = []
        for task_id in task_ids:
            task_status = get_task_status_brief(task_type, task_id)
            result[task_type].append(_brief_task_item(task_type, task_id, task_status))
    return result


def _minimal_task_status(result_dir):
    """Return a minimal task_status dict so the task detail page can still render."""
    initial_screenshot_file = None
    setup_failure_recording = False
    recording_unavailable_reason = None
    if result_dir and os.path.exists(result_dir):
        initial_screenshot_file = (
            resolve_image_variant(result_dir, "final_state.png")
            or resolve_image_variant(result_dir, "initial_state.png")
            or resolve_image_variant(result_dir, "step_0.png")
            or initial_screenshot_file
        )
        setup_failure_recording = os.path.exists(
            os.path.join(result_dir, "setup_failure_recording.mp4")
        )
        recording_unavailable_reason = _read_recording_unavailable_reason(result_dir)
    return {
        "status": "Error",
        "progress": 0,
        "total_steps": 0,
        "max_steps": 30,
        "last_update": None,
        "steps": [],
        "log_data": {
            "agent_responses": [],
            "exit_condition": None,
            "last_message": None,
        },
        "result": None,
        "result_score": None,
        "vnc_url": None,
        "vm_host": None,
        "initial_screenshot_file": initial_screenshot_file,
        "setup_failure_recording": setup_failure_recording,
        "recording_unavailable_reason": recording_unavailable_reason,
        "evaluation_details": None,
        "llm_diagnosis": _load_task_llm_diagnosis(result_dir),
        **_task_status_extra_flags(result_dir),
        "task_wall_time": None,
        "llm_time": None,
        "llm_time_per_step": None,
        "planner_to_judge_per_step": None,
        "avg_proposed_actions": None,
        "total_llm_tokens": None,
        "planner_percent_str": None,
        "grounding_percent_str": None,
        "select_percent_str": None,
        "deduplication_percent_str": None,
        "setup_time": None,
    }


def _get_config_from_request():
    """Resolve action_space, observation_type, model_name from request."""
    from flask import request
    from model_args import get_default_config

    a = request.args.get("action_space")
    o = request.args.get("observation_type")
    m = request.args.get("model_name")
    if a and o and m:
        return a, o, m
    default_config = get_default_config()
    return (
        a or default_config["action_space"],
        o or default_config["observation_type"],
        m or default_config["model_name"],
    )


def _get_task_status_for_filter_ordered_list(
    results_path: str, task_type: str, task_id: str
) -> tuple[str, Optional[str]]:
    """Minimal status + result for Prev/Next ordered list only."""
    _, result_file, traj_file = _task_result_paths(results_path, task_type, task_id)

    result_status = _read_result_file_status(result_file)
    if result_status is not None:
        return result_status

    if not os.path.isfile(traj_file):
        return ("Preparing", None)

    last_line = _read_last_line_fast(traj_file)
    if not last_line:
        return ("Initializing", None)
    try:
        step = json.loads(last_line)
        if step.get("done"):
            return ("Done", None)
        if step.get("Error"):
            return ("Error", None)
    except (json.JSONDecodeError, TypeError):
        pass
    return ("Running", None)


def _get_task_status_for_filter_fast(
    results_path: str, task_type: str, task_id: str
) -> tuple[str, Optional[str], int, Optional[str]]:
    """Lightweight status + result + progress for filtering."""
    _, result_file, traj_file = _task_result_paths(results_path, task_type, task_id)

    result_status = _read_result_file_status(result_file)
    if result_status is not None:
        status, score_str = result_status
        try:
            last_update = datetime.fromtimestamp(
                os.path.getmtime(result_file)
            ).strftime("%Y-%m-%d %H:%M:%S")
            progress = 0
            return (status, score_str, progress, last_update)
        except Exception:
            return (status, score_str, 0, None)

    if not os.path.isfile(traj_file):
        return ("Preparing", None, 0, None)

    traj_status = _get_task_status_from_traj_fast(traj_file)
    if traj_status is not None:
        return traj_status
    return ("Initializing", None, 0, None)


def _ordered_state1_mismatch_from_brief_index(results_path, task_list):
    """Use a fresh run brief index, rechecking tasks that may have changed."""
    args_path = os.path.join(results_path, "args.json")
    try:
        with open(args_path, "r", encoding="utf-8") as f:
            run_args = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(run_args, dict) or run_args.get("gt_rollout") is not True:
        return None

    brief_index = _read_run_brief_index(results_path, task_list)
    if brief_index is None:
        return None

    if "scan_started_at" not in brief_index:
        # Legacy indexes were timestamped after their payload scan, so they
        # cannot prove that a trajectory was unchanged during the scan.
        return None
    try:
        freshness_cutoff = float(brief_index["scan_started_at"])
    except (KeyError, TypeError, ValueError):
        return None

    indexed_by_key = {}
    payload = brief_index.get("payload")
    for task_type, items in (payload or {}).items():
        if not isinstance(items, list):
            return None
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                return None
            status = item.get("status")
            if not isinstance(status, dict) or "state1_mismatch" not in status:
                return None
            indexed_by_key[(task_type, str(item["id"]))] = item

    recorded_active = _brief_index_active_set(brief_index.get("active_tasks"))
    current_active = get_currently_running_tasks(results_path)
    recheck_keys = recorded_active | current_active
    ordered_keys = []
    for task_type, task_ids in task_list.items():
        for task_id in task_ids if isinstance(task_ids, list) else []:
            key = (task_type, str(task_id))
            item = indexed_by_key.get(key)
            if item is None:
                return None
            traj_path = os.path.join(results_path, task_type, task_id, "traj.jsonl")
            try:
                traj_mtime = os.path.getmtime(traj_path)
            except OSError:
                traj_mtime = None
            if traj_mtime is None or traj_mtime > freshness_cutoff:
                recheck_keys.add(key)
            ordered_keys.append((key, item))

    checked_flags = {}
    for task_type, task_id in recheck_keys:
        checked_flags[(task_type, str(task_id))] = _task_has_state1_mismatch_fast(
            os.path.join(results_path, task_type, task_id)
        )

    ordered = []
    for (task_type, task_id), item in ordered_keys:
        is_mismatch = checked_flags.get(
            (task_type, task_id),
            (item.get("status") or {}).get("state1_mismatch") is True,
        )
        if is_mismatch:
            ordered.append({"task_type": task_type, "task_id": task_id})
    return ordered


def get_ordered_task_list_filtered(
    action_space,
    observation_type,
    model_name,
    run_id,
    filter_name,
    no_googledrive=True,
):
    """Return list of {task_type, task_id} in same order as main page for the given filter."""
    results_path = (
        get_results_path(action_space, observation_type, model_name, run_id)
        if run_id
        else None
    )
    task_list = (
        get_task_list_for_run(results_path, no_googledrive=no_googledrive)
        if results_path and os.path.isdir(results_path)
        else load_task_list()
    )

    if filter_name == "all":
        ordered = []
        for task_type, task_ids in task_list.items():
            for task_id in task_ids:
                ordered.append({"task_type": task_type, "task_id": task_id})
        return ordered

    done_statuses = {
        "Done",
        "Done (Message Exit)",
        "Done (Max Steps)",
        "Done (Thought Exit)",
    }

    if results_path and os.path.isdir(results_path):
        if filter_name == "state1_mismatch":
            indexed = _ordered_state1_mismatch_from_brief_index(results_path, task_list)
            if indexed is not None:
                return indexed
            ordered = []
            for task_type, task_ids in task_list.items():
                for task_id in task_ids if isinstance(task_ids, list) else []:
                    task_result_dir = os.path.join(results_path, task_type, task_id)
                    if _task_has_state1_mismatch_fast(task_result_dir):
                        ordered.append({"task_type": task_type, "task_id": task_id})
            return ordered

        active_set = get_currently_running_tasks(results_path)
        if filter_name == "active" and active_set:
            ordered = []
            for task_type, task_ids in task_list.items():
                for task_id in task_ids if isinstance(task_ids, list) else []:
                    if (task_type, task_id) in active_set:
                        ordered.append({"task_type": task_type, "task_id": task_id})
            return ordered

        ordered = []
        for task_type, task_ids in task_list.items():
            for task_id in task_ids if isinstance(task_ids, list) else []:
                status, result_content = _get_task_status_for_filter_ordered_list(
                    results_path, task_type, task_id
                )
                is_done = status.startswith("Done")
                try:
                    score = float(result_content or 0) if result_content else 0.0
                except (TypeError, ValueError):
                    score = 0.0

                if filter_name == "active":
                    if (task_type, task_id) in active_set:
                        ordered.append({"task_type": task_type, "task_id": task_id})
                    elif status in ("Running", "Preparing", "Initializing"):
                        ordered.append({"task_type": task_type, "task_id": task_id})
                elif filter_name == "completed" and is_done:
                    ordered.append({"task_type": task_type, "task_id": task_id})
                elif filter_name == "completed_success" and is_done and score > 0.9:
                    ordered.append({"task_type": task_type, "task_id": task_id})
                elif filter_name == "completed_fail" and is_done and score == 0:
                    ordered.append({"task_type": task_type, "task_id": task_id})
                elif filter_name == "error" and status.startswith("Error"):
                    ordered.append({"task_type": task_type, "task_id": task_id})
                elif filter_name == "wrong_data":
                    task_result_dir = os.path.join(results_path, task_type, task_id)
                    if _task_has_wrong_data_diagnosis(task_result_dir):
                        ordered.append({"task_type": task_type, "task_id": task_id})
                elif filter_name == "wrong_data_tutorial":
                    task_result_dir = os.path.join(results_path, task_type, task_id)
                    if _task_wrong_data_flags(task_result_dir).get(
                        "llm_wrong_data_tutorial"
                    ):
                        ordered.append({"task_type": task_type, "task_id": task_id})
                elif filter_name == "wrong_data_evaluation":
                    task_result_dir = os.path.join(results_path, task_type, task_id)
                    if _task_wrong_data_flags(task_result_dir).get(
                        "llm_wrong_data_evaluation"
                    ):
                        ordered.append({"task_type": task_type, "task_id": task_id})
                elif filter_name == "state1_mismatch":
                    task_result_dir = os.path.join(results_path, task_type, task_id)
                    if _task_has_state1_mismatch_fast(task_result_dir):
                        ordered.append({"task_type": task_type, "task_id": task_id})
        return ordered

    data = get_all_tasks_status_brief_with_config(
        action_space,
        observation_type,
        model_name,
        run_id,
        no_googledrive=no_googledrive,
    )
    ordered = []

    def task_matches(task, status, filter_name):
        if filter_name == "all":
            return True
        if filter_name == "active":
            if task.get("status", {}).get("currently_running") is True:
                return True
            s = task.get("status", {}).get("status", "")
            return s in ("Running", "Preparing", "Initializing", "Evaluating")
        if filter_name == "completed":
            return status in done_statuses
        if filter_name == "completed_success":
            if status not in done_statuses:
                return False
            try:
                score = float(task.get("status", {}).get("result") or 0)
                return score > 0.9
            except (TypeError, ValueError):
                return False
        if filter_name == "completed_fail":
            if status not in done_statuses:
                return False
            try:
                score = float(task.get("status", {}).get("result"))
                return score == 0
            except (TypeError, ValueError):
                return False
        if filter_name == "error":
            return status.startswith("Error")
        if filter_name == "wrong_data":
            return task.get("status", {}).get("llm_wrong_data") is True
        if filter_name == "wrong_data_tutorial":
            return task.get("status", {}).get("llm_wrong_data_tutorial") is True
        if filter_name == "wrong_data_evaluation":
            return task.get("status", {}).get("llm_wrong_data_evaluation") is True
        if filter_name == "state1_mismatch":
            return task.get("status", {}).get("state1_mismatch") is True
        return True

    for task_type, tasks in data.items():
        if not isinstance(tasks, list):
            continue
        for task in tasks:
            task_id = task.get("id")
            status = (task.get("status") or {}).get("status", "")
            if task_id and task_matches(task, status, filter_name):
                ordered.append({"task_type": task_type, "task_id": task_id})

    return ordered


def _get_ordered_task_list_cached(
    action_space: str,
    observation_type: str,
    model_name: str,
    run_id: Optional[str],
    filter_name: str,
    no_googledrive: bool = True,
) -> list[dict]:
    """Return cached ordered task list for navigation/filter APIs."""
    normalized_filter = _normalize_task_filter(filter_name)
    run_id_key = run_id or ""
    cache_key = (
        get_results_path(action_space, observation_type, model_name, run_id),
        action_space,
        observation_type,
        model_name,
        run_id_key,
        no_googledrive,
        normalized_filter,
    )

    now = time.time()
    cached = ORDERED_LIST_CACHE.get(cache_key)
    if cached:
        ordered, cached_at = cached
        if now - cached_at < ORDERED_LIST_CACHE_TTL:
            return ordered

    ordered = get_ordered_task_list_filtered(
        action_space,
        observation_type,
        model_name,
        run_id if run_id else None,
        normalized_filter,
        no_googledrive=no_googledrive,
    )
    ORDERED_LIST_CACHE[cache_key] = (ordered, now)
    return ordered
