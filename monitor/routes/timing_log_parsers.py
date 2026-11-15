from __future__ import annotations

from datetime import datetime
import os
import re

from routes.timing_value_utils import positive_float as _positive_float

_SELECTED_ACTION_ATTEMPT_RE = re.compile(r"Selected action \(attempt (\d+)/(\d+)\)")
_LOG_TIMESTAMP_RE = re.compile(
    r"^\[(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(?P<ms>\d{3})"
)
_POLICY_SINGLE_CALL_K_ATTEMPT_RE = re.compile(
    r"single-call-k candidate actions \(retry=(\d+)/(\d+), step=(\d+)\)"
)
_POLICY_VANILLA_RETRY_RE = re.compile(r"\bRetry \d+/\d+: Need \d+ more valid")
_VLLM_REQUEST_COMPLETED_RE = re.compile(
    r"\bvLLM request completed in ([\d.]+)s round-trip"
)
_JUDGE_VLLM_REQUEST_COMPLETED_RE = re.compile(
    r"\bJudge vLLM request completed in ([\d.]+)s round-trip"
)
_JUDGE_CALLING_RE = re.compile(r"\bJudge calling vLLM")
_JUDGE_SELECTION_ERROR_RE = re.compile(r"\bvLLM selection error:")
_STEP_ATTEMPT_FAILED_RE = re.compile(r"\bStep attempt \d+/\d+ failed \([^)]+\):")
_POST_TASK_TIMING_KEYS = ("sleep", "evaluate", "recording", "close", "total")
_SETUP_TIMING_DISPLAY_KEYS = ("vm_reset_start", "task_setup", "agent_prep")
_POST_TASK_TIMING_RE = re.compile(
    r"Post-task timing:"
    r".*?sleep=(?P<sleep>[\d.]+)s"
    r".*?evaluate=(?P<evaluate>[\d.]+)s"
    r".*?recording=(?P<recording>[\d.]+)s"
    r".*?close=(?P<close>[\d.]+)s"
    r".*?total=(?P<total>[\d.]+)s"
)
_POST_TASK_TIMING_TOTAL_RE = re.compile(r"Post-task timing:.*?total=([\d.]+)s")
_SNAPSHOT_SLOT_WAIT_RE = re.compile(r"\bslot_wait=(?P<wait>[\d.]+)s")
_RETRY_TIME_PHASES = ("policy", "grounding", "judge")


def _runtime_log_timestamp(line: str) -> float | None:
    match = _LOG_TIMESTAMP_RE.search(line)
    if not match:
        return None
    try:
        base = datetime.strptime(match.group("timestamp"), "%Y-%m-%d %H:%M:%S")
        return base.timestamp() + (int(match.group("ms")) / 1000.0)
    except (TypeError, ValueError):
        return None


def _read_post_task_timing_from_runtime_log(task_dir: str):
    """Extract the last post-task timing breakdown from runtime.log."""
    runtime_log = os.path.join(task_dir, "runtime.log")
    last_timing = None
    try:
        with open(runtime_log, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = _POST_TASK_TIMING_RE.search(line)
                if m:
                    try:
                        last_timing = {
                            key: float(m.group(key)) for key in _POST_TASK_TIMING_KEYS
                        }
                    except (TypeError, ValueError):
                        continue
                    continue

                # Backward-compatible fallback for total-only parsing.
                total_m = _POST_TASK_TIMING_TOTAL_RE.search(line)
                if total_m:
                    try:
                        last_timing = {"total": float(total_m.group(1))}
                    except ValueError:
                        continue
    except OSError:
        return None
    return last_timing


def _read_post_task_total_from_runtime_log(task_dir: str):
    """Extract post-task total seconds from runtime.log."""
    timing = _read_post_task_timing_from_runtime_log(task_dir)
    return timing.get("total") if timing else None


def _read_setup_timing_from_runtime_log(task_dir: str, setup_time_s=None):
    """Best-effort setup breakdown for runs created before setup_timing_s existed."""
    runtime_log = os.path.join(task_dir, "runtime.log")
    reset_start = None
    setup_start = None
    setup_done = None
    first_step_probe = None
    try:
        with open(runtime_log, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                ts = _runtime_log_timestamp(line)
                if ts is None:
                    continue
                if reset_start is None and "Resetting environment..." in line:
                    reset_start = ts
                    continue
                if setup_start is None and "Setting up environment..." in line:
                    setup_start = ts
                    continue
                if setup_done is None and "Environment setup complete." in line:
                    setup_done = ts
                    continue
                if first_step_probe is None and (
                    "VM count before step 1:" in line
                    or "History content:" in line
                    or "Logged policy prompt step 1" in line
                ):
                    first_step_probe = ts
                    break
    except OSError:
        return None

    timing = {}
    if reset_start is not None and setup_start is not None:
        timing["vm_reset_start_s"] = max(0.0, setup_start - reset_start)
    if setup_start is not None and setup_done is not None:
        timing["task_setup_s"] = max(0.0, setup_done - setup_start)

    setup_end = None
    try:
        if reset_start is not None and setup_time_s is not None:
            setup_end = reset_start + float(setup_time_s)
    except (TypeError, ValueError):
        setup_end = None
    if setup_end is None:
        setup_end = first_step_probe
    if setup_done is not None and setup_end is not None:
        timing["agent_prep_s"] = max(0.0, setup_end - setup_done)

    if not timing:
        return None
    if setup_time_s is not None:
        try:
            timing["total_s"] = max(0.0, float(setup_time_s))
        except (TypeError, ValueError):
            pass
    return timing


def _read_snapshot_gate_wait_from_runtime_log(task_dir: str) -> dict:
    """Extract positive snapshot slot waits from runtime.log."""
    runtime_log = os.path.join(task_dir, "runtime.log")
    wait_sum = 0.0
    wait_count = 0
    slot_wait_event_count = 0
    try:
        with open(runtime_log, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "slot_wait=" not in line:
                    continue
                for match in _SNAPSHOT_SLOT_WAIT_RE.finditer(line):
                    try:
                        wait_s = float(match.group("wait"))
                    except (TypeError, ValueError):
                        continue
                    slot_wait_event_count += 1
                    if wait_s > 0.0:
                        wait_sum += wait_s
                        wait_count += 1
    except OSError:
        pass
    return {
        "wait_sum": wait_sum,
        "wait_count": wait_count,
        "slot_wait_event_count": slot_wait_event_count,
    }


def _add_post_task_timing_sums(timing, sums: dict, counts: dict) -> None:
    """Accumulate post-task phase timings when a runtime.log breakdown exists."""
    if not isinstance(timing, dict):
        return
    for key in ("sleep", "evaluate", "recording", "close"):
        value = timing.get(key)
        if value is None:
            continue
        try:
            sums[key] += float(value)
            counts[key] += 1
        except (TypeError, ValueError):
            continue


def _add_setup_timing_sums(timing, setup_time_s, sums: dict, counts: dict) -> None:
    """Accumulate setup phase timings from trajectory metadata or runtime.log."""
    if not isinstance(timing, dict):
        return

    def _float_or_none(value):
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed >= 0.0 else None

    values = {
        "vm_reset_start": _float_or_none(timing.get("vm_reset_start_s")),
        "task_setup": _float_or_none(timing.get("task_setup_s")),
        "agent_prep": _float_or_none(
            timing.get("runner_prep_s", timing.get("agent_prep_s"))
        ),
    }
    if values["agent_prep"] is None:
        total = _float_or_none(timing.get("total_s"))
        if total is None:
            total = _float_or_none(setup_time_s)
        if total is not None:
            known = sum(v for v in values.values() if v is not None)
            values["agent_prep"] = max(0.0, total - known)

    for key in _SETUP_TIMING_DISPLAY_KEYS:
        value = values.get(key)
        if value is None:
            continue
        sums[key] += value
        counts[key] += 1


def _count_retry_requests_from_runtime_log(task_dir: str) -> float:
    """Best-effort count of retry requests for one task from runtime.log."""
    runtime_log = os.path.join(task_dir, "runtime.log")
    total = 0.0
    try:
        with open(runtime_log, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                match = _SELECTED_ACTION_ATTEMPT_RE.search(line)
                if not match:
                    continue
                total += max(int(match.group(1)) - 1, 0)
    except OSError:
        pass
    return total


def _read_retry_time_by_phase_from_runtime_log(task_dir: str) -> dict[str, float]:
    """Best-effort retry-time breakdown by policy/grounding/judge phase.

    Policy retry time counts extra policy LLM calls after an invalid policy
    attempt. Judge retry time counts failed judge calls plus the logged backoff
    gap before the next judge call. Grounding retry time counts failed
    post-judge grounding/validation/action attempts, using runtime-log
    timestamps around the failed grounding attempt.
    """
    runtime_log = os.path.join(task_dir, "runtime.log")
    totals = {phase: 0.0 for phase in _RETRY_TIME_PHASES}

    last_timestamp = None
    last_vllm_duration_s = None
    last_judge_duration_s = None
    judge_retry_sleep_start = None
    grounding_start_ts = None
    vanilla_policy_retry_pending = False

    try:
        with open(runtime_log, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                timestamp = _runtime_log_timestamp(line)
                if timestamp is not None:
                    last_timestamp = timestamp

                if _JUDGE_CALLING_RE.search(line):
                    if judge_retry_sleep_start is not None and timestamp is not None:
                        totals["judge"] += max(0.0, timestamp - judge_retry_sleep_start)
                    judge_retry_sleep_start = None

                judge_done = _JUDGE_VLLM_REQUEST_COMPLETED_RE.search(line)
                if judge_done:
                    last_judge_duration_s = _positive_float(judge_done.group(1))
                    continue

                if _JUDGE_SELECTION_ERROR_RE.search(line):
                    totals["judge"] += _positive_float(last_judge_duration_s)
                    last_judge_duration_s = None
                    judge_retry_sleep_start = (
                        timestamp if timestamp is not None else last_timestamp
                    )
                    continue

                if "Executing grounding" in line:
                    grounding_start_ts = last_timestamp
                    continue

                if "Calling grounding model" in line and timestamp is not None:
                    grounding_start_ts = timestamp
                    continue

                if _STEP_ATTEMPT_FAILED_RE.search(line):
                    if grounding_start_ts is not None and last_timestamp is not None:
                        totals["grounding"] += max(
                            0.0, last_timestamp - grounding_start_ts
                        )
                    grounding_start_ts = None
                    continue

                if _POLICY_VANILLA_RETRY_RE.search(line):
                    vanilla_policy_retry_pending = True
                    continue

                vllm_done = _VLLM_REQUEST_COMPLETED_RE.search(line)
                if vllm_done:
                    last_vllm_duration_s = _positive_float(vllm_done.group(1))
                    if vanilla_policy_retry_pending:
                        totals["policy"] += last_vllm_duration_s
                        vanilla_policy_retry_pending = False
                    continue

                policy_attempt = _POLICY_SINGLE_CALL_K_ATTEMPT_RE.search(line)
                if policy_attempt:
                    try:
                        retry_index = int(policy_attempt.group(1))
                    except (TypeError, ValueError):
                        retry_index = 0
                    if retry_index > 0:
                        totals["policy"] += _positive_float(last_vllm_duration_s)
                    last_vllm_duration_s = None
                    continue
    except OSError:
        pass

    return totals
