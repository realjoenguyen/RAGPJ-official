from __future__ import annotations

import ast
import io
import json
import os
import re
import time
from datetime import datetime

from mm_agents.utils.qwen_vl_utils import smart_resize
from PIL import Image

from .common import logger

MONITOR_STATUS_SNAPSHOT_FILENAME = "monitor_status.json"
MONITOR_TIMING_SUMMARY_FILENAME = "monitor_timing_summary.json"
MONITOR_TIMING_SUMMARY_VERSION = 2


def _parse_action_type_from_response(response: str):
    """Parse first agent.xxx( from planner response to get grounding point types."""
    if not response or not isinstance(response, str):
        return None
    m = re.search(
        r"agent\.(click|type|scroll|drag_and_drop|highlight_text_span)\s*\(", response
    )
    if m:
        return m.group(1)
    return None


def _get_grounding_coords_from_agent(
    agent, response=None, screen_width=1920, screen_height=1080
):
    """Extract grounding (x, y) from GTA1 agent's coords1/coords2 for traj logging.
    Returns a list of {"x": int, "y": int, "type": str} or None.
    type is one of: click, type, scroll, drag_start, drag_end, highlight_start, highlight_end.
    """
    inner = getattr(agent, "agent", None)
    if inner is None:
        return None
    c1 = getattr(inner, "coords1", None)
    if c1 is None:
        return None
    action_type = _parse_action_type_from_response(response) if response else None
    try:
        if isinstance(c1, (list, tuple)) and len(c1) >= 2:
            xy1 = inner.resize_coordinates(list(c1)[:2])
        else:
            x1, y1 = getattr(c1, "x", None), getattr(c1, "y", None)
            if x1 is not None and y1 is not None:
                xy1 = inner.resize_coordinates([x1, y1])
            else:
                return None
        point_type = "click"
        if action_type == "type":
            point_type = "type"
        elif action_type == "scroll":
            point_type = "scroll"
        elif action_type == "highlight_text_span":
            point_type = "highlight_start"
        elif action_type == "drag_and_drop":
            point_type = "drag_start"
        points = [{"x": int(xy1[0]), "y": int(xy1[1]), "type": point_type}]
        c2 = getattr(inner, "coords2", None)
        if c2 is not None:
            if isinstance(c2, (list, tuple)) and len(c2) >= 2:
                xy2 = inner.resize_coordinates(list(c2)[:2])
            else:
                x2, y2 = getattr(c2, "x", None), getattr(c2, "y", None)
                xy2 = (
                    inner.resize_coordinates([x2, y2])
                    if (x2 is not None and y2 is not None)
                    else None
                )
            if xy2 is not None:
                if action_type == "drag_and_drop":
                    points[0]["type"] = "drag_start"
                    points.append(
                        {"x": int(xy2[0]), "y": int(xy2[1]), "type": "drag_end"}
                    )
                elif action_type == "highlight_text_span":
                    points[0]["type"] = "highlight_start"
                    points.append(
                        {"x": int(xy2[0]), "y": int(xy2[1]), "type": "highlight_end"}
                    )
                else:
                    points[0]["type"] = "drag_start"
                    points.append(
                        {"x": int(xy2[0]), "y": int(xy2[1]), "type": "drag_end"}
                    )
        return points
    except Exception:
        return None


def _numeric_ast_value(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
    ):
        return -node.operand.value
    return None


def _pyautogui_call_name(call):
    func = getattr(call, "func", None)
    if not isinstance(func, ast.Attribute):
        return None
    value = getattr(func, "value", None)
    if isinstance(value, ast.Name) and value.id == "pyautogui":
        return func.attr
    return None


def _xy_from_pyautogui_call(call):
    x = y = None
    if len(call.args) >= 2:
        x = _numeric_ast_value(call.args[0])
        y = _numeric_ast_value(call.args[1])
    for kw in call.keywords or []:
        if kw.arg == "x":
            x = _numeric_ast_value(kw.value)
        elif kw.arg == "y":
            y = _numeric_ast_value(kw.value)
    if x is None or y is None:
        return None
    return {"x": int(round(x)), "y": int(round(y))}


def _parse_grounding_coords_from_action(action_str: str, response=None):
    """Parse executed pyautogui coordinates from a grounded action string."""
    if not action_str or not isinstance(action_str, str):
        return None
    try:
        tree = ast.parse(action_str)
    except SyntaxError:
        return None

    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _pyautogui_call_name(node)
        if not name:
            continue
        xy = _xy_from_pyautogui_call(node)
        if xy is not None:
            calls.append((name, xy))
    if not calls:
        return None

    action_type = _parse_action_type_from_response(response) if response else None
    points = [xy for _, xy in calls]
    has_drag = any(name.lower().startswith("drag") for name, _ in calls)
    has_scroll = any(
        name.lower() in {"scroll", "vscroll", "hscroll"} for name, _ in calls
    )

    if (action_type == "drag_and_drop" or has_drag) and len(points) >= 2:
        return [
            {"x": points[0]["x"], "y": points[0]["y"], "type": "drag_start"},
            {"x": points[1]["x"], "y": points[1]["y"], "type": "drag_end"},
        ]
    if action_type == "highlight_text_span" and len(points) >= 2:
        return [
            {"x": points[0]["x"], "y": points[0]["y"], "type": "highlight_start"},
            {"x": points[1]["x"], "y": points[1]["y"], "type": "highlight_end"},
        ]
    point_type = "click"
    if action_type == "type":
        point_type = "type"
    elif action_type == "scroll" or has_scroll:
        point_type = "scroll"
    return [{"x": points[0]["x"], "y": points[0]["y"], "type": point_type}]


# Match GTA1 agent resize (factor/min_pixels) so saved screenshots = what agent sees when max_image_pixels is set
_AGENT_VIEW_RESIZE_FACTOR = 28
_AGENT_VIEW_MIN_PIXELS = 1000


def _resize_screenshot_for_agent_view(
    screenshot_bytes: bytes, max_image_pixels: int
) -> tuple:
    """Resize screenshot to match what the agent sees. Returns (png_bytes, width, height)."""
    if not screenshot_bytes:
        return (b"", None, None)
    try:
        pil = Image.open(io.BytesIO(screenshot_bytes))
        if pil.mode != "RGB":
            pil = pil.convert("RGB")
        h, w = smart_resize(
            pil.height,
            pil.width,
            factor=_AGENT_VIEW_RESIZE_FACTOR,
            min_pixels=_AGENT_VIEW_MIN_PIXELS,
            max_pixels=int(max_image_pixels),
        )
        try:
            resampling = Image.Resampling.BICUBIC
        except AttributeError:
            resampling = 3
        resized = pil.resize((w, h), resample=resampling)
        buf = io.BytesIO()
        resized.save(buf, format="PNG")
        return (buf.getvalue(), w, h)
    except Exception as e:
        logger.warning("Resize screenshot for agent view failed: %s", e)
        return (screenshot_bytes, None, None)


def _screenshot_bytes_for_save(obs_screenshot, max_image_pixels=None):
    """Return (bytes, width, height) for a step/initial screenshot. If max_image_pixels set, return resized; else raw. width/height are None when raw (caller may use 1920x1080)."""
    if obs_screenshot is None:
        return (b"", None, None)
    if max_image_pixels is not None and int(max_image_pixels) > 0:
        out, w, h = _resize_screenshot_for_agent_view(
            obs_screenshot, int(max_image_pixels)
        )
        return (out, w, h)
    return (obs_screenshot, None, None)


def write_evaluation_details(
    example_result_dir: str, result: float, details=None
) -> None:
    """Write evaluation_details.txt for the monitor. Called after result.txt.
    details: optional string (e.g. from env.evaluate() or evaluator); if None, writes score only.
    """
    path = os.path.join(example_result_dir, "evaluation_details.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"Score: {result}\n")
            if details:
                f.write(details if details.endswith("\n") else details + "\n")
    except OSError:
        pass


def _save_final_screenshot(obs, example_result_dir, max_px):
    """Save the final observation screenshot."""
    _fin_bytes, _, _ = _screenshot_bytes_for_save(obs.get("screenshot"), max_px)
    with open(os.path.join(example_result_dir, "final_state.png"), "wb") as f:
        f.write(_fin_bytes)


def _step_screenshot_name(step_idx, action_timestamp):
    return f"step_{step_idx + 1}_{action_timestamp}.png"


def _next_traj_step_num(traj_path: str) -> int:
    """Return the next logical step number from traj.jsonl.

    The first line in traj.jsonl is task metadata, not a step entry, so counting
    non-empty lines can produce off-by-one errors for appended task failures.
    """
    max_step_num = 0
    if not os.path.exists(traj_path):
        return 1

    with open(traj_path, "r", encoding="utf-8", errors="replace") as tf:
        for line in tf:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            step_num = entry.get("step_num")
            try:
                if step_num is not None:
                    max_step_num = max(max_step_num, int(float(step_num)))
            except (TypeError, ValueError):
                continue

    return max_step_num + 1 if max_step_num > 0 else 1


def _save_step_screenshot(obs, example_result_dir, step_idx, action_timestamp, max_px):
    screenshot_file = _step_screenshot_name(step_idx, action_timestamp)
    # Prefer the policy-seen screenshot (before GT-Rollout re-capture for savevm)
    # so the monitor shows what the policy LLM actually observed.
    raw_screenshot = obs.get("policy_screenshot_png") or obs.get("screenshot")
    screenshot_bytes, screenshot_width, screenshot_height = _screenshot_bytes_for_save(
        raw_screenshot, max_px
    )
    with open(os.path.join(example_result_dir, screenshot_file), "wb") as _f:
        _f.write(screenshot_bytes)
    return screenshot_file, screenshot_width, screenshot_height


def _write_step_error_entry(
    traj_path,
    step_idx,
    action_timestamp,
    action,
    response,
    reward,
    info,
    screenshot_file,
    error_message,
):
    traj_entry = {
        "step_num": step_idx + 1,
        "action_timestamp": action_timestamp,
        "action": action,
        "response": response,
        "reward": reward,
        "done": False,
        "Error": error_message,
        "info": info,
        "screenshot_file": screenshot_file,
    }
    with open(traj_path, "a") as f:
        f.write(json.dumps(traj_entry) + "\n")
    write_monitor_status_snapshot(traj_path, traj_entry)
    write_monitor_timing_summary_snapshot(traj_path, traj_entry)


def _coerce_monitor_step_num(value) -> int:
    try:
        if isinstance(value, (int, float)):
            return max(0, int(value))
        if isinstance(value, str) and value.strip():
            return max(0, int(float(value.strip())))
    except (TypeError, ValueError):
        pass
    return 0


def _monitor_step_has_gt_rollout_mismatch(step: dict) -> bool:
    if not isinstance(step, dict):
        return False
    if (
        step.get("gt_state1_mismatch_rollout_capture_file")
        or step.get("gt_state1_mismatch_live_capture_file")
        or step.get("gt_state1_mismatch_message")
        or step.get("gt_state0_mismatch_obs_capture_file")
        or step.get("gt_state0_mismatch_live_capture_file")
        or step.get("gt_state0_mismatch_message")
    ):
        return True
    state0_events = step.get("gt_state0_mismatch_events")
    if isinstance(state0_events, list) and state0_events:
        return True
    error_msg = step.get("Error")
    return isinstance(error_msg, str) and "STATE0 MISMATCH" in error_msg


def _monitor_status_payload(traj_entry: dict) -> dict:
    return {
        "step_num": _coerce_monitor_step_num(traj_entry.get("step_num")),
        "action_timestamp": traj_entry.get("action_timestamp"),
        "done": bool(traj_entry.get("done")),
        "error": bool(traj_entry.get("Error") or traj_entry.get("error")),
        "updated_at": time.time(),
    }


def write_monitor_status_snapshot(traj_path: str, traj_entry: dict) -> None:
    """Atomically write the tiny status sidecar used by the monitor homepage."""
    if not traj_path or not isinstance(traj_entry, dict):
        return
    result_dir = os.path.dirname(os.path.abspath(traj_path))
    if not result_dir:
        return
    payload = _monitor_status_payload(traj_entry)
    final_path = os.path.join(result_dir, MONITOR_STATUS_SNAPSHOT_FILENAME)
    tmp_path = os.path.join(
        result_dir, f".{MONITOR_STATUS_SNAPSHOT_FILENAME}.tmp.{os.getpid()}"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp_path, final_path)
    except OSError as e:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        logger.debug("Failed to write monitor status snapshot: %s", e)


def _monitor_float(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _monitor_optional_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _monitor_positive_float(value) -> float:
    parsed = _monitor_optional_float(value)
    if parsed is None:
        return 0.0
    return parsed if parsed > 0.0 else 0.0


def _monitor_positive_int(value) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


_MONITOR_ROLE_VLLM_WAIT_KEYS = {
    "policy": (
        "policy_vllm_unavailable_wait_s",
        "planner_vllm_unavailable_wait_s",
    ),
    "judge": ("judge_vllm_unavailable_wait_s",),
    "grounding": ("grounding_vllm_unavailable_wait_s",),
}
_MONITOR_RETRY_TIME_PHASES = ("policy", "grounding", "judge")
_MONITOR_ROLLOUT_CANDIDATE_DETAIL_KEYS = (
    "active_window_s",
    "loading_tracker_s",
    "state_assert_s",
    "post_loadvm_s",
    "vlc_rect_s",
)
_MONITOR_ROLLOUT_PARALLEL_SPLIT_BARRIER_KEYS = (
    "parallel_worker_barrier_s",
    "parallel_rollout_barrier_s",
)
_MONITOR_ROLLOUT_PARALLEL_DETAIL_KEYS = (
    "parallel_qemu_cmd_s",
    "parallel_pause_main_s",
    "parallel_resume_main_s",
    "parallel_overlay_s",
    "parallel_prewarm_s",
    "parallel_vmstate_copy_s",
    "parallel_port_alloc_s",
    "parallel_vm_launch_s",
    "parallel_vm_stop_s",
    "parallel_cleanup_s",
    "parallel_finalize_s",
    *_MONITOR_ROLLOUT_PARALLEL_SPLIT_BARRIER_KEYS,
    "parallel_barrier_s",
)
_MONITOR_ROLLOUT_SUB_KEYS = (
    "savevm_s",
    "pre_grounding_s",
    "ref_screenshot_s",
    "candidates_s",
    "policy_s",
    "grounding_s",
    "eval_s",
    "action_exec_s",
    "ui_settle_s",
    "screenshot_s",
    "ss_capture_s",
    "ss_encode_s",
    "ss_net_s",
    "ss_pre_sleep_s",
    "ss_retry_sleep_s",
    "ss_failed_http_s",
    "ss_fallback_s",
    "ss_attempts",
    "loadvm_s",
    "recovery_s",
    "state0_capture_s",
    "state0_wait_s",
    *_MONITOR_ROLLOUT_CANDIDATE_DETAIL_KEYS,
    *_MONITOR_ROLLOUT_PARALLEL_DETAIL_KEYS,
    "parallel_candidate_workers_s",
    "parallel_overhead_s",
)
_MONITOR_ROLLOUT_DISPLAY_KEYS = (
    "policy_s",
    "grounding_s",
    "eval_s",
    "action_exec_s",
    "ui_settle_s",
    "screenshot_s",
    "ss_capture_s",
    "ss_encode_s",
    "ss_net_s",
    "ss_pre_sleep_s",
    "ss_retry_sleep_s",
    "ss_failed_http_s",
    "ss_fallback_s",
    "ss_attempts",
    "loadvm_s",
    "recovery_s",
    "state0_capture_s",
    "state0_wait_s",
    *_MONITOR_ROLLOUT_CANDIDATE_DETAIL_KEYS,
    *_MONITOR_ROLLOUT_PARALLEL_DETAIL_KEYS,
    "parallel_overhead_s",
)
_MONITOR_ROLLOUT_STEP_LEVEL_DISPLAY_KEYS = set(
    _MONITOR_ROLLOUT_PARALLEL_DETAIL_KEYS
) | {"parallel_overhead_s"}


def _monitor_vllm_wait_seconds(step: dict, role: str | None = None) -> float:
    if role is not None:
        for key in _MONITOR_ROLE_VLLM_WAIT_KEYS.get(role, ()):
            if key in step and step.get(key) is not None:
                return _monitor_positive_float(step.get(key))
        return 0.0
    if (
        "vllm_unavailable_wait_s" in step
        and step.get("vllm_unavailable_wait_s") is not None
    ):
        return _monitor_positive_float(step.get("vllm_unavailable_wait_s"))
    return sum(
        _monitor_vllm_wait_seconds(step, role=r) for r in _MONITOR_ROLE_VLLM_WAIT_KEYS
    )


def _monitor_effective_seconds(raw_seconds, wait_seconds: float) -> float:
    return max(
        0.0,
        _monitor_positive_float(raw_seconds) - _monitor_positive_float(wait_seconds),
    )


def _monitor_effective_role_seconds(
    step: dict, seconds_key: str, role: str
) -> float | None:
    if seconds_key not in step or step.get(seconds_key) is None:
        return None
    return _monitor_effective_seconds(
        step.get(seconds_key),
        _monitor_vllm_wait_seconds(step, role=role),
    )


def _monitor_judge_call_seconds(step: dict) -> float | None:
    rwom_judge_s = _monitor_optional_float(step.get("rwom_judge_call_s"))
    if rwom_judge_s is not None:
        return rwom_judge_s
    if "judge_call_s" not in step or step.get("judge_call_s") is None:
        return None
    return _monitor_optional_float(step.get("judge_call_s"))


def _monitor_is_gt_rollout_step(step: dict) -> bool:
    if _monitor_optional_float(step.get("rwom_judge_call_s")) is not None:
        return False
    if "rollout_call_s" not in step or step.get("rollout_call_s") is None:
        return False
    return step.get("gt_rollouts") is not None or isinstance(
        step.get("rollout_sub_timings"), dict
    )


def _monitor_summary_judge_seconds(step: dict) -> float | None:
    judge_s = _monitor_judge_call_seconds(step)
    if judge_s is None:
        return None
    if _monitor_is_gt_rollout_step(step):
        return _monitor_positive_float(judge_s)
    return max(0.0, judge_s - _monitor_vllm_wait_seconds(step, role="judge"))


def _monitor_rollout_parallel_overhead_seconds(rollout_sub_timings: dict) -> float:
    explicit = _monitor_optional_float(rollout_sub_timings.get("parallel_overhead_s"))
    if explicit is not None:
        return max(0.0, explicit)
    total_s = _monitor_optional_float(rollout_sub_timings.get("total_s"))
    if total_s is None or total_s <= 0.0:
        return 0.0
    visible_phase_keys = (
        "savevm_s",
        "pre_grounding_s",
        "ref_screenshot_s",
        "policy_s",
        "grounding_s",
        "eval_s",
        "action_exec_s",
        "ui_settle_s",
        "screenshot_s",
        *_MONITOR_ROLLOUT_CANDIDATE_DETAIL_KEYS,
        "loadvm_s",
        "recovery_s",
    )
    split_barrier_s = sum(
        _monitor_positive_float(rollout_sub_timings.get(key))
        for key in _MONITOR_ROLLOUT_PARALLEL_SPLIT_BARRIER_KEYS
    )
    barrier_s = (
        split_barrier_s
        if split_barrier_s > 0.0
        else _monitor_positive_float(rollout_sub_timings.get("parallel_barrier_s"))
    )
    detail_s = barrier_s + sum(
        _monitor_positive_float(rollout_sub_timings.get(key))
        for key in _MONITOR_ROLLOUT_PARALLEL_DETAIL_KEYS
        if key
        not in {
            "parallel_worker_barrier_s",
            "parallel_rollout_barrier_s",
            "parallel_barrier_s",
        }
    )
    state0_blocking_s = _monitor_positive_float(
        rollout_sub_timings.get(
            "state0_wait_s",
            rollout_sub_timings.get("state0_capture_s"),
        )
    )
    visible_s = (
        sum(
            _monitor_positive_float(rollout_sub_timings.get(key))
            for key in visible_phase_keys
        )
        + state0_blocking_s
        + detail_s
    )
    return detail_s + max(0.0, total_s - visible_s)


def _monitor_candidate_step_count(candidate_rollout) -> int:
    if candidate_rollout is None:
        return 0
    if isinstance(candidate_rollout, list):
        return len(candidate_rollout)
    return 1


def _monitor_rollout_settle_event_count(step: dict, rollout_sub_timings: dict) -> int:
    recorded = _monitor_positive_int(rollout_sub_timings.get("rollout_step_count"))
    if recorded:
        return recorded
    per_candidate = rollout_sub_timings.get("per_candidate_settle_s")
    active_indexes = None
    if isinstance(per_candidate, list):
        active_indexes = {
            idx
            for idx, settle_s in enumerate(per_candidate)
            if _monitor_positive_float(settle_s) > 0.0
        } or None
    for key in ("gt_rollouts_actions", "gt_rollouts", "gt_rollouts_grounded"):
        sequence = step.get(key)
        if not isinstance(sequence, list):
            continue
        count = 0
        for idx, candidate_rollout in enumerate(sequence):
            if active_indexes is not None and idx not in active_indexes:
                continue
            count += _monitor_candidate_step_count(candidate_rollout)
        if count > 0:
            return count
    return _monitor_positive_int(rollout_sub_timings.get("n_candidates"))


def _monitor_step_combined_settle_totals(step: dict) -> tuple[float, int]:
    settle_total_s = 0.0
    settle_events = 0
    info = step.get("info")
    if isinstance(info, dict):
        main_settle_s = _monitor_positive_float(info.get("main_vm_settle_s"))
        if main_settle_s > 0.0:
            settle_total_s += main_settle_s
            settle_events += 1
    rollout_sub_timings = step.get("rollout_sub_timings")
    if isinstance(rollout_sub_timings, dict):
        rollout_settle_s = _monitor_positive_float(
            rollout_sub_timings.get("ui_settle_s")
        )
        rollout_events = _monitor_rollout_settle_event_count(step, rollout_sub_timings)
        if rollout_settle_s > 0.0 and rollout_events > 0:
            settle_total_s += rollout_settle_s
            settle_events += rollout_events
    return settle_total_s, settle_events


def _empty_monitor_timing_summary() -> dict:
    return {
        "llm_seen": False,
        "llm_seconds": 0.0,
        "tokens_seen": False,
        "total_tokens": 0,
        "step_count": 0,
        "gt_rollout_total_state_count": 0,
        "gt_rollout_mismatch_state_count": 0,
        "proposed_actions_sum": 0.0,
        "proposed_actions_count": 0,
        "setup_time": None,
        "setup_timing": None,
        "post_task_time": None,
        "post_task_timing": {},
        "snapshot_gate_wait_sum": 0.0,
        "snapshot_gate_wait_count": 0,
        "snapshot_gate_slot_wait_event_count": 0,
        "planner_seen": False,
        "planner_seconds": 0.0,
        "policy_call_sum": 0.0,
        "policy_call_count": 0,
        "judge_call_sum": 0.0,
        "judge_call_count": 0,
        "planner_to_judge_sum": 0.0,
        "planner_to_judge_count": 0,
        "grounding_call_sum": 0.0,
        "grounding_call_count": 0,
        "rollout_call_sum": 0.0,
        "rollout_call_count": 0,
        "rollout_sub_count": 0,
        "rollout_sub_sums": {key: 0.0 for key in _MONITOR_ROLLOUT_SUB_KEYS},
        "rollout_display_sub_count": 0,
        "rollout_display_slowest_count": 0,
        "rollout_display_sub_sums": {key: 0.0 for key in _MONITOR_ROLLOUT_DISPLAY_KEYS},
        "combined_settle_sum": 0.0,
        "combined_settle_count": 0,
        "ranker_call_sum": 0.0,
        "ranker_call_count": 0,
        "retries_sum": 0.0,
        "retries_count": 0,
        "retry_requests_total": 0.0,
        "retry_time_by_phase": {phase: 0.0 for phase in _MONITOR_RETRY_TIME_PHASES},
        "guest_mem_used_max": None,
        "wall_seconds": None,
        "first_action_timestamp": None,
        "last_action_timestamp": None,
        "wall_vllm_unavailable_wait_s": 0.0,
    }


def _read_existing_monitor_timing_summary(result_dir: str) -> dict:
    path = os.path.join(result_dir, MONITOR_TIMING_SUMMARY_FILENAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if (
            isinstance(payload, dict)
            and payload.get("version") == MONITOR_TIMING_SUMMARY_VERSION
            and isinstance(payload.get("summary"), dict)
        ):
            summary = _empty_monitor_timing_summary()
            summary.update(payload["summary"])
            return summary
    except (OSError, json.JSONDecodeError):
        pass
    return _empty_monitor_timing_summary()


def _monitor_wall_seconds(
    first_ts: str | None, last_ts: str | None, wait_s: float
) -> float | None:
    if not first_ts or not last_ts:
        return None
    try:
        first_dt = datetime.strptime(first_ts, "%Y%m%d@%H%M%S")
        last_dt = datetime.strptime(last_ts, "%Y%m%d@%H%M%S")
    except (TypeError, ValueError):
        return None
    return max(0.0, (last_dt - first_dt).total_seconds() - max(0.0, wait_s))


def _update_monitor_timing_summary(summary: dict, step: dict) -> None:
    step_num = _coerce_monitor_step_num(step.get("step_num"))
    if step_num > 0:
        summary["step_count"] = max(int(summary.get("step_count") or 0), step_num)
        summary["gt_rollout_total_state_count"] = (
            int(summary.get("gt_rollout_total_state_count") or 0) + 1
        )
        if _monitor_step_has_gt_rollout_mismatch(step):
            summary["gt_rollout_mismatch_state_count"] = (
                int(summary.get("gt_rollout_mismatch_state_count") or 0) + 1
            )

    action_ts = step.get("action_timestamp")
    if action_ts:
        if not summary.get("first_action_timestamp"):
            summary["first_action_timestamp"] = action_ts
        else:
            summary["wall_vllm_unavailable_wait_s"] = _monitor_float(
                summary.get("wall_vllm_unavailable_wait_s")
            ) + _monitor_vllm_wait_seconds(step)
        summary["last_action_timestamp"] = action_ts
        summary["wall_seconds"] = _monitor_wall_seconds(
            summary.get("first_action_timestamp"),
            summary.get("last_action_timestamp"),
            _monitor_float(summary.get("wall_vllm_unavailable_wait_s")),
        )

    llm_s = None
    if "llm_runtime_s" in step and step.get("llm_runtime_s") is not None:
        llm_s = _monitor_effective_seconds(
            step.get("llm_runtime_s"),
            _monitor_vllm_wait_seconds(step),
        )
    if llm_s is not None:
        summary["llm_seen"] = True
        summary["llm_seconds"] = _monitor_float(summary.get("llm_seconds")) + llm_s

    if "planner_runtime_s" in step and step.get("planner_runtime_s") is not None:
        summary["planner_seen"] = True
        summary["planner_seconds"] = _monitor_float(
            summary.get("planner_seconds")
        ) + _monitor_positive_float(step.get("planner_runtime_s"))

    policy_key = (
        "policy_call_s" if step.get("policy_call_s") is not None else "planner_call_s"
    )
    policy_s = _monitor_effective_role_seconds(step, policy_key, "policy")
    if policy_s is not None:
        summary["policy_call_sum"] = (
            _monitor_float(summary.get("policy_call_sum")) + policy_s
        )
        summary["policy_call_count"] = int(summary.get("policy_call_count") or 0) + 1

    judge_s = _monitor_summary_judge_seconds(step)
    if judge_s is not None:
        summary["judge_call_sum"] = (
            _monitor_float(summary.get("judge_call_sum")) + judge_s
        )
        summary["judge_call_count"] = int(summary.get("judge_call_count") or 0) + 1

    if "planner_to_judge_s" in step and step.get("planner_to_judge_s") is not None:
        summary["planner_to_judge_sum"] = _monitor_float(
            summary.get("planner_to_judge_sum")
        ) + _monitor_positive_float(step.get("planner_to_judge_s"))
        summary["planner_to_judge_count"] = (
            int(summary.get("planner_to_judge_count") or 0) + 1
        )

    grounding_s = _monitor_effective_role_seconds(step, "grounding_call_s", "grounding")
    if grounding_s is not None:
        summary["grounding_call_sum"] = (
            _monitor_float(summary.get("grounding_call_sum")) + grounding_s
        )
        summary["grounding_call_count"] = (
            int(summary.get("grounding_call_count") or 0) + 1
        )

    if "rollout_call_s" in step and step.get("rollout_call_s") is not None:
        summary["rollout_call_sum"] = _monitor_float(
            summary.get("rollout_call_sum")
        ) + _monitor_positive_float(step.get("rollout_call_s"))
        summary["rollout_call_count"] = int(summary.get("rollout_call_count") or 0) + 1

    rollout_sub_timings = step.get("rollout_sub_timings")
    if isinstance(rollout_sub_timings, dict):
        summary["rollout_sub_count"] = int(summary.get("rollout_sub_count") or 0) + 1
        rollout_sums = summary.setdefault("rollout_sub_sums", {})
        for key in _MONITOR_ROLLOUT_SUB_KEYS:
            if key == "parallel_overhead_s":
                value = _monitor_rollout_parallel_overhead_seconds(rollout_sub_timings)
            elif key == "state0_wait_s":
                value = _monitor_positive_float(
                    rollout_sub_timings.get(
                        key,
                        rollout_sub_timings.get("state0_capture_s"),
                    )
                )
            else:
                value = _monitor_positive_float(rollout_sub_timings.get(key))
            rollout_sums[key] = _monitor_float(rollout_sums.get(key)) + value

        use_display = (
            rollout_sub_timings.get("display_timing_source") == "slowest_candidate"
        )
        if use_display:
            summary["rollout_display_slowest_count"] = (
                int(summary.get("rollout_display_slowest_count") or 0) + 1
            )
        summary["rollout_display_sub_count"] = (
            int(summary.get("rollout_display_sub_count") or 0) + 1
        )
        display_sums = summary.setdefault("rollout_display_sub_sums", {})
        for key in _MONITOR_ROLLOUT_DISPLAY_KEYS:
            if key == "parallel_overhead_s":
                value = _monitor_rollout_parallel_overhead_seconds(rollout_sub_timings)
            elif key == "state0_wait_s":
                if use_display:
                    value = _monitor_positive_float(
                        rollout_sub_timings.get(
                            "display_state0_wait_s",
                            rollout_sub_timings.get(
                                "display_state0_capture_s",
                                rollout_sub_timings.get(
                                    "state0_wait_s",
                                    rollout_sub_timings.get("state0_capture_s"),
                                ),
                            ),
                        )
                    )
                else:
                    value = _monitor_positive_float(
                        rollout_sub_timings.get(
                            "state0_wait_s",
                            rollout_sub_timings.get("state0_capture_s"),
                        )
                    )
            elif use_display and key not in _MONITOR_ROLLOUT_STEP_LEVEL_DISPLAY_KEYS:
                value = _monitor_positive_float(
                    rollout_sub_timings.get(f"display_{key}")
                )
            else:
                value = _monitor_positive_float(rollout_sub_timings.get(key))
            display_sums[key] = _monitor_float(display_sums.get(key)) + value

    settle_s, settle_count = _monitor_step_combined_settle_totals(step)
    if settle_count > 0:
        summary["combined_settle_sum"] = (
            _monitor_float(summary.get("combined_settle_sum")) + settle_s
        )
        summary["combined_settle_count"] = (
            int(summary.get("combined_settle_count") or 0) + settle_count
        )

    if "ranker_call_s" in step and step.get("ranker_call_s") is not None:
        summary["ranker_call_sum"] = _monitor_float(
            summary.get("ranker_call_sum")
        ) + _monitor_positive_float(step.get("ranker_call_s"))
        summary["ranker_call_count"] = int(summary.get("ranker_call_count") or 0) + 1

    if "step_retries" in step and step.get("step_retries") is not None:
        retries = _monitor_positive_float(step.get("step_retries"))
        summary["retry_requests_total"] = (
            _monitor_float(summary.get("retry_requests_total")) + retries
        )
        summary["retries_sum"] = _monitor_float(summary.get("retries_sum")) + retries
        summary["retries_count"] = int(summary.get("retries_count") or 0) + 1

    if "total_tokens" in step and step.get("total_tokens") is not None:
        try:
            summary["total_tokens"] = int(summary.get("total_tokens") or 0) + int(
                step.get("total_tokens") or 0
            )
            summary["tokens_seen"] = True
        except (TypeError, ValueError):
            pass

    if "num_proposed_actions" in step and step.get("num_proposed_actions") is not None:
        summary["proposed_actions_sum"] = _monitor_float(
            summary.get("proposed_actions_sum")
        ) + _monitor_float(step.get("num_proposed_actions"))
        summary["proposed_actions_count"] = (
            int(summary.get("proposed_actions_count") or 0) + 1
        )

    if step_num == 1 and "setup_time_s" in step and summary.get("setup_time") is None:
        setup_time = _monitor_optional_float(step.get("setup_time_s"))
        if setup_time is not None:
            summary["setup_time"] = setup_time
            setup_timing = step.get("setup_timing_s")
            if isinstance(setup_timing, dict):
                summary["setup_timing"] = setup_timing

    if "post_task_time_s" in step and summary.get("post_task_time") is None:
        summary["post_task_time"] = _monitor_optional_float(
            step.get("post_task_time_s")
        )

    if "guest_mem_used_mb" in step and step.get("guest_mem_used_mb") is not None:
        used = _monitor_optional_float(step.get("guest_mem_used_mb"))
        if used is not None:
            current = summary.get("guest_mem_used_max")
            summary["guest_mem_used_max"] = (
                used if current is None else max(_monitor_float(current), used)
            )


def write_monitor_timing_summary_snapshot(traj_path: str, traj_entry: dict) -> None:
    """Update the compact timing sidecar used by /api/running-time-aggregate."""
    if not traj_path or not isinstance(traj_entry, dict):
        return
    result_dir = os.path.dirname(os.path.abspath(traj_path))
    if not result_dir:
        return

    summary = _read_existing_monitor_timing_summary(result_dir)
    _update_monitor_timing_summary(summary, traj_entry)
    final_path = os.path.join(result_dir, MONITOR_TIMING_SUMMARY_FILENAME)
    tmp_path = os.path.join(
        result_dir, f".{MONITOR_TIMING_SUMMARY_FILENAME}.tmp.{os.getpid()}"
    )
    try:
        stat = os.stat(traj_path)
        payload = {
            "version": MONITOR_TIMING_SUMMARY_VERSION,
            "source_size": int(stat.st_size),
            "source_mtime_ns": int(stat.st_mtime_ns),
            "updated_at": time.time(),
            "summary": summary,
        }
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp_path, final_path)
    except OSError as e:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        logger.debug("Failed to write monitor timing summary: %s", e)


def _write_traj_entry(
    traj_path,
    step_idx,
    action_timestamp,
    action,
    response,
    reward,
    done,
    info,
    step_data,
    llm_runtime_s,
    first_llm_time,
    task_start_time,
    guest_mem_mb,
    guest_mem_used_mb,
    agent,
    screenshot_file,
    screenshot_width,
    screenshot_height,
    setup_timing_s=None,
):
    """Write one step entry to traj.jsonl."""
    traj_entry = {
        "step_num": step_idx + 1,
        "action_timestamp": action_timestamp,
        "action": action,
        "response": response,
        "reward": reward,
        "done": done,
        "info": info,
        "screenshot_file": screenshot_file,
        "llm_runtime_s": llm_runtime_s,
        "num_proposed_actions": step_data.get("num_proposed_actions"),
    }
    if step_idx == 0 and first_llm_time is not None:
        setup_time_s = first_llm_time - task_start_time
        traj_entry["setup_time_s"] = setup_time_s
        if isinstance(setup_timing_s, dict):
            timing = {}
            for key, value in setup_timing_s.items():
                try:
                    timing[key] = round(float(value), 3)
                except (TypeError, ValueError):
                    continue
            vm_reset_start_s = float(timing.get("vm_reset_start_s", 0.0) or 0.0)
            task_setup_s = float(timing.get("task_setup_s", 0.0) or 0.0)
            runner_prep_s = round(
                max(0.0, setup_time_s - vm_reset_start_s - task_setup_s),
                3,
            )
            # Legacy name retained for existing summaries/monitor clients. This
            # residual includes proxy work and observations; it is not agent.reset().
            timing["runner_prep_s"] = runner_prep_s
            timing["agent_prep_s"] = runner_prep_s
            timing["total_s"] = round(float(setup_time_s), 3)
            traj_entry["setup_timing_s"] = timing
    # Copy optional fields from step_data
    for _k in [
        "proposed_actions",
        "policy_responses",
        "raw_policy_responses",
        "policy_request_profiles",
        "raw_judge_response",
        "raw_gt_judge_response",
        "raw_rwom_judge_response",
        "single_call_k_retry_actions",
        "step_execution_attempt_actions",
        "rwom_rollouts",
        "gt_rollouts_state0",
        "gt_rollouts",
        "gt_rollouts_grounded",
        "gt_rollouts_actions",
        "gt_rollouts_thoughts",
        "gt_state0_mismatch_message",
        "gt_state0_mismatch_context",
        "gt_state0_mismatch_candidate_idx",
        "gt_state0_mismatch_obs_hash",
        "gt_state0_mismatch_live_hash",
        "gt_state0_mismatch_obs_capture_file",
        "gt_state0_mismatch_live_capture_file",
        "gt_state0_mismatch_live_capture_label",
        "gt_state0_mismatch_events",
        "gt_state1_mismatch_message",
        "gt_state1_mismatch_selected_idx",
        "gt_state1_mismatch_rollout_hash",
        "gt_state1_mismatch_live_hash",
        "gt_state1_mismatch_recheck_s",
        "gt_state1_mismatch_rollout_capture_file",
        "gt_state1_mismatch_live_capture_file",
        "gt_horizon_raw_responses",
        "total_tokens",
        "grounding_tokens",
        "select_tokens",
        "deduplication_tokens",
        "judge_call_s",
        "judge_to_grounding_s",
        "grounding_call_s",
        "judge_to_grounding_start_to_run_s",
        "vllm_unavailable_wait_s",
        "policy_vllm_unavailable_wait_s",
        "judge_vllm_unavailable_wait_s",
        "grounding_vllm_unavailable_wait_s",
        "rollout_call_s",
        "rollout_sub_timings",
        "ranker_call_s",
        "step_retries",
    ]:
        _v = step_data.get(_k)
        if _v is not None:
            traj_entry[_k] = _v
    for _k in ("select_decision", "reflection"):
        _v = step_data.get(_k)
        if _v is not None and str(_v).strip():
            traj_entry[_k] = _v
    for _src, _aliases in [
        ("policy_tokens", ["policy_tokens", "planner_tokens"]),
        ("policy_to_judge_s", ["policy_to_judge_s", "planner_to_judge_s"]),
        ("policy_call_s", ["policy_call_s", "planner_call_s"]),
        (
            "policy_to_judge_start_to_run_s",
            ["policy_to_judge_start_to_run_s", "planner_to_judge_start_to_run_s"],
        ),
    ]:
        _v = None
        for _a in _aliases:
            if _a in step_data and step_data.get(_a) is not None:
                _v = step_data.get(_a)
                break
        if _v is not None:
            for _a in _aliases:
                traj_entry[_a] = _v
    if guest_mem_mb is not None:
        traj_entry["guest_mem_available_mb"] = guest_mem_mb
    if guest_mem_used_mb is not None:
        traj_entry["guest_mem_used_mb"] = guest_mem_used_mb
    # The executed action is authoritative. GT rollout pre-grounding mutates the
    # shared ACI coords while evaluating non-selected candidates, so reading the
    # agent's current coords can leak a stale candidate into the trajectory.
    grounding_coords = _parse_grounding_coords_from_action(action, response=response)
    if grounding_coords is None:
        grounding_coords = _get_grounding_coords_from_agent(agent, response=response)
    if grounding_coords is not None:
        if screenshot_width is not None and screenshot_height is not None:
            traj_entry["screenshot_width"] = screenshot_width
            traj_entry["screenshot_height"] = screenshot_height
            # pyautogui pixels are in screen space; the ACI tracks the real size.
            aci = getattr(agent, "agent", None)
            screen_w, screen_h = getattr(aci, "width", None), getattr(aci, "height", None)
            if not (isinstance(screen_w, int) and isinstance(screen_h, int)):
                screen_w, screen_h = 1920, 1080
            traj_entry["grounding_coords"] = [
                {
                    "x": round(pt["x"] * screenshot_width / screen_w),
                    "y": round(pt["y"] * screenshot_height / screen_h),
                    "type": pt["type"],
                }
                for pt in grounding_coords
            ]
        else:
            traj_entry["grounding_coords"] = grounding_coords
    with open(traj_path, "a") as f:
        f.write(json.dumps(traj_entry))
        f.write("\n")
    write_monitor_status_snapshot(traj_path, traj_entry)
    write_monitor_timing_summary_snapshot(traj_path, traj_entry)
