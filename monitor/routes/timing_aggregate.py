"""Helpers for /api/running-time-aggregate."""

import json
import os
from typing import Optional

from diagnosis_utils import (
    LLM_FAILURE_ANALYSIS_JSON_FILENAME,
    LLM_FAILURE_ANALYSIS_MD_FILENAME,
)
from diagnosis_text_utils import (
    load_task_llm_diagnosis_brief as _diagnosis_load_task_llm_diagnosis_brief,
)
from run_utils import get_latest_run_path
from scoring import is_zero_score as _is_zero_score
from scoring import parse_result_score as _parse_result_score
from state import _LLM_INSPECT_ROOT_CAUSE_CATEGORIES
from task_data import get_task_list_for_run


def read_current_aws_instances(
    results_path: str,
    run_id: Optional[str],
) -> Optional[int]:
    """Count current AWS instance IDs for a run, if the run wrote them."""
    path_for_instance_ids = results_path
    if not run_id:
        latest_run = get_latest_run_path(results_path)
        if latest_run:
            path_for_instance_ids = latest_run

    instance_ids_path = os.path.join(path_for_instance_ids, "instance_ids.txt")
    if not os.path.isfile(instance_ids_path):
        return None

    try:
        with open(instance_ids_path, "r", encoding="utf-8") as f:
            return len([ln.strip() for ln in f if ln.strip()])
    except Exception:
        return None


def _empty_run_task_completion_summary() -> dict:
    return {
        "total_tasks": None,
        "completed_tasks": None,
        "failed_tasks": None,
        "llm_inspected_tasks": None,
        "llm_error_category_counts": None,
    }


def summarize_run_task_completion(
    run_id: Optional[str],
    results_path: str,
    no_googledrive: bool,
) -> dict:
    """Summarize task completion and LLM-inspection counts for a run."""
    if not run_id or not results_path or not os.path.isdir(results_path):
        return _empty_run_task_completion_summary()

    task_list = get_task_list_for_run(results_path, no_googledrive=no_googledrive)
    total_tasks = sum(
        len(ids) for ids in task_list.values() if isinstance(ids, list)
    )
    completed_tasks = 0
    failed_tasks = 0
    llm_inspected_tasks = 0
    llm_error_category_counts = {
        cat: 0 for cat in (_LLM_INSPECT_ROOT_CAUSE_CATEGORIES or [])
    }

    rerun_set: dict[str, set[str]] = {}
    rerun_start_ts = 0.0
    rerun_manifest_path = os.path.join(results_path, "rerun_task_ids.json")
    if os.path.isfile(rerun_manifest_path):
        try:
            rerun_start_ts = os.path.getmtime(rerun_manifest_path)
            with open(rerun_manifest_path, "r", encoding="utf-8") as rerun_file:
                rerun_raw = json.load(rerun_file)
            rerun_set = {
                domain: set(ids)
                for domain, ids in rerun_raw.items()
                if isinstance(ids, list)
            }
        except Exception:
            pass

    for task_type, task_ids in task_list.items():
        if not isinstance(task_ids, list):
            continue
        for task_id in task_ids:
            task_result_dir = os.path.join(results_path, task_type, task_id)
            result_file = os.path.join(task_result_dir, "result.txt")
            if os.path.isfile(result_file):
                if (
                    task_id in rerun_set.get(task_type, set())
                    and os.path.getmtime(result_file) < rerun_start_ts
                ):
                    continue
                try:
                    with open(
                        result_file, "r", encoding="utf-8", errors="replace"
                    ) as f:
                        result_content = f.read().strip()
                    if result_content.upper() == "ERROR":
                        continue
                    completed_tasks += 1
                    if _is_zero_score(_parse_result_score(result_content)):
                        failed_tasks += 1
                except Exception:
                    pass

            if os.path.isfile(
                os.path.join(task_result_dir, LLM_FAILURE_ANALYSIS_JSON_FILENAME)
            ) or os.path.isfile(
                os.path.join(task_result_dir, LLM_FAILURE_ANALYSIS_MD_FILENAME)
            ):
                llm_inspected_tasks += 1
                try:
                    brief = (
                        _diagnosis_load_task_llm_diagnosis_brief(task_result_dir)
                        or {}
                    )
                    root_causes = brief.get("root_causes") or []
                    primary = None
                    if isinstance(root_causes, list) and root_causes:
                        first = root_causes[0]
                        if isinstance(first, dict):
                            primary = first.get("category")
                    category = str(primary or "other").strip()
                    if category not in llm_error_category_counts:
                        category = "other"
                    if category not in llm_error_category_counts:
                        llm_error_category_counts[category] = 0
                    llm_error_category_counts[category] += 1
                except Exception:
                    if "other" not in llm_error_category_counts:
                        llm_error_category_counts["other"] = 0
                    llm_error_category_counts["other"] += 1

    return {
        "total_tasks": total_tasks,
        "completed_tasks": completed_tasks,
        "failed_tasks": failed_tasks,
        "llm_inspected_tasks": llm_inspected_tasks,
        "llm_error_category_counts": llm_error_category_counts,
    }
