"""Task status computation: detailed, brief, filtered, and ordered task lists."""

import json
import os
import re
import subprocess
import time
from datetime import datetime
from typing import Optional

from state import (
    RESULTS_BASE_PATH,
    EXAMPLES_BASE_PATH,
    MAX_STEPS,
    TASK_STATUS_CACHE,
    DONE_STABILITY_PERIOD,
    ORDERED_LIST_CACHE,
    ORDERED_LIST_CACHE_TTL,
    TASK_DETAIL_CACHE,
    TRAJ_SUMMARY_CACHE,
    RUN_BRIEF_CACHE,
    RUN_BRIEF_CACHE_ACTIVE_TTL,
    RUN_BRIEF_CACHE_IDLE_TTL,
    LLM_DIAGNOSIS_ALLOWED_FILENAMES,
    _LLM_INSPECT_ROOT_CAUSE_CATEGORIES,
)
from diagnosis_utils import (
    LLM_FAILURE_ANALYSIS_JSON_FILENAME,
    LLM_FAILURE_ANALYSIS_MD_FILENAME,
    load_saved_llm_diagnosis,
)
from diagnosis_text_utils import (
    sanitize_explanation_text as _diagnosis_sanitize_explanation_text,
)
from diagnosis_text_utils import (
    load_task_llm_diagnosis as _diagnosis_load_task_llm_diagnosis,
)
from diagnosis_text_utils import (
    load_task_llm_diagnosis_brief as _diagnosis_load_task_llm_diagnosis_brief,
)
from helper import (
    parse_observation_caption_from_planner_response,
    parse_thought_from_planner_response,
    parse_code_from_planner_response,
    parse_grounding_coords_from_action,
    parse_grounded_action_display,
)
from runtime_utils import is_agent_select_rationale as _is_agent_select_rationale
from runtime_utils import is_internal_debug_text as _is_internal_debug_text
from runtime_utils import is_score_only as _is_score_only
from runtime_utils import get_vnc_url_for_result_dir
from runtime_utils import (
    extract_single_call_k_retry_actions as _extract_single_call_k_retry_actions,
)
from runtime_utils import (
    extract_retry_attempt_actions_from_log as _extract_retry_attempt_actions_from_log,
)
from runtime_utils import get_fallback_failure_reason as _get_fallback_failure_reason
from routes.timing_metrics import step_effective_llm_seconds
from scoring import parse_result_score as _parse_result_score
from scoring import is_zero_score as _is_zero_score
from task_filtering import normalize_task_filter as _normalize_task_filter
from wrong_data import task_wrong_data_flags as _task_wrong_data_flags
from wrong_data import task_has_wrong_data_diagnosis as _task_has_wrong_data_diagnosis
from state1_mismatch import (
    task_has_state1_mismatch as _task_has_state1_mismatch,
    task_state1_mismatch_detail as _task_state1_mismatch_detail,
)


from task_status_common import (
    _EMPTY_EXTRA_FLAGS,
    _find_initial_screenshot,
    _format_action_timestamp,
    _format_duration,
    _get_live_activity_last_update,
    _load_task_llm_diagnosis,
    _load_task_llm_diagnosis_brief,
    _parse_last_step_snapshot,
    _read_last_line_fast,
    _read_recording_unavailable_reason,
    _read_traj_stats_fast,
    _sanitize_explanation_text,
    _status_for_worker_phase,
    _task_status_extra_flags,
)

from run_utils import (
    get_results_path,
    get_currently_running_tasks,
    get_task_worker_phase,
    _get_run_overview_cache_ttl,
    _get_cached_run_overview_payload,
    _store_cached_run_overview_payload,
)
from task_data import (
    load_task_list,
    get_task_info,
    get_task_list_for_run,
    task_max_steps,
)
from host_utils import _get_task_vm_host_label


def _is_trajectory_step_record(step: dict) -> bool:
    """Return True for agent step rows, not metadata rows appended to traj.jsonl."""
    return any(
        key in step
        for key in (
            "step_num",
            "action",
            "response",
            "screenshot_file",
            "done",
            "Error",
            "reward",
            "info",
            "proposed_actions",
        )
    )


def _parse_trajectory_steps(traj_file: str) -> list:
    """Parse traj.jsonl into enriched step dicts with observation/thought/action_code."""
    steps = []
    with open(traj_file, "r") as f:
        for idx, line in enumerate(f):
            if not line.strip():
                continue
            try:
                step = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(step, dict) or not _is_trajectory_step_record(step):
                continue
            if step.get("step_num") is None:
                step["step_num"] = idx + 1
            step.setdefault("action_timestamp", None)
            response = step.get("response", "")
            if response:
                step["observation"] = parse_observation_caption_from_planner_response(
                    response
                )
                parsed_thought = parse_thought_from_planner_response(response)
                if parsed_thought:
                    step["thought"] = parsed_thought
                    step["thought_source"] = "policy_response"
                else:
                    saved_thought = step.get("thought")
                    if isinstance(saved_thought, str) and saved_thought.strip():
                        step["thought"] = saved_thought.strip()
                        step["thought_source"] = "saved_thought"
                    else:
                        selection_thought = step.get("select_decision")
                        step["thought"] = (
                            selection_thought.strip()
                            if isinstance(selection_thought, str)
                            else ""
                        )
                        if step["thought"]:
                            step["thought_source"] = "selection_decision"
                action_codes = parse_code_from_planner_response(response)
                step["action_code"] = "\n".join(action_codes) if action_codes else ""
            else:
                step["observation"] = ""
                step["reflection"] = step.get("reflection") or ""
                saved_thought = step.get("thought")
                selection_thought = step.get("select_decision")
                if isinstance(saved_thought, str) and saved_thought.strip():
                    step["thought"] = saved_thought.strip()
                    step["thought_source"] = "saved_thought"
                elif isinstance(selection_thought, str) and selection_thought.strip():
                    step["thought"] = selection_thought.strip()
                    step["thought_source"] = "selection_decision"
                else:
                    step["thought"] = ""
                step["action_code"] = ""
            info = step.get("info")
            step["is_failed_step"] = bool(
                step.get("Error")
                or step.get("action") == "FAIL"
                or (isinstance(info, dict) and info.get("fail"))
            )
            step["grounded_action"] = parse_grounded_action_display(
                step["action"] if isinstance(step.get("action"), str) else ""
            )
            err_text = step.get("Error")
            if isinstance(err_text, str):
                cleaned_err_text, retry_actions = _extract_single_call_k_retry_actions(
                    err_text
                )
                step["Error"] = cleaned_err_text
                if retry_actions:
                    step["single_call_k_retry_actions"] = retry_actions
            if step.get("action"):
                parsed = parse_grounding_coords_from_action(
                    step["action"] if isinstance(step["action"], str) else ""
                )
                if parsed:
                    _ssw = step.get("screenshot_width")
                    _ssh = step.get("screenshot_height")
                    if _ssw and _ssh and (_ssw != 1920 or _ssh != 1080):
                        for _pt in parsed:
                            _pt["x"] = round(_pt["x"] * _ssw / 1920)
                            _pt["y"] = round(_pt["y"] * _ssh / 1080)
                    step["grounding_coords"] = parsed
            steps.append(step)
    return steps


def _determine_status_and_log(steps, max_steps, log_file):
    """Determine task status from steps and log file. Returns (status, log_data, log_content)."""
    last_step = steps[-1]
    if last_step.get("done", False):
        status = "Done"
    elif last_step.get("Error", False):
        status = "Error"
    elif len(steps) >= max_steps:
        status = "Done (Max Steps)"
    else:
        status = "Running"

    log_data = {"agent_responses": [], "exit_condition": None, "last_message": None}
    log_content = None
    need_log_parse = status in ("Running", "Error")
    if need_log_parse and os.path.exists(log_file):
        try:
            with open(log_file, "r") as f:
                log_content = f.readlines()
                last_response = None

                for line in log_content:
                    if "Responses: [" in line:
                        response_text = line.split("Responses: [")[1].strip()
                        if response_text.endswith("]"):
                            response_text = response_text[:-1]

                        if response_text.startswith("'") and response_text.endswith(
                            "'"
                        ):
                            response_text = response_text[1:-1]
                        elif response_text == '"]':
                            response_text = ""

                        if response_text and "', '" in response_text:
                            responses = [
                                r.strip("'") for r in response_text.split("', '")
                            ]
                            log_data["agent_responses"].append(responses[0])
                            last_response = responses[0]
                        elif response_text:
                            log_data["agent_responses"].append(response_text)
                            last_response = response_text

                    if (
                        "The state of the agent is not correct" in line
                        or "Exit condition met" in line
                    ):
                        log_data["exit_condition"] = line.strip()
                        if "message_exit: True" in line and last_response:
                            log_data["last_message"] = last_response
        except Exception as e:
            log_data["error"] = f"Error parsing log file: {str(e)}"

    if (
        status == "Running"
        and log_data.get("exit_condition")
        and "message_exit: True" in log_data.get("exit_condition", "")
    ):
        status = "Done (Message Exit)"
    elif (
        status == "Running"
        and log_data.get("exit_condition")
        and "thought_exit: True" in log_data.get("exit_condition", "")
    ):
        status = "Done (Thought Exit)"

    if status == "Error" and log_content:
        fallback_retry_actions = _extract_retry_attempt_actions_from_log(log_content)
        if fallback_retry_actions:
            for s in reversed(steps):
                if s.get("Error"):
                    existing = s.get("step_execution_attempt_actions")
                    if not (isinstance(existing, list) and len(existing) > 0):
                        s["step_execution_attempt_actions"] = fallback_retry_actions
                    break

    return status, log_data, log_content


def _compute_timing_stats(steps) -> dict:
    """Compute wall time, LLM time, per-step times, and proposed actions stats."""
    task_wall_seconds = None
    try:
        action_timestamps = [
            s.get("action_timestamp") for s in steps if s.get("action_timestamp")
        ]
        if action_timestamps:
            first_dt = datetime.strptime(action_timestamps[0], "%Y%m%d@%H%M%S")
            last_dt = datetime.strptime(action_timestamps[-1], "%Y%m%d@%H%M%S")
            task_wall_seconds = (last_dt - first_dt).total_seconds()
    except Exception:
        pass

    llm_seconds = 0.0
    llm_seen = False
    for s in steps:
        if "llm_runtime_s" in s:
            llm_seen = True
            llm_seconds += step_effective_llm_seconds(s) or 0.0
    llm_total_seconds = llm_seconds if llm_seen else None

    llm_time_per_step_seconds = None
    if llm_total_seconds is not None and len(steps) > 0:
        try:
            llm_time_per_step_seconds = float(llm_total_seconds) / float(len(steps))
        except Exception:
            pass

    planner_to_judge_list = []
    for s in steps:
        p2j = s.get("policy_to_judge_s") or s.get("planner_to_judge_s")
        if p2j is not None:
            try:
                planner_to_judge_list.append(float(p2j))
            except Exception:
                pass
    planner_to_judge_per_step_seconds = (
        sum(planner_to_judge_list) / len(planner_to_judge_list)
        if planner_to_judge_list
        else None
    )

    num_proposed_actions_list = []
    for s in steps:
        if "num_proposed_actions" in s and s.get("num_proposed_actions") is not None:
            try:
                num_proposed_actions_list.append(int(s.get("num_proposed_actions")))
            except Exception:
                pass
    avg_proposed_actions = (
        sum(num_proposed_actions_list) / len(num_proposed_actions_list)
        if num_proposed_actions_list
        else None
    )

    setup_time_seconds = None
    setup_done_timestep = 0
    if steps:
        # traj.jsonl line 0 is a metadata record ({recording_start_time, instruction})
        # that _parse_trajectory_steps keeps in `steps`, so setup_time_s lives on the
        # first entry that actually carries it, not necessarily steps[0].
        for s in steps:
            if "setup_time_s" in s:
                try:
                    setup_time_seconds = float(s.get("setup_time_s") or 0.0)
                except Exception:
                    pass
                break
        first_step_num = steps[0].get("step_num")
        if first_step_num is not None and isinstance(first_step_num, (int, float)):
            setup_done_timestep = max(0, int(first_step_num) - 1)

    return {
        "task_wall_time_seconds": task_wall_seconds,
        "task_wall_time": _format_duration(task_wall_seconds),
        "llm_time_seconds": llm_total_seconds,
        "llm_time": _format_duration(llm_total_seconds),
        "llm_time_per_step_seconds": llm_time_per_step_seconds,
        "llm_time_per_step": _format_duration(llm_time_per_step_seconds),
        "planner_to_judge_per_step_seconds": planner_to_judge_per_step_seconds,
        "planner_to_judge_per_step": _format_duration(
            planner_to_judge_per_step_seconds
        ),
        "policy_to_judge_per_step_seconds": planner_to_judge_per_step_seconds,
        "policy_to_judge_per_step": _format_duration(planner_to_judge_per_step_seconds),
        "avg_proposed_actions": round(avg_proposed_actions, 2)
        if avg_proposed_actions is not None
        else None,
        "setup_time_seconds": setup_time_seconds,
        "setup_time": _format_duration(setup_time_seconds),
        "setup_done_timestep": setup_done_timestep,
    }


def _latest_step_update(steps) -> str:
    """Return display time for the latest action row, ignoring metadata/error rows."""
    for step in reversed(steps):
        ts = step.get("action_timestamp") if isinstance(step, dict) else None
        formatted = _format_action_timestamp(ts)
        if formatted:
            return formatted
    return "None"


def _compute_token_stats(steps) -> dict:
    """Compute token usage statistics across all steps."""
    total_tokens = 0
    planner_tokens = 0
    grounding_tokens = 0
    select_tokens = 0
    deduplication_tokens = 0
    tokens_seen = False
    for s in steps:
        if "usage" in s and isinstance(s.get("usage"), dict):
            usage = s.get("usage")
            tokens_seen = True
            try:
                total_tokens += int(usage.get("total_tokens", 0))
            except Exception:
                pass
        elif "total_tokens" in s:
            tokens_seen = True
            try:
                total_tokens += int(s.get("total_tokens", 0))
            except Exception:
                pass
        pt = s.get("policy_tokens") or s.get("planner_tokens")
        if pt is not None:
            try:
                planner_tokens += int(pt)
            except Exception:
                pass
        if "grounding_tokens" in s and s.get("grounding_tokens") is not None:
            try:
                grounding_tokens += int(s.get("grounding_tokens", 0))
            except Exception:
                pass
        if "select_tokens" in s and s.get("select_tokens") is not None:
            try:
                select_tokens += int(s.get("select_tokens", 0))
            except Exception:
                pass
        if "deduplication_tokens" in s and s.get("deduplication_tokens") is not None:
            try:
                deduplication_tokens += int(s.get("deduplication_tokens", 0))
            except Exception:
                pass

    total_llm_tokens = total_tokens if tokens_seen else None

    planner_percent = None
    grounding_percent = None
    select_percent = None
    deduplication_percent = None
    planner_percent_str = None
    grounding_percent_str = None
    select_percent_str = None
    deduplication_percent_str = None
    if total_llm_tokens and total_llm_tokens > 0:
        individual_total = (
            planner_tokens + grounding_tokens + select_tokens + deduplication_tokens
        )
        if individual_total > 0:
            planner_percent = round((planner_tokens / individual_total) * 100, 1)
            grounding_percent = round((grounding_tokens / individual_total) * 100, 1)
            select_percent = round((select_tokens / individual_total) * 100, 1)
            deduplication_percent = round(
                (deduplication_tokens / individual_total) * 100, 1
            )
            planner_percent_str = f"{planner_percent:.1f}"
            grounding_percent_str = f"{grounding_percent:.1f}"
            select_percent_str = f"{select_percent:.1f}"
            deduplication_percent_str = f"{deduplication_percent:.1f}"

    return {
        "total_llm_tokens": total_llm_tokens,
        "planner_tokens": planner_tokens if tokens_seen else None,
        "grounding_tokens": grounding_tokens if tokens_seen else None,
        "select_tokens": select_tokens if tokens_seen else None,
        "deduplication_tokens": deduplication_tokens if tokens_seen else None,
        "planner_percent": planner_percent,
        "grounding_percent": grounding_percent,
        "select_percent": select_percent,
        "deduplication_percent": deduplication_percent,
        "planner_percent_str": planner_percent_str,
        "grounding_percent_str": grounding_percent_str,
        "select_percent_str": select_percent_str,
        "deduplication_percent_str": deduplication_percent_str,
    }


def _load_result_and_evaluation(
    status,
    result_dir,
    result_file,
    steps,
    log_file,
    task_type,
    task_id,
) -> dict:
    """Load result score and evaluation details for completed tasks."""
    result_content = "Task not completed"
    evaluation_details = None
    if status.startswith("Done"):
        if os.path.exists(result_file):
            with open(result_file, "r") as f:
                result_content = f.read().strip()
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

            if not evaluation_details or _is_score_only(evaluation_details):
                evaluation_details = _get_fallback_failure_reason(
                    result_dir, steps, log_file
                )
            if evaluation_details and _is_agent_select_rationale(evaluation_details):
                evaluation_details = None
            if evaluation_details and _is_internal_debug_text(evaluation_details):
                evaluation_details = None
            result_num = (
                (result_content or "").replace("\n", "").replace(" ", "").strip()
            )
            if result_num in ("0", "0.0", "0.00"):
                task_info = get_task_info(task_type, task_id)
                if task_info:
                    evaluator = task_info.get("evaluator") or {}
                    if evaluator.get("func") == "infeasible":
                        evaluation_details = "Task is marked infeasible in the dataset; agent did not emit FAIL action."
        else:
            result_content = "Result file not found"

    result_score = None
    if result_content:
        first_line = (result_content or "").split("\n")[0].strip()
        if first_line.lower().startswith("score:"):
            first_line = first_line[6:].strip()
        try:
            result_score = float(first_line.replace(",", ".").split()[0])
        except (ValueError, IndexError):
            pass

    return {
        "result": result_content,
        "result_score": result_score,
        "evaluation_details": evaluation_details,
    }


def _build_explanation(
    evaluation_details,
    steps,
    task_type,
    task_id,
    result_dir,
) -> tuple:
    """Build explanation text and load LLM diagnosis. Returns (explanation, llm_diagnosis)."""
    explanation = None
    if evaluation_details:
        explanation = evaluation_details
    else:
        for s in reversed(steps):
            err = s.get("Error")
            if err:
                explanation = err
                break
    preserve_full = bool(
        explanation
        and "GT-Rollout judge parse error after retry:" in str(explanation)
    )
    explanation = _sanitize_explanation_text(
        explanation,
        task_type=task_type,
        task_id=task_id,
        truncate=not preserve_full,
    )
    llm_diagnosis = _load_task_llm_diagnosis(result_dir)
    return explanation, llm_diagnosis


def get_task_status_with_config(
    task_type, task_id, action_space, observation_type, model_name, run_id=None
):
    from model_args import get_model_args

    results_path = get_results_path(action_space, observation_type, model_name, run_id)
    max_steps = MAX_STEPS

    model_args = get_model_args(action_space, observation_type, model_name, run_id)
    if model_args and "max_steps" in model_args:
        max_steps = model_args["max_steps"]
    max_steps = task_max_steps(task_type, task_id, max_steps, model_args)

    result_dir = os.path.join(results_path, task_type, task_id)

    if not os.path.exists(result_dir):
        return {
            "status": "Not Started",
            "progress": 0,
            "total_steps": 0,
            "last_update": None,
            "vnc_url": None,
            "vm_host": None,
            "initial_screenshot_file": None,
            "steps": [],
            "total_llm_tokens": None,
            **_EMPTY_EXTRA_FLAGS,
        }

    traj_file = os.path.join(result_dir, "traj.jsonl")
    log_file = os.path.join(result_dir, "runtime.log")
    result_file = os.path.join(result_dir, "result.txt")
    provider_name = None
    if model_args and isinstance(model_args, dict):
        provider_name = model_args.get("provider_name")
    vnc_url = get_vnc_url_for_result_dir(result_dir, provider_name=provider_name)
    vm_host = _get_task_vm_host_label(result_dir, model_args=model_args)
    setup_failure_recording = os.path.exists(
        os.path.join(result_dir, "setup_failure_recording.mp4")
    )
    wrong_data_flags = _task_status_extra_flags(result_dir)
    recording_unavailable_reason = _read_recording_unavailable_reason(result_dir)

    if not os.path.exists(traj_file):
        return {
            "status": "Preparing",
            "progress": 0,
            "total_steps": 0,
            "last_update": datetime.fromtimestamp(
                os.path.getmtime(result_dir)
            ).strftime("%Y-%m-%d %H:%M:%S"),
            "vnc_url": vnc_url,
            "vm_host": vm_host,
            "initial_screenshot_file": _find_initial_screenshot(result_dir),
            "setup_failure_recording": setup_failure_recording,
            "recording_unavailable_reason": recording_unavailable_reason,
            "steps": [],
            "total_llm_tokens": None,
            **wrong_data_flags,
        }

    steps = _parse_trajectory_steps(traj_file)

    if not steps:
        return {
            "status": "Initializing",
            "progress": 0,
            "total_steps": 0,
            "last_update": datetime.fromtimestamp(os.path.getmtime(traj_file)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "vm_host": vm_host,
            "setup_failure_recording": setup_failure_recording,
            "recording_unavailable_reason": recording_unavailable_reason,
            "initial_screenshot_file": _find_initial_screenshot(result_dir),
            "steps": [],
            "total_llm_tokens": None,
            **wrong_data_flags,
        }

    status, log_data, _log_content = _determine_status_and_log(
        steps, max_steps, log_file
    )

    last_update = _latest_step_update(steps)

    timing = _compute_timing_stats(steps)
    tokens = _compute_token_stats(steps)
    result_info = _load_result_and_evaluation(
        status,
        result_dir,
        result_file,
        steps,
        log_file,
        task_type,
        task_id,
    )
    explanation, llm_diagnosis = _build_explanation(
        result_info["evaluation_details"],
        steps,
        task_type,
        task_id,
        result_dir,
    )

    return {
        "status": status,
        "progress": len(steps),
        "max_steps": max_steps,
        "last_update": last_update,
        "steps": steps,
        "log_data": log_data,
        **result_info,
        **timing,
        **tokens,
        "vnc_url": vnc_url,
        "vm_host": vm_host,
        "initial_screenshot_file": _find_initial_screenshot(result_dir),
        "explanation": explanation,
        "llm_diagnosis": llm_diagnosis,
        **wrong_data_flags,
        "setup_failure_recording": setup_failure_recording,
        "recording_unavailable_reason": recording_unavailable_reason,
    }


def get_task_status(task_type, task_id):
    from model_args import get_default_config

    default_config = get_default_config()
    return get_task_status_with_config(
        task_type,
        task_id,
        default_config["action_space"],
        default_config["observation_type"],
        default_config["model_name"],
    )


from task_status_brief import (
    _get_config_from_request,
    _get_ordered_task_list_cached,
    _minimal_task_status,
    get_all_tasks_status_brief,
    get_all_tasks_status_brief_with_config,
    get_ordered_task_list_filtered,
    get_task_status_brief,
    get_task_status_brief_with_config,
)


def get_all_tasks_status():
    task_list = load_task_list()
    result = {}
    for task_type, task_ids in task_list.items():
        result[task_type] = []
        for task_id in task_ids:
            task_info = get_task_info(task_type, task_id)
            task_status = get_task_status(task_type, task_id)
            if task_info:
                result[task_type].append(
                    {
                        "id": task_id,
                        "instruction": task_info.get(
                            "instruction", "No instruction provided"
                        ),
                        "status": task_status,
                    }
                )
            else:
                result[task_type].append(
                    {
                        "id": task_id,
                        "instruction": "No task info available",
                        "status": task_status,
                    }
                )
    return result


def get_all_tasks_status_with_config(action_space, observation_type, model_name):
    task_list = load_task_list()
    result = {}
    for task_type, task_ids in task_list.items():
        result[task_type] = []
        for task_id in task_ids:
            task_info = get_task_info(task_type, task_id)
            task_status = get_task_status_with_config(
                task_type, task_id, action_space, observation_type, model_name
            )
            if task_info:
                result[task_type].append(
                    {
                        "id": task_id,
                        "instruction": task_info.get(
                            "instruction", "No instruction provided"
                        ),
                        "status": task_status,
                    }
                )
            else:
                result[task_type].append(
                    {
                        "id": task_id,
                        "instruction": "No task info available",
                        "status": task_status,
                    }
                )
    return result
