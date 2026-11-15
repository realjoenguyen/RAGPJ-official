#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Detect GT-rollout mismatch markers from a task's traj.jsonl.

A task is a "mismatch" if any traj entry carries a `gt_state1_mismatch_*` marker
or a `gt_state0_mismatch_*` marker. Current GT-rollout records these fields on
normal steps and continues; older runs recorded some markers on an Error step.

Most fields are derived from the live task's own directory:
- Both mismatch PNGs are saved under the task's own gt_rollouts/step_<N>/.
- The committed step N-1 entry (with proposed_actions / gt_rollouts_grounded /
  rollout_sub_timings.ui_settle_s) is appended to the live traj before step N's
  STATE1 check fires, so its policy/grounded action and live settle are
  available locally.

For **reuse** runs (live has `args.json :: reuse_actions_from`), the
reference run's settle is looked up from that reference traj; the "live"
settle comes from the reuse run's own rollout re-play.

For **non-reuse** runs, both screenshots come from the same run: the
rollout capture is that run's own rollout-phase screenshot of the selected
candidate, and the live capture is the main VM's next-step observation.
We therefore read `ref_settle_s` from the live traj's own first-horizon
rollout timing for the selected candidate, and `live_settle_s` from the prev
step's `info.main_vm_settle_s` plus any recorded STATE1 recheck delay.

Settle time preference: if first-horizon per-candidate timing is present, we
pick it. If it is missing, we try to recover the first settle from runtime.log
for old horizon runs. Older runs only have summed values; in that case we fall
back to the sum and flag it as such.
"""

import json
import os
import re
from typing import Optional


# Cache: {traj_path: (mtime_ns, size, is_mismatch, detail_dict_or_None)}
_CACHE: dict[str, tuple[int, int, bool, Optional[dict]]] = {}
_FAST_FLAG_CACHE: dict[str, tuple[int, int, bool]] = {}

# Cache for reference run-id lookup per live-run directory.
_REF_RUN_CACHE: dict[str, Optional[str]] = {}


def _lookup_reference_run_id(live_task_dir: str) -> Optional[str]:
    """Return reuse_actions_from from the live run's args.json, or None."""
    live_run_dir = os.path.dirname(os.path.dirname(os.path.abspath(live_task_dir)))
    cached = _REF_RUN_CACHE.get(live_run_dir)
    if cached is not None or live_run_dir in _REF_RUN_CACHE:
        return cached
    ref_id: Optional[str] = None
    args_path = os.path.join(live_run_dir, "args.json")
    if os.path.isfile(args_path):
        try:
            with open(args_path, "r", encoding="utf-8", errors="replace") as f:
                args = json.load(f)
            val = args.get("reuse_actions_from") if isinstance(args, dict) else None
            if isinstance(val, str) and val.strip():
                ref_id = val.strip()
        except Exception:
            ref_id = None
    _REF_RUN_CACHE[live_run_dir] = ref_id
    return ref_id


def _pick_candidate_settle(
    rst: dict, selected_idx: Optional[int]
) -> tuple[Optional[float], bool]:
    """Return (settle_seconds, is_summed).

    `is_summed=True` means we fell back to the summed ui_settle_s (older runs
    without per_candidate_settle_s). `False` means the per-candidate value for
    the committed candidate was found.
    """
    if not isinstance(rst, dict):
        return None, False
    per_cand = rst.get("per_candidate_settle_s")
    if isinstance(per_cand, list) and isinstance(selected_idx, int):
        if 0 <= selected_idx < len(per_cand):
            v = per_cand[selected_idx]
            if v is not None:
                try:
                    return float(v), False
                except (TypeError, ValueError):
                    pass
    v = rst.get("ui_settle_s")
    if v is None:
        return None, False
    try:
        return float(v), True
    except (TypeError, ValueError):
        return None, False


def _pick_candidate_first_settle(
    rst: dict, selected_idx: Optional[int]
) -> tuple[Optional[float], bool]:
    """Return first post-action settle for selected candidate.

    Newer trajectories record per-horizon settles. Older trajectories only have
    the selected candidate's horizon-summed settle or, older still, the
    step-summed rollout settle; those fallbacks are flagged as summed.
    """
    if not isinstance(rst, dict):
        return None, False
    per_cand_first = rst.get("per_candidate_first_settle_s")
    if isinstance(per_cand_first, list) and isinstance(selected_idx, int):
        if 0 <= selected_idx < len(per_cand_first):
            v = per_cand_first[selected_idx]
            if v is not None:
                try:
                    return float(v), False
                except (TypeError, ValueError):
                    pass
    per_cand_steps = rst.get("per_candidate_settle_steps_s")
    if isinstance(per_cand_steps, list) and isinstance(selected_idx, int):
        if 0 <= selected_idx < len(per_cand_steps):
            steps = per_cand_steps[selected_idx]
            if isinstance(steps, list) and steps:
                try:
                    return float(steps[0]), False
                except (TypeError, ValueError):
                    pass
    fallback, _ = _pick_candidate_settle(rst, selected_idx)
    return fallback, fallback is not None


def _lookup_runtime_first_rollout_settle_s(
    result_dir: str,
    prev_step_num: int,
    selected_idx: Optional[int],
) -> Optional[float]:
    """Best-effort fallback for older traj.jsonl files without first-settle data."""
    if not isinstance(selected_idx, int):
        return None
    runtime_path = os.path.join(result_dir, "runtime.log")
    if not os.path.isfile(runtime_path):
        return None
    step_marker = re.compile(
        rf"single-call-k candidate actions .*step={prev_step_num}\)"
    )
    next_step_marker = re.compile(r"single-call-k candidate actions .*step=\d+\)")
    settle_re = re.compile(
        rf"GT-Rollout: candidate {selected_idx}\s+.*settle: elapsed=([0-9]+(?:\.[0-9]+)?)s"
    )
    in_step = False
    try:
        with open(runtime_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not in_step:
                    if step_marker.search(line):
                        in_step = True
                    continue
                if "GT-Rollout judge selected" in line or (
                    next_step_marker.search(line)
                    and f"step={prev_step_num})" not in line
                ):
                    return None
                m = settle_re.search(line)
                if m:
                    return float(m.group(1))
    except OSError:
        return None
    return None


def _lookup_runtime_state1_recheck_s(result_dir: str) -> Optional[float]:
    """Return the last logged STATE1 recheck sleep for older mismatch entries."""
    runtime_path = os.path.join(result_dir, "runtime.log")
    if not os.path.isfile(runtime_path):
        return None
    recheck_s = None
    pattern = re.compile(
        r"STATE1 first-pass mismatch .*Sleeping ([0-9]+(?:\.[0-9]+)?)s"
    )
    try:
        with open(runtime_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = pattern.search(line)
                if m:
                    recheck_s = float(m.group(1))
    except OSError:
        return None
    return recheck_s


def _lookup_reference_settle_s(
    live_task_dir: str,
    prev_step_num: int,
    selected_idx: Optional[int],
) -> tuple[Optional[float], bool]:
    """Return (settle_seconds, is_summed) for the reference run's step N-1."""
    ref_id = _lookup_reference_run_id(live_task_dir)
    if not ref_id:
        return None, False
    live_run_dir = os.path.dirname(os.path.dirname(os.path.abspath(live_task_dir)))
    results_root = os.path.dirname(live_run_dir)
    domain = os.path.basename(os.path.dirname(live_task_dir))
    task_id = os.path.basename(live_task_dir)
    ref_traj = os.path.join(results_root, ref_id, domain, task_id, "traj.jsonl")
    entries = _read_traj_entries(ref_traj)
    if not entries:
        return None, False
    for obj in entries:
        if isinstance(obj, dict) and obj.get("step_num") == prev_step_num:
            return _pick_candidate_first_settle(
                obj.get("rollout_sub_timings") or {}, selected_idx
            )
    return None, False


def _read_traj_entries(traj_path: str) -> Optional[list[dict]]:
    if not os.path.isfile(traj_path):
        return None
    entries: list[dict] = []
    try:
        with open(traj_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except Exception:
                    continue
    except OSError:
        return None
    return entries


def _latest_state0_event(obj: dict) -> dict:
    events = obj.get("gt_state0_mismatch_events")
    if not isinstance(events, list):
        return {}
    for event in reversed(events):
        if isinstance(event, dict):
            return event
    return {}


def _has_state1_marker(obj: dict) -> bool:
    return bool(
        obj.get("gt_state1_mismatch_rollout_capture_file")
        or obj.get("gt_state1_mismatch_live_capture_file")
        or obj.get("gt_state1_mismatch_message")
    )


def _has_state0_marker(obj: dict) -> bool:
    if (
        obj.get("gt_state0_mismatch_obs_capture_file")
        or obj.get("gt_state0_mismatch_live_capture_file")
        or obj.get("gt_state0_mismatch_message")
    ):
        return True
    if _latest_state0_event(obj):
        return True
    error_msg = obj.get("Error")
    return isinstance(error_msg, str) and "STATE0 MISMATCH" in error_msg


def _find_mismatch_step(entries: list[dict]) -> Optional[dict]:
    """Return the latest traj entry that has a GT-rollout mismatch, or None."""
    for obj in reversed(entries):
        if not isinstance(obj, dict):
            continue
        if _has_state1_marker(obj) or _has_state0_marker(obj):
            return obj
    return None


def step_has_gt_rollout_mismatch(step: dict) -> bool:
    """Return True when one trajectory step carries any GT-rollout mismatch marker."""
    if not isinstance(step, dict):
        return False
    return _has_state1_marker(step) or _has_state0_marker(step)


def _find_prev_step(entries: list[dict], step_num: int) -> Optional[dict]:
    """Return the traj entry with step_num == step_num - 1 (the committed step)."""
    target = step_num - 1
    if target <= 0:
        return None
    for obj in entries:
        if isinstance(obj, dict) and obj.get("step_num") == target:
            return obj
    return None


def _extract_detail_from_mismatch(
    entries: list[dict], mismatch: dict, result_dir: str
) -> Optional[dict]:
    step_num = mismatch.get("step_num")
    state1_marker = _has_state1_marker(mismatch)
    state0_event = _latest_state0_event(mismatch)

    def state0_value(key: str):
        value = mismatch.get(key)
        if value is None:
            value = state0_event.get(key)
        return value

    if state1_marker:
        mismatch_type = "state1"
        selected_idx = mismatch.get("gt_state1_mismatch_selected_idx")
        rollout_hash = mismatch.get("gt_state1_mismatch_rollout_hash")
        live_hash = mismatch.get("gt_state1_mismatch_live_hash")
        rollout_cap = mismatch.get("gt_state1_mismatch_rollout_capture_file")
        live_cap = mismatch.get("gt_state1_mismatch_live_capture_file")
        recheck_s = mismatch.get("gt_state1_mismatch_recheck_s")
    else:
        mismatch_type = "state0"
        selected_idx = state0_value("gt_state0_mismatch_candidate_idx")
        rollout_hash = state0_value("gt_state0_mismatch_obs_hash")
        live_hash = state0_value("gt_state0_mismatch_live_hash")
        rollout_cap = state0_value("gt_state0_mismatch_obs_capture_file")
        live_cap = state0_value("gt_state0_mismatch_live_capture_file")
        recheck_s = None
    try:
        recheck_s = float(recheck_s) if recheck_s is not None else None
    except (TypeError, ValueError):
        recheck_s = None
    if state1_marker and recheck_s is None:
        recheck_s = _lookup_runtime_state1_recheck_s(result_dir)
    error_msg = (
        mismatch.get("Error")
        or mismatch.get("gt_state1_mismatch_message")
        or state0_value("gt_state0_mismatch_message")
        or ""
    )

    # Parse dhash_distance / changed_ratio / mean_diff from the Error message.
    dhash, changed_ratio, mean_diff = None, None, None
    import re

    m = re.search(r"dhash_distance=(\d+)", error_msg)
    if m:
        try:
            dhash = int(m.group(1))
        except ValueError:
            pass
    m = re.search(r"changed_ratio=(\d+(?:\.\d+)?)", error_msg)
    if m:
        try:
            changed_ratio = float(m.group(1))
        except ValueError:
            pass
    m = re.search(r"mean_diff=(\d+(?:\.\d+)?)", error_msg)
    if m:
        try:
            mean_diff = float(m.group(1))
        except ValueError:
            pass

    # Pull policy/grounded/settle from step N-1 (the committed action whose
    # post-state diverged).
    policy_action = None
    grounded_action = None
    live_settle_s = None
    live_settle_is_summed = False
    live_recheck_applied = False
    ref_settle_s = None
    ref_settle_is_summed = False
    if state1_marker and isinstance(step_num, int):
        prev = _find_prev_step(entries, step_num)
        ref_run_id = _lookup_reference_run_id(result_dir)
        if prev:
            try:
                if isinstance(selected_idx, int):
                    pas = prev.get("proposed_actions") or []
                    if 0 <= selected_idx < len(pas):
                        pa = pas[selected_idx]
                        if isinstance(pa, dict):
                            policy_action = pa.get("action")
                        else:
                            policy_action = pa
                    grs = prev.get("gt_rollouts_grounded") or []
                    if 0 <= selected_idx < len(grs):
                        g = grs[selected_idx]
                        if isinstance(g, list):
                            # Only h=0 was committed to the live VM; h>=1 are
                            # horizon look-aheads simulated during the rollout.
                            g = str(g[0]) if g else ""
                        grounded_action = g
            except Exception:
                pass
            if ref_run_id:
                # Reuse mode: live_settle comes from the reuse run's own
                # rollout replay; ref_settle from the reference run's traj.
                live_settle_s, live_settle_is_summed = _pick_candidate_settle(
                    prev.get("rollout_sub_timings") or {},
                    selected_idx,
                )
            else:
                # Non-reuse: rollout capture is this run's own rollout-phase
                # screenshot; live capture is the main VM's next-step obs.
                ref_settle_s, ref_settle_is_summed = _pick_candidate_first_settle(
                    prev.get("rollout_sub_timings") or {},
                    selected_idx,
                )
                if ref_settle_is_summed:
                    runtime_first_settle = _lookup_runtime_first_rollout_settle_s(
                        result_dir,
                        step_num - 1,
                        selected_idx,
                    )
                    if runtime_first_settle is not None:
                        ref_settle_s = runtime_first_settle
                        ref_settle_is_summed = False
                _info = prev.get("info")
                _mvs = (
                    _info.get("main_vm_settle_s") if isinstance(_info, dict) else None
                )
                try:
                    live_settle_s = float(_mvs) if _mvs is not None else None
                except (TypeError, ValueError):
                    live_settle_s = None
                if live_settle_s is not None and recheck_s:
                    live_settle_s += recheck_s
                    live_recheck_applied = True
        if ref_run_id:
            ref_settle_s, ref_settle_is_summed = _lookup_reference_settle_s(
                result_dir,
                step_num - 1,
                selected_idx,
            )
        if live_settle_s is not None and recheck_s and not live_recheck_applied:
            live_settle_s += recheck_s

    return {
        "step_num": step_num,
        "mismatch_type": mismatch_type,
        "selected_idx": selected_idx,
        "rollout_hash": rollout_hash,
        "live_hash": live_hash,
        "rollout_capture_file": rollout_cap,
        "live_capture_file": live_cap,
        "dhash_distance": dhash,
        "changed_ratio": changed_ratio,
        "mean_diff": mean_diff,
        "policy_action": policy_action,
        "grounded_action": grounded_action,
        "live_settle_s": live_settle_s,
        "live_settle_is_summed": live_settle_is_summed,
        "live_recheck_s": recheck_s,
        "ref_settle_s": ref_settle_s,
        "ref_settle_is_summed": ref_settle_is_summed,
        "error_message": error_msg,
    }


def _extract_details(traj_path: str, result_dir: str) -> list[dict]:
    entries = _read_traj_entries(traj_path)
    if not entries:
        return []
    details: list[dict] = []
    for obj in entries:
        if not isinstance(obj, dict):
            continue
        if not (_has_state1_marker(obj) or _has_state0_marker(obj)):
            continue
        detail = _extract_detail_from_mismatch(entries, obj, result_dir)
        if detail is not None:
            details.append(detail)
    return details


def _extract_detail(traj_path: str, result_dir: str) -> Optional[dict]:
    details = _extract_details(traj_path, result_dir)
    if not details:
        return None
    return details[-1]


def _traj_has_mismatch_marker(traj_path: str) -> bool:
    try:
        needles = (
            b'"gt_state1_mismatch_',
            b'"gt_state0_mismatch_',
            b"STATE1 MISMATCH",
            b"STATE0 MISMATCH",
        )
        overlap = max(len(needle) for needle in needles) - 1
        tail = b""
        with open(traj_path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                data = tail + chunk
                if any(needle in data for needle in needles):
                    return True
                tail = data[-overlap:]
    except OSError:
        return False
    return False


def _load(traj_path: str, result_dir: str) -> tuple[bool, Optional[dict]]:
    try:
        stat = os.stat(traj_path)
    except OSError:
        return False, None
    key = (int(stat.st_mtime_ns), int(stat.st_size))
    cached = _CACHE.get(traj_path)
    if cached and cached[0] == key[0] and cached[1] == key[1]:
        return cached[2], cached[3]
    detail = _extract_detail(traj_path, result_dir)
    flag = detail is not None
    _CACHE[traj_path] = (key[0], key[1], flag, detail)
    return flag, detail


def task_has_state1_mismatch_fast(result_dir: str) -> bool:
    """Homepage-only mismatch check using a raw marker scan."""
    if not result_dir:
        return False
    traj_path = os.path.join(result_dir, "traj.jsonl")
    try:
        stat = os.stat(traj_path)
    except OSError:
        return False
    key = (int(stat.st_mtime_ns), int(stat.st_size))
    cached = _FAST_FLAG_CACHE.get(traj_path)
    if cached and cached[0] == key[0] and cached[1] == key[1]:
        return cached[2]
    flag = _traj_has_mismatch_marker(traj_path)
    _FAST_FLAG_CACHE[traj_path] = (key[0], key[1], flag)
    return flag


def task_has_state1_mismatch(result_dir: str) -> bool:
    if not result_dir:
        return False
    traj_path = os.path.join(result_dir, "traj.jsonl")
    flag, _ = _load(traj_path, result_dir)
    return flag


def task_state1_mismatch_detail(result_dir: str) -> Optional[dict]:
    if not result_dir:
        return None
    traj_path = os.path.join(result_dir, "traj.jsonl")
    _, detail = _load(traj_path, result_dir)
    return detail


def task_state1_mismatch_details(result_dir: str) -> list[dict]:
    if not result_dir:
        return []
    traj_path = os.path.join(result_dir, "traj.jsonl")
    return _extract_details(traj_path, result_dir)
