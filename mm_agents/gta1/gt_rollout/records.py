"""Per-candidate rollout bookkeeping helpers."""

from __future__ import annotations

from typing import Dict, List


def _store_candidate_timing(agent, idx: int, timing: Dict) -> None:
    """Append per-candidate sub-phase timing to agent._rollout_candidate_timings."""
    if not hasattr(agent, "_rollout_candidate_timings"):
        agent._rollout_candidate_timings = []
    # Pad with None if needed (parallel path may skip indices).
    while len(agent._rollout_candidate_timings) <= idx:
        agent._rollout_candidate_timings.append(None)
    agent._rollout_candidate_timings[idx] = timing


def _store_rollout_thoughts(agent, idx: int, thoughts: List[str]) -> None:
    """Store per-candidate rollout thoughts parallel to grounded actions."""
    if not hasattr(agent, "_gt_rollout_thoughts_last"):
        agent._gt_rollout_thoughts_last = []
    while len(agent._gt_rollout_thoughts_last) <= idx:
        agent._gt_rollout_thoughts_last.append([])
    agent._gt_rollout_thoughts_last[idx] = list(thoughts)


def _store_rollout_actions(agent, idx: int, actions: List[str]) -> None:
    """Store per-candidate rollout policy actions parallel to screenshots."""
    if not hasattr(agent, "_gt_rollout_actions_last"):
        agent._gt_rollout_actions_last = []
    while len(agent._gt_rollout_actions_last) <= idx:
        agent._gt_rollout_actions_last.append([])
    agent._gt_rollout_actions_last[idx] = list(actions)
