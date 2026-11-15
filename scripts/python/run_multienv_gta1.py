"""
    This is the script to run GTA1 agents on OSWorld tasks using AWS provider.

    You should first set up the required environment variables:
    - OPENAI_API_KEY: For planner model (o3/GPT-4)
    - GTA1_SERVICE_URL: URL for grounding model vLLM server
    - GTA1_MODEL_NAME: Name of the grounding model (e.g., "inclusionAI/UI-Venus-1.5-8B")
    - GTA1_API_KEY: API key for grounding model (if needed)

    Command for GTA1 with o3 planner:
    ```
        python run_multienv_gta1.py \
            --headless \
            --observation_type screenshot \
            --planner_model o3 \
            --result_dir ./results \
            --test_all_meta_path evaluation_examples/test_all.json \
            --max_steps 20 \
            --num_envs 4 \
            --provider_name aws \
            --region us-west-2 \
            --client_password "osworld-public-evaluation"
    ```

    Command for GTA1 with Qwen planner (vLLM):
    ```
        # First, start vLLM server with Qwen model:
        # vllm serve Qwen/Qwen2.5-VL-7B-Instruct --host 0.0.0.0 --port 8000 --trust-remote-code

        python run_multienv_gta1.py \
            --headless \
            --observation_type screenshot \
            --planner_model qwen \
            --use_vllm_planner \
            --vllm_planner_base_url http://localhost:8000/v1 \
            --vllm_planner_api_key EMPTY \
            --result_dir ./results \
            --test_all_meta_path evaluation_examples/test_all.json \
            --max_steps 20 \
            --num_envs 4 \
            --provider_name aws \
            --region us-west-2 \
            --client_password "osworld-public-evaluation" \
            --max_runtime_hours 24
    ```

    Command for GTA1 with separate Judge vLLM (port 8003, same model as planner):
    ```
        # Start planner vLLM (e.g. port 8000) and judge vLLM (port 8003), then:
        # ./scripts/bash/GTA1_server_judge.sh [GPU_IDS]  # uses JUDGE_MODEL or POLICY_MODEL/PLANNER_MODEL from .env

        python run_multienv_gta1.py \
            ... \
            --judge_seperate_vllm \
            --vllm_judge_base_url http://localhost:8003/v1
    ```

    When running on AWS, set up SSH tunnels for planner, grounding, and judge so instances
    can reach your local vLLM servers: GTA1_tunnels_policy.sh, GTA1_tunnels_grounding.sh,
    and (if using --judge_seperate_vllm) GTA1_tunnels_judge.sh.

    Command for GTA1 with OpenCUA-7B planner (vLLM):
    ```
        # First, start vLLM server with OpenCUA-7B model:
        # vllm serve xlangai/OpenCUA-7B --host 0.0.0.0 --port 8002 --trust-remote-code --dtype auto

        python run_multienv_gta1.py \
            --headless \
            --observation_type screenshot \
            --planner_model opencua \
            --use_vllm_planner \
            --vllm_planner_base_url http://localhost:8002/v1 \
            --vllm_planner_api_key EMPTY \
            --result_dir ./results \
            --test_all_meta_path evaluation_examples/test_all.json \
            --max_steps 20 \
            --num_envs 4 \
            --provider_name aws \
            --region us-west-2 \
            --client_password "osworld-public-evaluation"
    ```

    For AWS parallel evaluation:
    - Set --num_envs to the number of parallel environments you want
    - Ensure AWS credentials are configured (via AWS CLI or environment variables)
    - The script will automatically manage AWS instances and clean them up

    Runtime limit:
    - Use --max_runtime_hours to set a maximum runtime limit (e.g., --max_runtime_hours 24)
    - When the limit is reached, the script will gracefully terminate all processes
    - If not set, the script will run until all tasks are completed

    Resume a run (skip completed tasks, run only remaining):
    - Use --resume with the run folder name (e.g. 2026_01_30@123456)
    - Use the same --action_space, --observation_type, --result_dir, and model args as the original run
    - Only tasks without a successful non-ERROR result.txt in that run will be queued
    - Tasks whose result.txt contains ERROR are queued again automatically
    - With --task_ids, only the selected tasks are considered (except resume mode below)
    - With --resume + --task_ids, force_rerun is auto-activated: selected tasks are rerun even if already completed
    - --force_rerun_task can also be used standalone to force rerun without --resume
"""

from __future__ import annotations
import copy
import json
import os
import signal
import sys
import threading
import time
from multiprocessing import Process, Manager
from pathlib import Path

# Add project root and script dir to path for imports
_script_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_script_dir, "../.."))
sys.path.insert(0, _script_dir)

# ruff: noqa: E402 — imports must come after sys.path modification
from gta1.cli_args import config
from gta1.aws_utils import _skip_aws_termination
from gta1.lifecycle import (
    aws_cleanup,
    final_cleanup,
    signal_handler,
    terminate_processes_with_grace,
    terminate_processes_on_error,
)
import gta1.lifecycle as _lifecycle
from gta1.preflight import (
    validate_vllm_urls_before_vm as _validate_vllm_urls_before_vm,
)
from gta1.provider_pool import provider_config_for_assignment
from gta1.run_setup import (
    ResumeActiveLockError,
    acquire_resume_lock_if_needed,
    capture_server_info,
    clear_worker_task_files,
    copy_vllm_logs,
    materialize_policy_overwrite_resume_links,
    record_session_start,
    release_resume_lock,
    resolve_run_name,
    save_run_identity_files,
    setup_prompts_logging,
    setup_run_dir,
    setup_tutorial_lookup,
    write_run_start_timestamp,
)
from gta1.resume_utils import validate_resume_flags_match_prior_run
from gta1.task_selection import clear_task_artifacts, resolve_tasks_to_run
from gta1.stagger import resolve_stagger_seconds
from gta1.failure_categories import read_task_failure
from gta1.vllm_utils import (
    snapshot_vllm_engine_stats as _snapshot_vllm_engine_stats,
)
from gta1.vllm_autoscaler import (
    AUTOSCALER_DECREASE_COOLDOWN_CYCLES as _AUTOSCALER_DECREASE_COOLDOWN_CYCLES,
    AUTOSCALER_INTERVAL_SECONDS as _AUTOSCALER_INTERVAL_SECONDS,
    AUTOSCALER_WINDOW_SAMPLES as _AUTOSCALER_WINDOW_SAMPLES,
    build_autoscaler_state as _build_vllm_autoscaler_state,
    choose_next_active_worker_limit as _choose_next_active_worker_limit,
    count_active_worker_tasks as _count_active_worker_tasks,
    load_resume_active_worker_limit as _load_resume_active_worker_limit,
    should_hold_decrease_cooldown as _should_hold_decrease_cooldown,
    should_start_vllm_autoscaler as _should_start_vllm_autoscaler,
)
from gta1.run_setup import _get_combined_model_name
from task_helpers import (
    distribute_tasks,
    get_result,
    resolve_task_config,
    task_has_state1_mismatch_marker,
)
from logging_helper import setup_logging

# Heavy imports (torch/easyocr via DesktopEnv) — deferred until workers start
run_env_tasks_qwen = None


def _load_worker_modules():
    """Import heavy worker modules on first use, not at startup."""
    global run_env_tasks_qwen
    if run_env_tasks_qwen is None:
        from gta1.worker import run_env_tasks_qwen as _qwen

        run_env_tasks_qwen = _qwen


# Constants
PROCESS_CHECK_INTERVAL = 1
_WORKER_CLEANUP_KILL_DEADLINE_DEFAULT_SECONDS = 120.0

# import wandb

# load the environment variables from .env file
if os.path.exists(".env"):
    from dotenv import load_dotenv

    load_dotenv()


args = config()  # Get command line arguments first

# Set up logging using helper
logger = setup_logging(args.log_level)
# Get datetime_str from logging_helper for use in file paths
from logging_helper import datetime_str  # noqa: E402

if not (os.environ.get("OSWORLD_RUN_SESSION_ID") or "").strip():
    os.environ["OSWORLD_RUN_SESSION_ID"] = f"{datetime_str}-{os.getpid()}"

# When --print_prompts: log planner/judge/grounding prompts
setup_prompts_logging(args, datetime_str)


# ---------------------------------------------------------------------------
# Worker helpers
# ---------------------------------------------------------------------------


def _build_worker_args(
    task_queue,
    w_args,
    shared_scores,
    idx,
    num_envs,
    run_instance_ids,
    task_runner,
    shared_remaining,
    shared_remaining_lock,
    port_offset,
    max_active_workers=None,
):
    """Build the args tuple for a worker process."""
    if task_runner is run_env_tasks_qwen:
        return (
            task_queue,
            w_args,
            shared_scores,
            idx,
            num_envs,
            run_instance_ids,
            shared_remaining,
            shared_remaining_lock,
            port_offset,
            max_active_workers,
        )
    return (
        task_queue,
        w_args,
        shared_scores,
        idx,
        num_envs,
        run_instance_ids,
        shared_remaining,
        shared_remaining_lock,
        port_offset,
    )


def _safe_worker_wrapper(task_runner, args_tuple):
    """Wrapper that catches and logs uncaught exceptions in worker processes."""
    import logging as _logging
    import traceback as _tb

    _logger = _logging.getLogger("worker")
    try:
        # ``multiprocessing`` workers inherit the supervisor's SIGINT/SIGTERM
        # handlers. Install the owner-thread handler in the child before any
        # task/setup code runs; it only raises and lets the worker finally own
        # snapshot/pool teardown.
        worker_index = args_tuple[3] if len(args_tuple) > 3 else 0
        _install_worker_signal_handlers(worker_index)
        task_runner(*args_tuple)
    except Exception:
        _logger.error("Worker %s crashed:\n%s", os.getpid(), _tb.format_exc())
        raise


def _install_worker_signal_handlers(worker_index: int) -> None:
    """Install signal handlers that unwind to the worker's cleanup owner."""
    from gta1.worker_helpers import process_signal_handler

    def _handler(signum, frame):
        return process_signal_handler(signum, frame, worker_index)

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)


def _start_worker(task_runner, args_tuple, name):
    """Create, start, and return a daemon worker Process."""
    p = Process(
        target=_safe_worker_wrapper,
        args=(task_runner, args_tuple),
        name=name,
    )
    p.daemon = True
    p.start()
    logger.info(f"Started process {p.name} with PID {p.pid}")
    return p


def _reset_resume_autoscaler_state(
    run_dir: str,
    num_envs: int,
    has_backlog: bool,
    *,
    preserve_learned_limit: bool,
) -> int:
    """Reset session metrics while preserving a learned resume cap."""
    initial_limit = (
        _load_resume_active_worker_limit(run_dir, num_envs)
        if preserve_learned_limit
        else num_envs
    )
    if not run_dir:
        return initial_limit
    autoscaler_state_path = os.path.join(run_dir, "autoscaler_state.json")
    try:
        with open(autoscaler_state_path, "w", encoding="utf-8") as f:
            json.dump(
                _build_vllm_autoscaler_state(
                    configured_num_envs=num_envs,
                    max_active_workers=initial_limit,
                    avg_wait=0.0,
                    recent_waits=[],
                    active_workers=0,
                    has_backlog=has_backlog,
                    cooldown_remaining=0,
                    last_scale_action="",
                ),
                f,
            )
        logger.info(
            "Resume run: reset autoscaler session metrics "
            "(num_envs=%d, initial_max_active=%d, has_backlog=%s).",
            num_envs,
            initial_limit,
            has_backlog,
        )
    except Exception as e:
        logger.warning(
            "Resume run: could not reset autoscaler_state.json at %s: %s",
            autoscaler_state_path,
            e,
        )
    return initial_limit


# ---------------------------------------------------------------------------
# run_evaluation() — the main worker orchestration loop
# ---------------------------------------------------------------------------


_RETRYABLE_RUNTIME_ERROR_MARKERS = (
    "ERROR worker_task",
    "InstanceFailedError",
    "Task-level error",
    "VM failed to become ready",
    "VM connection check failed",
    "No host port mapping found",
    "Not enough RAM on Docker host",
    "SingularityLaunchPressureError",
    "Screenshot is None or not bytes",
    "Failed to get screenshot after",
    "BrowserType.connect_over_cdp",
    "connect ECONNREFUSED",
    "Connection refused",
    "No route to host",
    "timed out after",
    "Received signal 15",
)


def _read_text_or_empty(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _last_traj_entry_has_error(traj_path: Path) -> bool:
    if not traj_path.is_file():
        return False
    last_line = ""
    try:
        with traj_path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip():
                    last_line = line
    except OSError:
        return False
    if not last_line:
        return False
    try:
        entry = json.loads(last_line)
    except json.JSONDecodeError:
        return '"Error"' in last_line or "'Error'" in last_line
    return bool(isinstance(entry, dict) and entry.get("Error"))


def _runtime_has_retryable_error(runtime_text: str) -> bool:
    if not runtime_text:
        return False
    runtime_lower = runtime_text.lower()
    return any(
        marker.lower() in runtime_lower for marker in _RETRYABLE_RUNTIME_ERROR_MARKERS
    )


def _task_key_set(original_tasks) -> set[tuple[str, str]]:
    if isinstance(original_tasks, dict):
        return {
            (domain, eid)
            for domain, example_ids in original_tasks.items()
            for eid in example_ids
        }
    return set(original_tasks)


def _collect_error_tasks(run_dir: str, original_tasks) -> list:
    """Find tasks from the run that ended with ERROR or a terminal no-result failure.

    Auto-retry should match the monitor-facing failure signals:
    explicit ``result.txt=ERROR``, final trajectory ``Error``, and terminal
    runtime markers from VM/setup failures that can leave no ``result.txt``.
    GT STATE1 mismatches are intentionally excluded because rerunning them as
    generic ERROR tasks hides the mismatch signal without fixing the root cause.
    """
    error_tasks = []
    original_set = _task_key_set(original_tasks)
    run_path = Path(run_dir)
    if not run_path.is_dir():
        logger.warning(
            "Auto-retry: run_dir %s is missing; skipping ERROR task collection.",
            run_dir,
        )
        return error_tasks
    for domain_dir in sorted(run_path.iterdir()):
        if not domain_dir.is_dir():
            continue
        domain = domain_dir.name
        for task_dir in sorted(domain_dir.iterdir()):
            if not task_dir.is_dir():
                continue
            eid = task_dir.name
            if (domain, eid) not in original_set:
                continue
            if task_has_state1_mismatch_marker(str(task_dir)):
                continue

            structured_failure = read_task_failure(task_dir)
            if structured_failure is not None and "retryable" in structured_failure:
                if bool(structured_failure.get("retryable")):
                    error_tasks.append((domain, eid))
                continue

            result_file = task_dir / "result.txt"
            result_marker = ""
            if result_file.is_file():
                result_marker = _read_text_or_empty(result_file).strip()
                if result_marker.upper() == "ERROR":
                    error_tasks.append((domain, eid))
                    continue
                if result_marker:
                    continue

            if _last_traj_entry_has_error(task_dir / "traj.jsonl"):
                error_tasks.append((domain, eid))
                continue

            runtime_text = _read_text_or_empty(task_dir / "runtime.log")
            if _runtime_has_retryable_error(runtime_text):
                error_tasks.append((domain, eid))
    return error_tasks


def _clear_auto_retry_task_artifacts(run_dir: str, error_tasks: list) -> None:
    """Clear stale per-task artifacts before the in-process auto-retry pass."""
    for domain, eid in error_tasks:
        clear_task_artifacts(run_dir, domain, eid, logger)


_LOCAL_SINGULARITY_HOSTS = {"", "local", "localhost", "127.0.0.1"}


def _normalized_retry_host(host) -> str | None:
    normalized = str(host or "").strip().lower()
    return normalized or None


def _is_local_singularity_host(host) -> bool:
    return str(host or "").strip().lower() in _LOCAL_SINGULARITY_HOSTS


def _retry_host_specs(values) -> list[tuple[str, int]]:
    specs = []
    for raw_spec in values or ():
        spec = str(raw_spec or "").strip()
        if ":" not in spec:
            continue
        host, count_text = spec.rsplit(":", 1)
        host = _normalized_retry_host(host)
        try:
            count = int(count_text)
        except (TypeError, ValueError):
            continue
        if host and count > 0:
            specs.append((host, count))
    return specs


def _retry_pool_assignments(args, pool_entries) -> list[tuple[str, str | None]]:
    """Return effective worker assignments, retaining explicit host pins."""
    source_entries = [entry for entry in pool_entries if isinstance(entry, dict)]
    worker_providers = list(getattr(args, "_worker_providers", []) or [])
    worker_hosts = getattr(args, "_worker_singularity_hosts", None)
    has_entry_hosts = any(
        str(entry.get("provider") or "").strip().lower() == "singularity"
        and _normalized_retry_host(entry.get("host")) is not None
        for entry in source_entries
    )

    assignments: list[tuple[str, str | None]] = []
    if worker_providers and (worker_hosts is not None or not has_entry_hosts):
        for index, provider in enumerate(worker_providers):
            provider = str(provider or "").strip().lower()
            host = None
            if provider == "singularity" and worker_hosts is not None:
                if index < len(worker_hosts):
                    host = _normalized_retry_host(worker_hosts[index])
            assignments.append((provider, host))
    else:
        remaining = []
        for entry in source_entries:
            try:
                count = max(0, int(entry.get("max", 0)))
            except (TypeError, ValueError):
                count = 0
            remaining.append(count)
        while any(count > 0 for count in remaining):
            for index, entry in enumerate(source_entries):
                if remaining[index] <= 0:
                    continue
                provider = str(entry.get("provider") or "").strip().lower()
                host = (
                    _normalized_retry_host(entry.get("host"))
                    if provider == "singularity"
                    else None
                )
                assignments.append((provider, host))
                remaining[index] -= 1

    # Effective --providers assignments are authoritative. Legacy
    # singularity_hosts must not silently replace another provider during
    # retry construction.
    host_specs = (
        []
        if getattr(args, "providers", None) is not None
        else _retry_host_specs(getattr(args, "singularity_hosts", None))
    )
    singularity_indices = [
        index
        for index, (provider, _host) in enumerate(assignments)
        if provider == "singularity"
    ]
    if host_specs and (
        not singularity_indices
        or all(assignments[index][1] is None for index in singularity_indices)
    ):
        host_assignments = [
            (host, _index) for host, count in host_specs for _index in range(count)
        ]
        if singularity_indices:
            for index, (host, _host_index) in zip(
                singularity_indices, host_assignments
            ):
                assignments[index] = ("singularity", host)
        else:
            assignments = [("singularity", host) for host, _ in host_assignments]

    return [assignment for assignment in assignments if assignment[0]]


def _retry_is_pinned(args) -> bool:
    return bool(
        getattr(args, "providers", None) or getattr(args, "singularity_hosts", None)
    )


def _retry_uses_local_singularity(args) -> bool:
    """Return whether retry assignments are known to be local Singularity."""
    providers = list(getattr(args, "_worker_providers", []) or [])
    hosts = getattr(args, "_worker_singularity_hosts", None)
    if not providers:
        return False
    for index, provider in enumerate(providers):
        if str(provider or "").strip().lower() != "singularity":
            return False
        if (
            hosts is None
            or index >= len(hosts)
            or not _is_local_singularity_host(hosts[index])
        ):
            return False
    return True


def _retry_host_pressure_hosts(args) -> list[str]:
    hosts = []
    for entry in getattr(args, "_provider_pool_config", []) or []:
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider") or "").strip().lower()
        host = str(entry.get("host") or "").strip()
        label = host or provider
        if label and label not in hosts:
            hosts.append(label)
    return hosts or ["local"]


def _build_pinned_auto_retry_args(args, retry_task_count: int):
    """Rebuild retry state from explicit provider/host assignments."""
    retry_args = copy.copy(args)
    pool_entries = [
        dict(entry)
        for entry in (getattr(args, "_provider_pool_config", []) or [])
        if isinstance(entry, dict)
    ]
    assignments = _retry_pool_assignments(args, pool_entries)
    if not assignments:
        raise RuntimeError(
            "Auto-retry has explicit provider routing but no effective assignments"
        )

    try:
        configured_workers = max(1, int(getattr(args, "num_envs", len(assignments))))
    except (TypeError, ValueError):
        configured_workers = len(assignments)
    worker_count = min(configured_workers, retry_task_count, len(assignments))
    selected_assignments = assignments[:worker_count]

    ordered_keys = []
    selected_counts = {}
    for provider, host in selected_assignments:
        key = (provider, _normalized_retry_host(host))
        if key not in selected_counts:
            ordered_keys.append(key)
            selected_counts[key] = 0
        selected_counts[key] += 1

    parallel_rollout = bool(
        getattr(args, "gt_rollout", False) and getattr(args, "parallel_rollout", False)
    )
    if parallel_rollout:
        try:
            proposed_actions = int(getattr(args, "n_proposed_actions", 3) or 3)
        except (TypeError, ValueError):
            proposed_actions = 3
        parallel_multiplier = max(1, proposed_actions) + 1
    else:
        parallel_multiplier = 1

    retry_pool = []
    for provider, host in ordered_keys:
        matching = [
            entry
            for entry in pool_entries
            if str(entry.get("provider") or "").strip().lower() == provider
            and _normalized_retry_host(entry.get("host")) == host
        ]
        entry = dict(matching[0]) if matching else {}
        if len(matching) > 1 and any("pool_max" in item for item in matching):
            entry["pool_max"] = sum(
                int(item.get("pool_max", item.get("max", 0))) for item in matching
            )
        entry["provider"] = provider
        entry["host"] = host
        entry["max"] = selected_counts[(provider, host)]

        if provider == "singularity":
            required_pool_capacity = entry["max"]
            if parallel_rollout:
                required_pool_capacity = max(
                    required_pool_capacity, entry["max"] * parallel_multiplier
                )
                entry["disable_max_launching"] = True
            if getattr(args, "overlap_post_task", False) and _is_local_singularity_host(
                host
            ):
                required_pool_capacity = max(
                    required_pool_capacity, entry["max"] * 3 // 2
                )
            if "pool_max" in entry:
                try:
                    entry["pool_max"] = max(
                        required_pool_capacity, int(entry["pool_max"])
                    )
                except (TypeError, ValueError):
                    entry["pool_max"] = required_pool_capacity
            elif required_pool_capacity > entry["max"]:
                entry["pool_max"] = required_pool_capacity
        retry_pool.append(entry)

    retry_args.provider_name = retry_pool[0]["provider"]
    retry_args.num_envs = worker_count
    retry_args._provider_pool_config = retry_pool
    retry_args._provider_worker_counts = {
        (host or provider): sum(
            1
            for current_provider, current_host in selected_assignments
            if current_provider == provider and current_host == host
        )
        for provider, host in ordered_keys
    }
    retry_args._worker_providers = [provider for provider, _ in selected_assignments]
    retry_hosts = [
        host if provider == "singularity" else None
        for provider, host in selected_assignments
    ]
    original_worker_hosts = getattr(args, "_worker_singularity_hosts", None)
    retry_args._worker_singularity_hosts = (
        retry_hosts
        if original_worker_hosts is not None
        or any(host is not None for host in retry_hosts)
        else None
    )
    host_worker_indices = {}
    for index, (provider, host) in enumerate(selected_assignments):
        if provider == "singularity" and host is not None:
            host_worker_indices.setdefault(host, []).append(index)
    retry_args._singularity_host_worker_indices = host_worker_indices or None

    if getattr(args, "providers", None) is not None:
        retry_args.providers = [
            f"{entry['host'] if entry['provider'] == 'singularity' and entry.get('host') else entry['provider']}:{entry['max']}"
            for entry in retry_pool
        ]
    if getattr(args, "singularity_hosts", None) is not None:
        retry_args.singularity_hosts = [
            f"{entry['host']}:{entry['max']}"
            for entry in retry_pool
            if entry["provider"] == "singularity" and entry.get("host")
        ]
    if (
        _retry_uses_local_singularity(retry_args)
        and getattr(args, "client_password", None) == "osworld-public-evaluation"
    ):
        retry_args.client_password = "password"
    return retry_args


def _build_auto_retry_args(args, retry_task_count: int):
    """Return isolated local-Singularity args for an auto-retry pass."""
    if retry_task_count < 1:
        raise ValueError("retry_task_count must be positive")
    if _retry_is_pinned(args):
        return _build_pinned_auto_retry_args(args, retry_task_count)

    retry_args = copy.copy(args)
    try:
        configured_workers = max(1, int(getattr(args, "num_envs", 1)))
    except (TypeError, ValueError):
        configured_workers = 1

    local_entries = []
    local_capacity = 0
    local_pool_capacity = 0
    local_max_launching_disabled = False
    for entry in getattr(args, "_provider_pool_config", []) or []:
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider") or "").strip().lower()
        host = str(entry.get("host") or "").strip().lower()
        if provider != "singularity" or host not in (
            "",
            "local",
            "localhost",
            "127.0.0.1",
        ):
            continue
        try:
            worker_capacity = max(0, int(entry.get("max", 0)))
        except (TypeError, ValueError):
            worker_capacity = 0
        try:
            pool_capacity = max(
                worker_capacity, int(entry.get("pool_max", worker_capacity))
            )
        except (TypeError, ValueError):
            pool_capacity = worker_capacity
        local_entries.append(entry)
        local_capacity += worker_capacity
        local_pool_capacity += pool_capacity
        local_max_launching_disabled |= bool(entry.get("disable_max_launching"))

    # Keep retry concurrency within the local worker allocation when the main
    # run already configured one. Docker-only runs get a bounded local fallback
    # and still go through the local provider pool's capacity checks.
    if local_capacity > 0:
        configured_workers = min(configured_workers, local_capacity)
    retry_worker_count = min(configured_workers, retry_task_count)

    fallback_pool_capacity = retry_worker_count
    parallel_rollout = bool(
        getattr(args, "gt_rollout", False) and getattr(args, "parallel_rollout", False)
    )
    if parallel_rollout:
        try:
            proposed_actions = int(getattr(args, "n_proposed_actions", 3) or 3)
        except (TypeError, ValueError):
            proposed_actions = 3
        fallback_pool_capacity = max(
            fallback_pool_capacity,
            retry_worker_count * (max(1, proposed_actions) + 1),
        )
    if getattr(args, "overlap_post_task", False):
        fallback_pool_capacity = max(
            fallback_pool_capacity,
            retry_worker_count * 3 // 2,
        )

    retry_args.provider_name = "singularity"
    retry_args.providers = None
    retry_args.singularity_hosts = [f"local:{retry_worker_count}"]
    retry_args.num_envs = retry_worker_count
    if getattr(args, "client_password", None) == "osworld-public-evaluation":
        retry_args.client_password = "password"
    original_provider = str(getattr(args, "provider_name", "")).strip().lower()
    original_vm_path = str(getattr(args, "path_to_vm", "") or "").strip()
    expanded_vm_path = os.path.expandvars(os.path.expanduser(original_vm_path))
    if original_provider in {"aws", "vmware", "virtualbox"} or (
        original_vm_path and not os.path.isfile(expanded_vm_path)
    ):
        # Cloud instance IDs, VMware bundles, and remote/nonexistent paths are
        # provider-specific. Let local Singularity resolve its configured image.
        retry_args.path_to_vm = None

    # Replace original Docker/mixed pool with a local-only pool. Keep local
    # pool headroom and launch-gate settings used by overlap/parallel rollout.
    local_pool_entry = {
        "provider": "singularity",
        "host": "local",
        "max": retry_worker_count,
    }
    preserved_pool_capacity = max(local_pool_capacity, fallback_pool_capacity)
    if local_entries and preserved_pool_capacity > retry_worker_count:
        local_pool_entry["pool_max"] = preserved_pool_capacity
    if local_entries and local_max_launching_disabled:
        local_pool_entry["disable_max_launching"] = True
    if parallel_rollout:
        local_pool_entry["disable_max_launching"] = True
    retry_args._provider_pool_config = [local_pool_entry]
    retry_args._provider_worker_counts = {"local": retry_worker_count}
    retry_args._worker_providers = ["singularity"] * retry_worker_count
    retry_args._worker_singularity_hosts = ["local"] * retry_worker_count
    retry_args._singularity_host_worker_indices = {
        "local": list(range(retry_worker_count))
    }

    return retry_args


def _local_singularity_kvm_status() -> tuple[bool, str]:
    """Return whether this host can launch local Singularity VMs."""
    if not os.path.exists("/dev/kvm"):
        return False, "/dev/kvm not found on local host"
    if not os.access("/dev/kvm", os.W_OK):
        return False, "/dev/kvm is not writable on local host"
    return True, ""


def _prepare_tasks(args, test_all_meta) -> list:
    """Filter and prepare tasks from meta mapping or an already-materialized pair list."""
    if isinstance(test_all_meta, dict):
        all_tasks = distribute_tasks(test_all_meta)
    else:
        all_tasks = list(test_all_meta)

    if getattr(args, "ignore_googledrive", True):
        _config_base = getattr(args, "test_config_base_dir", "evaluation_examples")

        def _needs_googledrive(domain: str, example_id: str) -> bool:
            cfg_path = resolve_task_config(domain, example_id, _config_base)
            try:
                with open(cfg_path, "r", encoding="utf-8") as _f:
                    return "googledrive" in _f.read().lower()
            except OSError:
                return False

        before = len(all_tasks)
        all_tasks = [(d, e) for d, e in all_tasks if not _needs_googledrive(d, e)]
        skipped = before - len(all_tasks)
        if skipped:
            logger.info("Skipped %d Google Drive task(s).", skipped)

    _excluded_tasks_file = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "evaluation_examples",
        "excluded_tasks.txt",
    )
    if os.path.isfile(_excluded_tasks_file):
        _excluded_ids: set[str] = set()
        with open(_excluded_tasks_file, "r", encoding="utf-8") as _ef:
            for _line in _ef:
                _line = _line.strip()
                if _line and not _line.startswith("#"):
                    _excluded_ids.add(_line)
        if _excluded_ids:
            before = len(all_tasks)
            all_tasks = [(d, e) for d, e in all_tasks if e not in _excluded_ids]
            skipped = before - len(all_tasks)
            if skipped:
                logger.info(
                    "Skipped %d excluded task(s) from %s.",
                    skipped,
                    _excluded_tasks_file,
                )

    logger.info(f"Total tasks: {len(all_tasks)}")
    return all_tasks


def _resolve_stagger_seconds(args, num_envs: int) -> float:
    return resolve_stagger_seconds(args, num_envs, logger=logger)


def _autoscaler_read_state(run_dir, shared_remaining):
    """Read active worker count and backlog status."""
    active = _count_active_worker_tasks(run_dir)
    backlog = True
    if shared_remaining is not None:
        try:
            backlog = shared_remaining.value > 0
        except Exception:
            backlog = True
    return active, backlog


def _autoscaler_persist(
    run_dir,
    num_envs,
    shared_max_active_workers,
    shared_remaining,
    wait_history,
    cooldown,
    avg_wait,
    last_action=None,
    waiting_for_scale_down_effect=False,
):
    """Write autoscaler state to JSON file."""
    try:
        active, backlog = _autoscaler_read_state(run_dir, shared_remaining)
        with open(
            os.path.join(run_dir, "autoscaler_state.json"), "w", encoding="utf-8"
        ) as f:
            json.dump(
                _build_vllm_autoscaler_state(
                    configured_num_envs=num_envs,
                    max_active_workers=shared_max_active_workers.value,
                    avg_wait=avg_wait,
                    recent_waits=wait_history,
                    active_workers=active,
                    has_backlog=backlog,
                    cooldown_remaining=cooldown,
                    last_scale_action=last_action,
                    waiting_for_scale_down_effect=waiting_for_scale_down_effect,
                ),
                f,
            )
    except Exception:
        pass


def _autoscaler_log_action(
    run_dir, action, old_max, new_max, num_envs, avg_wait, wait_history, active, backlog
):
    """Append a scaling action to autoscaler_history.jsonl."""
    try:
        entry = json.dumps(
            {
                "ts": time.time(),
                "action": action,
                "old_max": old_max,
                "new_max": new_max,
                "hard_limit": num_envs,
                "avg_wait": round(avg_wait, 1),
                "recent_waits": list(wait_history),
                "active_workers": active,
                "has_backlog": backlog,
            }
        )
        with open(os.path.join(run_dir, "autoscaler_history.jsonl"), "a") as hf:
            hf.write(entry + "\n")
    except Exception:
        pass


def _autoscaler_loop(
    args, num_envs, run_dir, shared_max_active_workers, shared_remaining
):
    """Main autoscaler loop — runs in a daemon thread."""
    from gta1.vllm_utils import (
        get_vllm_wait_count,
        _extract_port,
        _record_log_baselines,
        _resolve_service_host_port,
        append_vllm_stats_log,
    )

    _INTERVAL = _AUTOSCALER_INTERVAL_SECONDS
    _WINDOW = _AUTOSCALER_WINDOW_SAMPLES
    planner_url = getattr(args, "vllm_planner_base_url", "") or ""
    if _extract_port(planner_url) == "?":
        return
    configs = getattr(args, "vllm_server_configs", {}) or {}
    # Resolve the policy server's REAL host/port. When reached via an SSH tunnel
    # the base-URL port is a local tunnel port (e.g. 8003) that names no log on
    # disk; the captured config carries the server's real port (e.g. 8002).
    policy_host, port = _resolve_service_host_port(
        configs, getattr(args, "vllm_server_host", "") or "", "policy", planner_url
    )

    # Record current log file sizes so we only read stats written from now on
    # (ignores stale data from previous runs/sessions).
    _record_log_baselines(port, host=policy_host)

    wait_history: list[int] = []
    cooldown = 0
    waiting_for_scale_down_effect = False

    def _persist(avg, action=None):
        _autoscaler_persist(
            run_dir,
            num_envs,
            shared_max_active_workers,
            shared_remaining,
            wait_history,
            cooldown,
            avg,
            action,
            waiting_for_scale_down_effect,
        )

    _persist(0.0)

    while True:
        try:
            wait = get_vllm_wait_count(port, host=policy_host)
            if wait is not None:
                wait_history.append(wait)
                if len(wait_history) > _WINDOW:
                    wait_history.pop(0)
                avg_wait = sum(wait_history) / len(wait_history)

                if cooldown > 0 or waiting_for_scale_down_effect:
                    if cooldown > 0:
                        cooldown -= 1
                    active, _ = _autoscaler_read_state(run_dir, shared_remaining)
                    if _should_hold_decrease_cooldown(
                        cooldown_remaining=cooldown,
                        awaiting_decrease_effect=waiting_for_scale_down_effect,
                        active_workers=active,
                        max_active_workers=shared_max_active_workers.value,
                    ):
                        _persist(avg_wait)
                        time.sleep(_INTERVAL)
                        continue
                    if waiting_for_scale_down_effect:
                        logger.info(
                            "vLLM autoscaler: scale-down cap now effective "
                            "(active=%d <= max_active=%d); collecting fresh wait window",
                            active,
                            shared_max_active_workers.value,
                        )
                        waiting_for_scale_down_effect = False
                        wait_history.clear()
                        _persist(0.0)
                        time.sleep(_INTERVAL)
                        continue

                old_max = shared_max_active_workers.value
                if len(wait_history) >= _WINDOW:
                    active, backlog = _autoscaler_read_state(run_dir, shared_remaining)
                    new_max, action = _choose_next_active_worker_limit(
                        hard_limit=num_envs,
                        current_limit=old_max,
                        active_workers=active,
                        wait_history=wait_history,
                        has_backlog=backlog,
                    )
                    if new_max != old_max:
                        shared_max_active_workers.value = new_max
                        cooldown = (
                            _AUTOSCALER_DECREASE_COOLDOWN_CYCLES
                            if action == "decrease"
                            else 0
                        )
                        waiting_for_scale_down_effect = action == "decrease"
                        logger.info(
                            "vLLM autoscaler: avg_wait=%.1f, max_active %d -> %d (%s)",
                            avg_wait,
                            old_max,
                            new_max,
                            action,
                        )
                        _persist(avg_wait, action)
                        _autoscaler_log_action(
                            run_dir,
                            action,
                            old_max,
                            new_max,
                            num_envs,
                            avg_wait,
                            wait_history,
                            active,
                            backlog,
                        )
                        wait_history.clear()
                        time.sleep(_INTERVAL)
                        continue
                _persist(avg_wait)
        except Exception as e:
            logger.debug("vLLM autoscaler error: %s", e)
        # Append full vLLM stats to JSONL log every cycle
        try:
            append_vllm_stats_log(args, run_dir)
        except Exception:
            pass
        time.sleep(_INTERVAL)


def _start_autoscaler_thread(
    args, num_envs, run_dir, shared_max_active_workers, shared_remaining
):
    """Start vLLM autoscaler daemon thread if using vLLM planner."""
    if not _should_start_vllm_autoscaler(args):
        return
    threading.Thread(
        target=_autoscaler_loop,
        args=(args, num_envs, run_dir, shared_max_active_workers, shared_remaining),
        daemon=True,
    ).start()
    logger.info(
        "vLLM autoscaler started (interval=%ss, window=%s samples)",
        _AUTOSCALER_INTERVAL_SECONDS,
        _AUTOSCALER_WINDOW_SAMPLES,
    )


def _format_worker_wait_status(alive, run_dir: str | None) -> str:
    worker_bits = [
        f"{getattr(p, 'name', '?')}(pid={getattr(p, 'pid', '?')})" for p in alive
    ]
    marker_bits: list[str] = []
    if run_dir and os.path.isdir(run_dir):
        now = time.time()
        for marker_path in sorted(Path(run_dir).glob("worker_*_task.json")):
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(marker, dict):
                continue
            task_type = marker.get("task_type", "?")
            task_id = marker.get("task_id", "?")
            phase = marker.get("phase", "?")
            provider = marker.get("provider", "?")
            started_at = marker.get("started_at")
            if started_at is None:
                try:
                    started_at = marker_path.stat().st_mtime
                except OSError:
                    started_at = now
            try:
                age_s = max(0, int(now - float(started_at)))
            except (TypeError, ValueError):
                age_s = 0
            marker_bits.append(
                f"{marker_path.name}:{provider}:{phase}:{task_type}/{task_id}:age={age_s}s"
            )
    if marker_bits:
        return f"alive={worker_bits}; current_tasks={marker_bits}"
    return f"alive={worker_bits}"


def _materialize_gt_ownership_snapshots(processes, run_dir) -> list[str]:
    """Turn dead-worker snapshots into normal cleanup markers for reaping."""
    if not run_dir or not os.path.isdir(run_dir):
        return []
    dead_pids = {}
    for process in processes:
        try:
            if not process.is_alive():
                pid = int(getattr(process, "pid", 0) or 0)
                if pid > 0:
                    dead_pids[pid] = process
        except (TypeError, ValueError, OSError):
            continue
    if not dead_pids:
        return []

    try:
        from gta1.worker_helpers import _write_unresolved_cleanup_marker
    except Exception as exc:
        return [f"ownership_snapshot_helper_unavailable:{exc}"]

    failures = []
    for snapshot_path in sorted(Path(run_dir).glob("worker_*_gt_ownership.json")):
        try:
            payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("snapshot payload is not an object")
            worker_pid = int(payload.get("worker_pid", 0) or 0)
            if worker_pid not in dead_pids:
                continue
            ownership = payload.get("ownership")
            if not isinstance(ownership, dict):
                raise ValueError("snapshot has no ownership payload")
            if int(ownership.get("worker_pid", 0) or 0) != worker_pid:
                raise ValueError("snapshot ownership worker_pid does not match")
            worker_index = int(payload.get("worker_index"))
            task_marker_path = Path(run_dir) / f"worker_{worker_index}_task.json"
            task_marker = json.loads(task_marker_path.read_text(encoding="utf-8"))
            if not isinstance(task_marker, dict):
                raise ValueError("current-task marker is not an object")
            if int(task_marker.get("pid", 0) or 0) != worker_pid:
                raise ValueError("current-task marker pid does not match")
            if task_marker.get("task_type") != payload.get(
                "task_type"
            ) or task_marker.get("task_id") != payload.get("task_id"):
                raise ValueError("current-task marker task does not match")
            context = (
                "dead GT-Rollout worker "
                f"{payload.get('task_type', '?')}/{payload.get('task_id', '?')}"
            )
            if not _write_unresolved_cleanup_marker(
                run_dir,
                worker_index,
                context,
                RuntimeError("worker exited before cleanup completed"),
                logger,
                ownership=ownership,
            ):
                raise RuntimeError("could not write unresolved cleanup marker")
        except FileNotFoundError:
            continue
        except (OSError, TypeError, ValueError) as exc:
            failures.append(f"{snapshot_path.name}: {exc}")
    return failures


def _worker_exit_requires_fail(processes, shared_remaining, run_dir=None) -> bool:
    """Return true when a worker died before proving its claim was drained."""
    dead_pids = set()
    any_alive = False
    for process in processes:
        try:
            alive = process.is_alive()
        except Exception:
            return True
        if alive:
            any_alive = True
            continue
        try:
            pid = int(getattr(process, "pid", 0) or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid > 0:
            dead_pids.add(pid)
        exitcode = getattr(process, "exitcode", None)
        if exitcode != 0:
            return True
    # A clean exit means the worker found the queue empty and held no claim.
    # A task can return to the queue after that (a worker with no provider
    # slot or an unreachable host puts it back), so remaining > 0 is lost work only when no live worker is left to
    # drain it. Failing on it earlier SIGTERMed every live worker of the run.
    # Read the counter after the liveness scan: a value read first can predate
    # the last worker draining it and fail a run that finished cleanly.
    try:
        remaining = (
            int(shared_remaining.value) if shared_remaining is not None else None
        )
    except Exception:
        remaining = None
    if dead_pids and not any_alive and remaining is not None and remaining > 0:
        return True
    if dead_pids and run_dir and os.path.isdir(run_dir):
        for marker_path in Path(run_dir).glob("worker_*_task.json"):
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
                if int(marker.get("pid", 0) or 0) in dead_pids:
                    return True
            except (FileNotFoundError, OSError, TypeError, ValueError, AttributeError):
                # A marker that cannot be trusted is handled by the detailed
                # fail-closed report below once a worker exit is observed.
                continue
    return False


def _worker_cleanup_kill_deadline_seconds() -> float:
    """Return the parent deadline for a worker stuck in final cleanup."""
    raw = os.environ.get(
        "OSWORLD_WORKER_CLEANUP_DEADLINE_SECONDS",
        os.environ.get(
            "OSWORLD_WORKER_CLEANUP_GRACE_SECONDS",
            str(_WORKER_CLEANUP_KILL_DEADLINE_DEFAULT_SECONDS),
        ),
    )
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return _WORKER_CLEANUP_KILL_DEADLINE_DEFAULT_SECONDS


def _workers_stuck_in_cleanup(processes, run_dir, *, now=None) -> list:
    """Find live workers whose durable cleanup marker exceeded its deadline."""
    if not run_dir or not os.path.isdir(run_dir):
        return []
    deadline = _worker_cleanup_kill_deadline_seconds()
    if deadline <= 0:
        deadline = 0.0
    process_by_pid = {}
    for process in processes:
        try:
            if process.is_alive():
                pid = int(getattr(process, "pid", 0) or 0)
                if pid > 0:
                    process_by_pid[pid] = process
        except (TypeError, ValueError, OSError):
            continue
    if not process_by_pid:
        return []

    now = time.time() if now is None else now
    stuck = []
    for marker_path in Path(run_dir).glob("worker_*_cleanup_in_progress*.json"):
        try:
            payload = json.loads(marker_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                continue
            worker_pid = int(payload.get("worker_pid", 0) or 0)
            process = process_by_pid.get(worker_pid)
            if process is None:
                continue
            updated_at = payload.get("updated_at")
            try:
                updated_at = float(updated_at)
            except (TypeError, ValueError):
                updated_at = marker_path.stat().st_mtime
            if now - updated_at >= deadline:
                stuck.append(process)
        except (
            FileNotFoundError,
            OSError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ):
            continue
    return stuck


def _wait_for_workers(
    processes, max_runtime_seconds, start_time, args, shared_remaining=None
) -> None:
    """Wait for all workers to finish, with optional runtime limit."""
    try:
        status_interval = max(
            1, int(os.environ.get("WORKER_WAIT_STATUS_INTERVAL_SECONDS", "60"))
        )
    except ValueError:
        status_interval = 60
    last_status_log = 0.0
    while True:
        alive = [p for p in processes if p.is_alive()]
        run_dir = getattr(args, "run_dir", None)
        if _worker_exit_requires_fail(processes, shared_remaining, run_dir=run_dir):
            if alive:
                terminate_processes_with_grace(
                    alive,
                    reason="unexpected worker exit",
                    grace_seconds=0,
                )
            try:
                _raise_if_workers_left_work(
                    processes,
                    shared_remaining,
                    run_dir=run_dir,
                )
            except RuntimeError as exc:
                raise RuntimeError(
                    "Worker exited before proving its task claims were drained"
                ) from exc
            raise RuntimeError(
                "Worker exited before proving its task claims were drained"
            )
        stuck_cleanup = _workers_stuck_in_cleanup(
            processes,
            getattr(args, "run_dir", None),
        )
        if stuck_cleanup:
            logger.critical(
                "Worker cleanup exceeded its %.1fs deadline; force killing %d worker(s).",
                _worker_cleanup_kill_deadline_seconds(),
                len(stuck_cleanup),
            )
            terminate_processes_with_grace(
                stuck_cleanup,
                reason="worker cleanup deadline",
                grace_seconds=0,
            )
            try:
                _raise_if_workers_left_work(
                    processes,
                    shared_remaining,
                    run_dir=getattr(args, "run_dir", None),
                )
            except RuntimeError as exc:
                raise RuntimeError(
                    "Worker cleanup exceeded its deadline before proving ownership was drained"
                ) from exc
            raise RuntimeError(
                "Worker cleanup exceeded its deadline before proving ownership was drained"
            )
        if not alive:
            logger.info("All workers finished.")
            break

        now = time.time()
        if now - last_status_log >= status_interval:
            logger.info(
                "Waiting for %d worker(s): %s",
                len(alive),
                _format_worker_wait_status(alive, getattr(args, "run_dir", None)),
            )
            last_status_log = now

        if max_runtime_seconds is not None:
            elapsed = now - start_time
            if elapsed >= max_runtime_seconds:
                logger.warning(
                    "Runtime limit of %s hours reached. Terminating %d worker(s)...",
                    args.max_runtime_hours,
                    len(alive),
                )
                terminate_processes_with_grace(
                    alive,
                    reason="run runtime limit",
                )
                break

        time.sleep(PROCESS_CHECK_INTERVAL)


def _raise_if_workers_left_work(processes, shared_remaining, run_dir=None) -> None:
    """Fail closed when workers exit without proving the queue is drained."""
    worker_issues = []
    for process in processes:
        name = getattr(process, "name", "?")
        try:
            alive = process.is_alive()
        except Exception as e:
            worker_issues.append(f"{name}(alive=unknown:{e})")
        else:
            if alive:
                worker_issues.append(f"{name}(still alive)")

        exitcode = getattr(process, "exitcode", None)
        if exitcode != 0:
            worker_issues.append(f"{name}(exitcode={exitcode!r})")

    if shared_remaining is None:
        worker_issues.append("remaining=unavailable")
    else:
        try:
            remaining = int(shared_remaining.value)
        except Exception as e:
            worker_issues.append(f"remaining=unknown:{e}")
        else:
            if remaining != 0:
                worker_issues.append(f"remaining_tasks={remaining}")

    if run_dir:
        snapshot_failures = _materialize_gt_ownership_snapshots(processes, run_dir)
        worker_issues.extend(
            f"ownership_snapshot={failure}" for failure in snapshot_failures
        )
        try:
            from gta1.worker_helpers import reap_cleanup_markers

            session_id = (
                os.environ.get("OSWORLD_RUN_SESSION_ID") or ""
            ).strip() or None
            marker_result = reap_cleanup_markers(
                run_dir,
                logger=logger,
                context="worker supervision",
                session_id=session_id,
            )
            if marker_result.get("failed"):
                worker_issues.append(
                    "cleanup_reap_failed=" + ";".join(marker_result["failed"])
                )
                worker_issues.append(
                    "unresolved_cleanup_markers="
                    + ",".join(
                        failure.split(":", 1)[0] for failure in marker_result["failed"]
                    )
                )
            unresolved_markers = sorted(Path(run_dir).glob("worker_*_task.json"))
        except (OSError, ValueError) as exc:
            worker_issues.append(f"cleanup_markers=unknown:{exc}")
        else:
            if unresolved_markers:
                worker_issues.append(
                    "unresolved_cleanup_markers="
                    + ",".join(path.name for path in unresolved_markers)
                )

    if not worker_issues:
        return

    raise RuntimeError(
        "Worker supervision failed closed: "
        f"{'; '.join(worker_issues)}. "
        "The run will not report completion with unprocessed or unknown work."
    )


def _finalize_run(processes, args, run_instance_ids, shared_remaining=None) -> None:
    """Join workers, write instance IDs, run AWS cleanup."""
    join_error = None
    for p in processes:
        try:
            p.join(timeout=60)
        except Exception as e:
            join_error = join_error or e
            logger.error("Could not join worker %s: %s", getattr(p, "name", "?"), e)

        try:
            alive = p.is_alive()
        except Exception as e:
            join_error = join_error or e
            logger.error(
                "Could not determine whether worker %s is alive: %s",
                getattr(p, "name", "?"),
                e,
            )
            continue

        if alive:
            logger.warning(
                "Worker %s (pid=%s) didn't exit in 60s — requesting cleanup grace.",
                p.name,
                p.pid,
            )
            remaining = terminate_processes_with_grace(
                [p],
                reason="final worker supervision",
            )
            if remaining:
                join_error = join_error or RuntimeError(
                    f"worker {getattr(p, 'name', '?')} remains alive after cleanup grace"
                )
            try:
                p.join(timeout=10)
            except Exception as e:
                join_error = join_error or e
                logger.error("Could not rejoin worker %s: %s", p.name, e)

    _lifecycle.run_instance_ids_collected = list(run_instance_ids)
    supervision_error = join_error
    try:
        _raise_if_workers_left_work(
            processes,
            shared_remaining,
            run_dir=getattr(args, "run_dir", None),
        )
    except Exception as e:
        # Keep final instance/AWS cleanup below mandatory; report the
        # supervision failure only after ownership cleanup has been attempted.
        if supervision_error is None:
            supervision_error = e
        else:
            logger.error("Additional worker supervision failure: %s", e)
        logger.error("Worker supervision failed; continuing final cleanup: %s", e)

    if (
        _lifecycle.run_instance_ids_collected
        and args.provider_name == "aws"
        and not _skip_aws_termination(args.provider_name)
    ):
        instance_ids_file = os.path.join(args.run_dir, "instance_ids.txt")
        try:
            with open(instance_ids_file, "w", encoding="utf-8") as f:
                f.write("\n".join(_lifecycle.run_instance_ids_collected))
            logger.info(f"Wrote instance IDs to {instance_ids_file}")
        except Exception as e:
            logger.warning(f"Failed to write instance IDs file: {e}")

    logger.info("All processes finished.")
    aws_cleanup_error = None
    try:
        aws_cleanup(
            args.provider_name,
            args.region,
            _lifecycle.run_instance_ids_collected,
            "safety ",
        )
    except Exception as e:
        aws_cleanup_error = e
        logger.error("Final AWS cleanup failed: %s", e, exc_info=True)

    if supervision_error is not None:
        raise supervision_error
    if aws_cleanup_error is not None:
        raise aws_cleanup_error


def _build_worker_args_list(args, num_envs: int) -> list:
    """Build per-worker args with static provider assignment."""
    if not hasattr(args, "_worker_providers"):
        return [args] * num_envs
    result = []
    pin_parallel_provider = bool(
        getattr(args, "parallel_rollout", False)
        or getattr(args, "parallel_rollout_max_ram", False)
    )
    for i in range(num_envs):
        w_args = copy.copy(args)
        w_args.provider_name = args._worker_providers[i]
        if pin_parallel_provider:
            assigned_host = None
            worker_hosts = getattr(args, "_worker_singularity_hosts", None)
            if (
                w_args.provider_name == "singularity"
                and worker_hosts is not None
                and i < len(worker_hosts)
            ):
                assigned_host = worker_hosts[i]
            pinned_config = provider_config_for_assignment(
                list(getattr(args, "_provider_pool_config", []) or []),
                w_args.provider_name,
                assigned_host,
            )
            if not pinned_config:
                raise RuntimeError(
                    "Parallel-rollout worker has no matching provider-pool entry: "
                    f"worker={i} provider={w_args.provider_name!r} "
                    f"host={assigned_host!r}"
                )
            w_args._provider_pool_config = pinned_config
        result.append(w_args)
    return result


def _spawn_workers(
    processes,
    worker_args_list,
    num_envs,
    task_queue,
    shared_scores,
    run_instance_ids,
    task_runner,
    shared_remaining,
    shared_remaining_lock,
    shared_max_active_workers,
    stagger_sec,
) -> None:
    """Create and start all worker processes."""
    for i in range(num_envs):
        args_tuple = _build_worker_args(
            task_queue,
            worker_args_list[i],
            shared_scores,
            i,
            num_envs,
            run_instance_ids,
            task_runner,
            shared_remaining,
            shared_remaining_lock,
            0,
            shared_max_active_workers,
        )
        p = _start_worker(task_runner, args_tuple, f"EnvProcess-{i + 1}")
        processes.append(p)
        if stagger_sec > 0 and i < num_envs - 1:
            logger.info(f"Staggering next worker by {stagger_sec}s")
            time.sleep(stagger_sec)


def _prepare_evaluation(args, test_all_meta):
    """Resolve tasks and runtime settings before creating manager state."""
    start_time = time.time()
    if args.num_envs == 1:
        args.max_runtime_hours = 4
    max_runtime_seconds = None
    if args.max_runtime_hours is not None:
        max_runtime_seconds = args.max_runtime_hours * 3600
        logger.info(
            f"Runtime limit: {args.max_runtime_hours}h ({max_runtime_seconds:.0f}s)"
        )

    all_tasks = _prepare_tasks(args, test_all_meta)
    num_envs = args.num_envs
    if len(all_tasks) < num_envs:
        logger.info(
            "Capping num_envs %d -> %d (only %d tasks to run).",
            num_envs,
            len(all_tasks),
            len(all_tasks),
        )
        num_envs = len(all_tasks)

    is_resume = bool(getattr(args, "resume", None) and (args.resume or "").strip())
    initial_max_active_workers = num_envs
    if is_resume:
        initial_max_active_workers = _reset_resume_autoscaler_state(
            getattr(args, "run_dir", None),
            num_envs,
            has_backlog=bool(all_tasks),
            preserve_learned_limit=(
                bool(all_tasks) and _should_start_vllm_autoscaler(args)
            ),
        )
    return (
        all_tasks,
        num_envs,
        initial_max_active_workers,
        max_runtime_seconds,
        start_time,
    )


def _run_managed_evaluation(
    args,
    all_tasks,
    num_envs,
    initial_max_active_workers,
    max_runtime_seconds,
    start_time,
    task_runner,
    worker_args_list,
    stagger_sec,
    host_pressure,
):
    """Run workers under one Manager lifetime and return collected scores."""
    with Manager() as manager:
        shared_scores = manager.list()
        task_queue = manager.Queue()
        run_instance_ids = manager.list()
        for item in all_tasks:
            task_queue.put(item)

        # Every task runner must publish claim accounting. A runner without a
        # counter can exit cleanly while its queue still contains work, so
        # supervision rejects missing accounting rather than reporting success.
        shared_remaining = manager.Value("i", len(all_tasks))
        shared_remaining_lock = manager.Lock()
        shared_max_active_workers = manager.Value("i", initial_max_active_workers)
        run_dir = args.run_dir

        _lifecycle.processes = []
        processes = _lifecycle.processes
        _spawn_workers(
            processes,
            worker_args_list,
            num_envs,
            task_queue,
            shared_scores,
            run_instance_ids,
            task_runner,
            shared_remaining,
            shared_remaining_lock,
            shared_max_active_workers,
            stagger_sec,
        )
        _start_autoscaler_thread(
            args,
            num_envs,
            run_dir,
            shared_max_active_workers,
            shared_remaining,
        )

        # Start host-pressure sampling only after all worker processes have
        # been forked. Forking with active logger threads can deadlock children
        # on their first log write if a buffered stream lock is inherited as held.
        if host_pressure is not None:
            try:
                host_pressure.start()
            except Exception as e:
                logger.warning("[host-pressure] failed to start: %s", e)

        try:
            _wait_for_workers(
                processes,
                max_runtime_seconds,
                start_time,
                args,
                shared_remaining=shared_remaining,
            )
            _finalize_run(
                processes,
                args,
                run_instance_ids,
                shared_remaining=shared_remaining,
            )
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt. Initiating graceful shutdown...")
            raise
        except Exception as e:
            logger.error("Unexpected error: %s", e, exc_info=True)
            terminate_processes_on_error(processes)
            raise
        finally:
            if host_pressure is not None:
                try:
                    host_pressure.stop()
                except Exception:
                    pass

        return list(shared_scores)


def run_evaluation(args, test_all_meta, host_pressure=None) -> None:
    """Filter tasks, spawn worker processes, and supervise them."""
    args_for_log = {k: v for k, v in vars(args).items() if k != "tutorial_lookup"}
    for key in ("vllm_planner_api_key", "vllm_judge_api_key"):
        if args_for_log.get(key) not in (None, "", "EMPTY", "dummy-key", "dummy"):
            args_for_log[key] = "<redacted>"
    logger.info("Args: %s", args_for_log)
    _validate_vllm_urls_before_vm(args, logger)

    (
        all_tasks,
        num_envs,
        initial_max_active_workers,
        max_runtime_seconds,
        start_time,
    ) = _prepare_evaluation(args, test_all_meta)

    if not all_tasks:
        logger.info(
            "No tasks to run. All tasks already completed or were filtered out."
        )
        logger.info("Average score: 0")
        return

    _load_worker_modules()
    task_runner = run_env_tasks_qwen
    stagger_sec = _resolve_stagger_seconds(args, num_envs)
    worker_args_list = _build_worker_args_list(args, num_envs)

    scores = _run_managed_evaluation(
        args,
        all_tasks,
        num_envs,
        initial_max_active_workers,
        max_runtime_seconds,
        start_time,
        task_runner,
        worker_args_list,
        stagger_sec,
        host_pressure,
    )
    logger.info(f"Average score: {sum(scores) / len(scores) if scores else 0}")


if __name__ == "__main__":
    os.environ["TOKENIZERS_PARALLELISM"] = "false"

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    args = None
    run_dir = None
    path_to_args = None
    _session_start = None
    resume_lock = None

    try:
        args = config()

        run_name = resolve_run_name(args, datetime_str)
        os.environ["OSWORLD_RUN_ID"] = run_name
        capture_server_info(args)

        run_dir, path_to_args = setup_run_dir(args, run_name)
        validate_resume_flags_match_prior_run(args, run_dir)
        resume_lock = acquire_resume_lock_if_needed(args, run_dir)
        # Publish cleanup state only after this process owns the run. Otherwise,
        # a rejected duplicate resume could delete the live owner's task markers.
        _lifecycle.current_run_dir = run_dir

        materialize_policy_overwrite_resume_links(args, run_dir)
        save_run_identity_files(args, path_to_args, run_dir)
        copy_vllm_logs(args, run_dir)

        clear_worker_task_files(run_dir)
        write_run_start_timestamp(args, run_dir)
        _session_start = record_session_start(run_dir)

        from eval_harness.benchmarks import get_benchmark

        # For ScienceBoard, --test_all_meta_path is the tasks dir, not a JSON split.
        full_test_all_meta = get_benchmark(getattr(args, "dataset", None)).list_tasks(
            args.test_all_meta_path
        )
        if not full_test_all_meta:
            raise ValueError(f"No tasks found under {args.test_all_meta_path!r}")
        test_all_meta = full_test_all_meta

        if args.domain != "all":
            test_all_meta = {args.domain: test_all_meta[args.domain]}

        combined_model_name = _get_combined_model_name(args)

        tasks_to_run = resolve_tasks_to_run(
            args,
            full_test_all_meta,
            test_all_meta,
            run_dir,
            run_name,
            combined_model_name,
            logger,
        )

        get_result(
            args.action_space,
            combined_model_name,
            args.observation_type,
            args.result_dir,
            run_name,
            test_all_meta,
        )

        tasks_to_run = setup_tutorial_lookup(args, tasks_to_run)

        # Prepare per-host pressure logger (samples slurm cgroup memory + qemu
        # rss/cpu/io every 30s into ${run_dir}/host_pressure_<host>.jsonl and
        # emits heartbeat lines into the run logger). Start it only after worker
        # processes are spawned to avoid fork-with-threads logging deadlocks.
        host_pressure = None
        try:
            from scripts.python.host_pressure_logger import HostPressureLogger

            _hosts: list[str] = []
            for entry in getattr(args, "_provider_pool_config", []) or []:
                h = entry.get("host") if isinstance(entry, dict) else None
                if h:
                    _hosts.append(h)
            if not _hosts:
                _hosts = list(getattr(args, "_provider_worker_counts", {}).keys())
            if _hosts:
                host_pressure = HostPressureLogger(
                    hosts=_hosts,
                    run_dir=run_dir,
                    interval_s=30,
                )
        except Exception as _e:
            logger.warning("[host-pressure] failed to start: %s", _e)

        run_evaluation(args, tasks_to_run, host_pressure=host_pressure)

        # --- Auto-retry ERROR tasks once ---------------------------------
        # After the main run completes, find tasks that ended with ERROR
        # (InstanceFailedError, screenshot timeout, etc.) and re-run them.
        # This gives transient failures a second chance without manual
        # --resume intervention.
        retry_errors = getattr(args, "retry_errors", True)
        if retry_errors and run_dir:
            error_tasks = _collect_error_tasks(run_dir, tasks_to_run)
            if error_tasks:
                retry_args = _build_auto_retry_args(args, len(error_tasks))
                retry_is_local = _retry_uses_local_singularity(retry_args)
                retry_target = (
                    "local Singularity"
                    if retry_is_local
                    else ", ".join(_retry_host_pressure_hosts(retry_args))
                )
                logger.info(
                    "Auto-retry: %d ERROR task(s) found, re-running once on %s "
                    "(workers=%d).",
                    len(error_tasks),
                    retry_target,
                    retry_args.num_envs,
                )
                if retry_is_local:
                    local_kvm_ok, local_kvm_detail = _local_singularity_kvm_status()
                else:
                    local_kvm_ok, local_kvm_detail = True, ""
                if not local_kvm_ok:
                    logger.error(
                        "Auto-retry: local Singularity unavailable (%s); "
                        "leaving ERROR task artifacts unchanged.",
                        local_kvm_detail,
                    )
                else:
                    if getattr(args, "resume_fail", False):
                        logger.info(
                            "Auto-retry: --resume_fail is active; preserving existing "
                            "task trajectory artifacts before retry."
                        )
                    else:
                        _clear_auto_retry_task_artifacts(run_dir, error_tasks)

                    retry_host_pressure = None
                    try:
                        from scripts.python.host_pressure_logger import (
                            HostPressureLogger,
                        )

                        retry_host_pressure = HostPressureLogger(
                            hosts=_retry_host_pressure_hosts(retry_args),
                            run_dir=run_dir,
                            interval_s=30,
                        )
                    except Exception as _e:
                        logger.warning(
                            "[host-pressure] failed to create retry logger: %s",
                            _e,
                        )
                    run_evaluation(
                        retry_args,
                        error_tasks,
                        host_pressure=retry_host_pressure,
                    )
                    logger.info("Auto-retry: finished re-running ERROR tasks.")
            else:
                logger.info("Auto-retry: no ERROR tasks to retry.")

    except KeyboardInterrupt:
        logger.info("Main process received KeyboardInterrupt.")
        # A run-level interrupt is never a successful completion. The finally
        # block still performs marker/reaper/AWS cleanup, but preserve a
        # nonzero status even when the signal arrived outside the installed
        # handler (for example while joining a worker).
        raise SystemExit(128 + signal.SIGINT)

    except ResumeActiveLockError as e:
        logger.error("Resume ownership conflict: %s", e)
        raise SystemExit(1) from e

    except Exception as e:
        logger.error("Unexpected error in main process: %s", e, exc_info=True)
        try:
            signal_handler(signal.SIGTERM, None)
        except SystemExit as exc:
            if exc.code in (0, None):
                raise SystemExit(1) from e
            raise
        raise

    finally:
        # Snapshot vLLM engine stats so the monitor can display them for old runs.
        if args is not None and run_dir is not None:
            try:
                _snapshot = _snapshot_vllm_engine_stats(args, run_dir)
                if _snapshot:
                    logger.info(
                        "Saved vLLM engine stats snapshot to %s/vllm_stats.json (%d services)",
                        run_dir,
                        len(_snapshot),
                    )
            except Exception as e:
                logger.warning("Could not save vLLM stats snapshot: %s", e)

        if (
            args is not None
            and run_dir is not None
            and path_to_args is not None
            and _session_start is not None
        ):
            try:
                final_cleanup(args, run_dir, path_to_args, _session_start)
            finally:
                release_resume_lock(resume_lock)
        else:
            release_resume_lock(resume_lock)
