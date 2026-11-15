"""
Task management helper utilities for OSWorld evaluation.
"""

import json
import os
import shutil
from typing import List, Dict, Optional

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
# The default --test_config_base_dir. It means "search the task chain": our
# task JSON first (only tasks that differ from upstream), then upstream's copy
# in the submodule.
DEFAULT_TASK_CONFIG_BASE = "evaluation_examples"
TASK_CONFIG_CHAIN = (
    os.path.join(PROJECT_ROOT, "OSTutorial", "tasks"),
    os.path.join(PROJECT_ROOT, "benchmarks", "OSWorld_OG", "evaluation_examples"),
)
# Bases that mean the chain: the legacy default (saved in old args.json) and ours.
_CHAIN_ALIASES = (
    os.path.join(PROJECT_ROOT, DEFAULT_TASK_CONFIG_BASE),
    TASK_CONFIG_CHAIN[0],
)


def task_config_bases(config_base_dir: str = DEFAULT_TASK_CONFIG_BASE) -> List[str]:
    """Folders holding examples/<domain>/<id>.json, highest priority first.

    The default base is the chain (ours, then upstream). Any other base is used
    alone, relative to the project root unless absolute.
    """
    base = os.path.expanduser(config_base_dir or DEFAULT_TASK_CONFIG_BASE)
    base = base if os.path.isabs(base) else os.path.join(PROJECT_ROOT, base)
    # realpath: the repo is also reachable through a compat symlink.
    if os.path.realpath(base) in {os.path.realpath(a) for a in _CHAIN_ALIASES}:
        return list(TASK_CONFIG_CHAIN)
    return [base]


def resolve_task_config(
    domain: str, task_id: str, config_base_dir: str = DEFAULT_TASK_CONFIG_BASE
) -> str:
    """Path of a task JSON: the first base that has it, else the first base."""
    rel = os.path.join("examples", domain, f"{task_id}.json")
    bases = task_config_bases(config_base_dir)
    for base in bases:
        path = os.path.join(base, rel)
        if os.path.isfile(path):
            return path
    return os.path.join(bases[0], rel)


def find_task_domain(
    task_id: str, config_base_dir: str = DEFAULT_TASK_CONFIG_BASE
) -> Optional[str]:
    """Domain whose examples folder holds task_id, or None."""
    for base in task_config_bases(config_base_dir):
        examples = os.path.join(base, "examples")
        if not os.path.isdir(examples):
            continue
        for domain in sorted(os.listdir(examples)):
            if os.path.isfile(os.path.join(examples, domain, f"{task_id}.json")):
                return domain
    return None


_GT_STATE1_MISMATCH_TRAJ_KEYS = (
    "gt_state1_mismatch_selected_idx",
    "gt_state1_mismatch_rollout_hash",
    "gt_state1_mismatch_live_hash",
    "gt_state1_mismatch_recheck_s",
    "gt_state1_mismatch_rollout_capture_file",
    "gt_state1_mismatch_live_capture_file",
)


def _read_result_marker(run_dir: str, domain: str, example_id: str) -> str:
    result_path = os.path.join(run_dir, domain, example_id, "result.txt")
    if not os.path.isfile(result_path):
        return ""
    try:
        with open(result_path, "r", encoding="utf-8") as handle:
            return (handle.readline() or "").strip()
    except OSError:
        return ""


def _is_completed_result_marker(result_marker: str) -> bool:
    # Runtime resume treats any existing non-ERROR result.txt, including a
    # blank first line, as finished. Keep admission counting identical.
    marker = (result_marker or "").strip()
    return marker.upper() != "ERROR"


def _is_failed_result_marker(result_marker: str) -> bool:
    marker = (result_marker or "").strip()
    if not marker or marker.upper() == "ERROR":
        return False
    try:
        return float(marker) == 0.0
    except ValueError:
        return False


def task_has_state1_mismatch_marker(task_dir: str) -> bool:
    """Return True if a task trajectory records a GT STATE1 mismatch."""
    traj_path = os.path.join(task_dir, "traj.jsonl")
    if not os.path.isfile(traj_path):
        return False
    try:
        with open(traj_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if not isinstance(entry, dict) or not entry.get("Error"):
                    continue
                if any(key in entry for key in _GT_STATE1_MISMATCH_TRAJ_KEYS):
                    return True
                err = str(entry.get("Error") or "")
                if "GT-Rollout" in err and "STATE1 MISMATCH" in err:
                    return True
    except OSError:
        return False
    return False


def distribute_tasks(test_all_meta: Dict[str, List[str]]) -> List[tuple]:
    """
    Convert test_all_meta dictionary into a list of (domain, example_id) tuples.

    Args:
        test_all_meta: Dictionary mapping domain to list of example IDs

    Returns:
        List of (domain, example_id) tuples
    """
    all_tasks = []
    for domain, examples in test_all_meta.items():
        for example_id in examples:
            all_tasks.append((domain, example_id))
    return all_tasks


def get_unfinished(
    action_space: str,
    use_model: str,
    observation_type: str,
    result_dir: str,
    run_name: str,
    total_file_json: Dict[str, List[str]],
    resume_fail: bool = False,
) -> Dict[str, List[str]]:
    """
    Get unfinished tasks by checking which ones do not have a successful result
    in the current run.

    Args:
        action_space: Action space (e.g., "pyautogui")
        use_model: Model name
        observation_type: Observation type (e.g., "screenshot")
        result_dir: Base result directory
        run_name: Run name/timestamp
        total_file_json: Dictionary of all tasks to check
        resume_fail: If True, also treat failed tasks (result=0.0) as unfinished

    Returns:
        Dictionary of unfinished tasks (same structure as total_file_json)
    """
    # New structure: result_dir/action_space/obs_type/model/run_name/domain/example_id/
    target_dir = os.path.join(
        result_dir, action_space, observation_type, use_model, run_name
    )

    if not os.path.exists(target_dir):
        # New run, all tasks are unfinished
        return total_file_json

    finished = {}
    for domain in os.listdir(target_dir):
        if domain.startswith("run_") or domain == "args.json":
            continue  # Skip run folders and args.json
        finished[domain] = []
        domain_path = os.path.join(target_dir, domain)
        if os.path.isdir(domain_path):
            for example_id in os.listdir(domain_path):
                if example_id == "onboard":
                    continue
                example_path = os.path.join(domain_path, example_id)
                if os.path.isdir(example_path):
                    result_path = os.path.join(example_path, "result.txt")
                    if not os.path.isfile(result_path) and not resume_fail:
                        # Incomplete task: wipe the entire example dir (files +
                        # subdirs like gt_rollouts/) so a plain resume starts
                        # clean. --resume_fail preserves these artifacts; its
                        # caller marks every queued task ERROR instead.
                        try:
                            shutil.rmtree(example_path)
                            os.makedirs(example_path, exist_ok=True)
                        except OSError:
                            pass
                    elif os.path.isfile(result_path):
                        try:
                            with open(result_path, "r") as f:
                                val = f.readline().strip()
                        except Exception:
                            val = ""
                        # ERROR marker = treat as unfinished so resume reruns it.
                        if val.upper() == "ERROR":
                            continue
                        # --resume_fail: also treat 0.0 as unfinished
                        if resume_fail:
                            try:
                                if float(val) == 0.0:
                                    continue
                            except ValueError:
                                pass
                        finished[domain].append(example_id)

    if not finished:
        return total_file_json

    for domain, examples in finished.items():
        if domain in total_file_json:
            total_file_json[domain] = [
                x for x in total_file_json[domain] if x not in examples
            ]

    return total_file_json


def count_pending_tasks(
    run_dir: str,
    total_file_json: Dict[str, List[str]],
    *,
    resume_fail: bool = False,
    force_rerun_pairs: List[tuple[str, str]] | None = None,
) -> int:
    """Count tasks queued by resume without mutating result artifacts.

    Mirrors :func:`get_unfinished` completion rules, but is safe for a batch
    admission check: missing/``ERROR`` markers are pending, while a blank
    existing result marker is finished. ``0.0`` is pending only with
    ``resume_fail``. Explicit force-rerun pairs are added even when their
    existing result is successful.
    """
    pending = set()
    for domain, example_ids in total_file_json.items():
        for example_id in example_ids:
            result_path = os.path.join(run_dir, domain, example_id, "result.txt")
            if not os.path.isfile(result_path):
                pending.add((domain, example_id))
                continue
            marker = _read_result_marker(run_dir, domain, example_id)
            if not _is_completed_result_marker(marker):
                pending.add((domain, example_id))
            elif resume_fail and _is_failed_result_marker(marker):
                pending.add((domain, example_id))
    pending.update(force_rerun_pairs or ())
    return len(pending)


def filter_runtime_task_pairs(
    task_pairs,
    *,
    project_root: str,
    config_base_dir: str = "evaluation_examples",
    ignore_googledrive: bool = True,
):
    """Apply the task filters used before GTA1 workers are queued."""
    pairs = [(str(domain), str(example_id)) for domain, example_id in task_pairs]
    config_base = os.path.expanduser(config_base_dir)
    if not os.path.isabs(config_base):
        config_base = os.path.join(project_root, config_base)
    if ignore_googledrive:
        kept = []
        for domain, example_id in pairs:
            config_path = resolve_task_config(domain, example_id, config_base)
            try:
                with open(config_path, "r", encoding="utf-8") as handle:
                    if "googledrive" in handle.read().lower():
                        continue
            except OSError:
                pass
            kept.append((domain, example_id))
        pairs = kept

    excluded_path = os.path.join(
        project_root, "OSTutorial", "tasks", "excluded_tasks.txt"
    )
    try:
        with open(excluded_path, "r", encoding="utf-8") as handle:
            excluded = {
                line.strip()
                for line in handle
                if line.strip() and not line.lstrip().startswith("#")
            }
    except OSError:
        excluded = set()
    return [pair for pair in pairs if pair[1] not in excluded]


def get_result(
    action_space: str,
    use_model: str,
    observation_type: str,
    result_dir: str,
    run_name: str,
    total_file_json: Dict[str, List[str]],
):
    """
    Get results from the current run.

    Args:
        action_space: Action space (e.g., "pyautogui")
        use_model: Model name
        observation_type: Observation type (e.g., "screenshot")
        result_dir: Base result directory
        run_name: Run name/timestamp
        total_file_json: Dictionary of all tasks (for reference)

    Returns:
        List of result scores, or None if no results found
    """
    # New structure: result_dir/action_space/obs_type/model/run_name/domain/example_id/
    target_dir = os.path.join(
        result_dir, action_space, observation_type, use_model, run_name
    )
    if not os.path.exists(target_dir):
        print("New experiment, no result yet.")
        return None

    all_result = []

    for domain in os.listdir(target_dir):
        if domain.startswith("run_") or domain == "args.json":
            continue  # Skip run folders and args.json
        domain_path = os.path.join(target_dir, domain)
        if os.path.isdir(domain_path):
            for example_id in os.listdir(domain_path):
                example_path = os.path.join(domain_path, example_id)
                if os.path.isdir(example_path):
                    if "result.txt" in os.listdir(example_path):
                        try:
                            all_result.append(
                                float(
                                    open(
                                        os.path.join(example_path, "result.txt"), "r"
                                    ).read()
                                )
                            )
                        except Exception:
                            all_result.append(0.0)

    if not all_result:
        print("New experiment, no result yet.")
        return None
    else:
        print("Current Success Rate:", sum(all_result) / len(all_result) * 100, "%")
        return all_result


def get_rwom_ranker_error_tasks(
    action_space: str,
    use_model: str,
    observation_type: str,
    result_dir: str,
    run_name: str,
) -> Dict[str, List[str]]:
    """
    Find tasks that have R-WoM ranking parse errors in any step for a given run.

    We look for the error marker emitted by listwise_ranker._extract_ranking_from_response
    (both the new explicit error message and the older fallback string) inside
    traj.jsonl for every task directory that exists under this run_id.
    """
    target_dir = os.path.join(
        result_dir, action_space, observation_type, use_model, run_name
    )
    if not os.path.exists(target_dir):
        return {}

    error_tasks: Dict[str, List[str]] = {}
    # Phrases to detect both legacy and new parse failures
    markers = [
        "Error: could not parse ranking from ranker response.",
        "Fallback: could not parse ranking.",
    ]

    for domain in os.listdir(target_dir):
        if domain.startswith("run_") or domain == "args.json":
            continue
        domain_path = os.path.join(target_dir, domain)
        if not os.path.isdir(domain_path):
            continue
        for example_id in os.listdir(domain_path):
            if example_id == "onboard":
                continue
            example_path = os.path.join(domain_path, example_id)
            if not os.path.isdir(example_path):
                continue
            traj_path = os.path.join(example_path, "traj.jsonl")
            if not os.path.isfile(traj_path):
                continue
            try:
                with open(traj_path, "r", encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                continue
            if any(marker in content for marker in markers):
                error_tasks.setdefault(domain, []).append(example_id)

    return error_tasks
