"""Helpers for GTA1's vLLM-driven worker autoscaler."""

from __future__ import annotations

import glob
import json
import os
from typing import Optional, Sequence


AUTOSCALER_INTERVAL_SECONDS = 30
AUTOSCALER_WINDOW_SAMPLES = 3
AUTOSCALER_DECREASE_COOLDOWN_SECONDS = 10 * 60
AUTOSCALER_DECREASE_COOLDOWN_CYCLES = (
    AUTOSCALER_DECREASE_COOLDOWN_SECONDS // AUTOSCALER_INTERVAL_SECONDS
)


def should_start_vllm_autoscaler(args) -> bool:
    """Return True when vLLM queue-depth scale-down should run."""
    return bool(
        getattr(args, "use_vllm_planner", False)
        and getattr(args, "vllm_auto_scale_down", False)
    )


def load_resume_active_worker_limit(run_dir: Optional[str], hard_limit: int) -> int:
    """Return the last learned worker cap for a resumed run.

    ``autoscaler_state.json`` is freshest during a normal run. Older versions
    reset that file to ``num_envs`` at resume start, so when state carries no
    reduction we fall back to the latest valid history action.
    """
    hard_limit = max(1, int(hard_limit))
    if not run_dir:
        return hard_limit

    state_path = os.path.join(run_dir, "autoscaler_state.json")
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
        state_limit = int(state.get("max_active_workers"))
        if 0 < state_limit < hard_limit:
            return state_limit
        if state_limit > hard_limit:
            return hard_limit
    except (OSError, TypeError, ValueError, json.JSONDecodeError, AttributeError):
        pass

    history_path = os.path.join(run_dir, "autoscaler_history.jsonl")
    try:
        with open(history_path, "r", encoding="utf-8") as f:
            history_lines = f.readlines()
    except OSError:
        return hard_limit

    for line in reversed(history_lines):
        try:
            entry = json.loads(line)
            learned_limit = int(entry.get("new_max"))
        except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
            continue
        if learned_limit > 0:
            return min(learned_limit, hard_limit)
    return hard_limit


def should_hold_decrease_cooldown(
    *,
    cooldown_remaining: int,
    awaiting_decrease_effect: bool,
    active_workers: int,
    max_active_workers: int,
) -> bool:
    """Return True while another scale-down would be premature."""
    if int(cooldown_remaining) > 0:
        return True
    if not awaiting_decrease_effect:
        return False
    return int(active_workers) > int(max_active_workers)


def count_active_worker_tasks(run_dir: Optional[str]) -> int:
    """Count workers that are actively processing a task in this run."""
    if not run_dir or not os.path.isdir(run_dir):
        return 0
    pattern = os.path.join(run_dir, "worker_*_task.json")
    return sum(1 for path in glob.glob(pattern) if os.path.isfile(path))


def choose_next_active_worker_limit(
    *,
    hard_limit: int,
    current_limit: int,
    active_workers: int | None = None,
    wait_history: Sequence[int],
    has_backlog: bool,
    scale_down_divisor: float = 2.0,
) -> tuple[int, str | None]:
    """Return the next active-worker cap and the action that triggered it.

    Scale-down stays aggressive so we react quickly when vLLM queues.
    Scale-up is intentionally conservative: only add one worker after a fresh
    all-zero wait window, and only if the current cap is saturated and work
    remains queued.
    """
    hard_limit = max(1, int(hard_limit))
    current_limit = max(1, min(int(current_limit), hard_limit))
    if not wait_history:
        return current_limit, None

    avg_wait = sum(wait_history) / len(wait_history)
    if avg_wait <= 0:
        return current_limit, None

    decrease_basis = current_limit
    if active_workers is not None:
        active_workers = int(active_workers)
        if active_workers > 0:
            decrease_basis = min(current_limit, active_workers)
    decrease_target = max(1, int(decrease_basis - avg_wait / scale_down_divisor))
    if decrease_target < current_limit:
        return decrease_target, "decrease"

    return current_limit, None


def build_autoscaler_state(
    *,
    configured_num_envs: int,
    max_active_workers: int,
    avg_wait: float,
    recent_waits: Sequence[int],
    active_workers: int,
    has_backlog: bool,
    cooldown_remaining: int,
    last_scale_action: str | None = None,
    waiting_for_scale_down_effect: bool = False,
) -> dict:
    """Build the JSON-serializable autoscaler state used by the monitor."""
    return {
        "num_envs": int(configured_num_envs),
        "configured_num_envs": int(configured_num_envs),
        "max_active_workers": int(max_active_workers),
        "avg_wait": round(float(avg_wait), 1),
        "recent_waits": [int(wait) for wait in recent_waits],
        "active_workers": int(active_workers),
        "has_backlog": bool(has_backlog),
        "cooldown_remaining": int(max(0, cooldown_remaining)),
        "last_scale_action": last_scale_action or "",
        "waiting_for_scale_down_effect": bool(waiting_for_scale_down_effect),
    }
