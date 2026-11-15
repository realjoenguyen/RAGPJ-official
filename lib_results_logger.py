#!/usr/bin/env python3
"""
Thread-safe results logging for OSWorld evaluations.
Appends task completion results to a per-run JSONL file in real-time.
"""

import json
import os
import time
from pathlib import Path
from typing import Dict, Any, Optional


def extract_domain_from_path(result_path: str) -> str:
    """
    Extract domain/application from result directory path.
    Expected structure: results/{action_space}/{observation_type}/{model}/{domain}/{task_id}/
    """
    path_parts = Path(result_path).parts
    if len(path_parts) >= 2:
        return path_parts[-2]  # Second to last part should be domain
    return "unknown"


def append_task_result(
    task_id: str,
    domain: str,
    score: float,
    result_dir: str,
    args: Any,
    error_message: Optional[str] = None,
) -> None:
    """
    Append a task result to run_dir/summary/results.jsonl.

    The previous implementation used a global results.json protected by an
    exclusive lock, then parsed and rewrote the full JSON array for every task.
    In large parallel runs that made result bookkeeping a serial bottleneck.

    Args:
        task_id: UUID of the task
        domain: Application domain (chrome, vlc, etc.)
        score: Task score (0.0 or 1.0)
        result_dir: Full path to the task result directory
        args: Command line arguments object
        error_message: Error message if task failed
    """
    # Create result entry
    if error_message:
        status = "error"
    elif score > 0:
        status = "passed"
    else:
        status = "failed"

    result_entry = {
        "application": domain,
        "task_id": task_id,
        "status": status,
        "score": score,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    if error_message:
        result_entry["err_message"] = error_message

    # Prefer the concrete run directory when available. Fall back to inferring
    # it from .../<run>/<domain>/<task_id>/, then finally to args.result_dir.
    run_dir_arg = getattr(args, "run_dir", None)
    if run_dir_arg:
        summary_dir = Path(run_dir_arg) / "summary"
    else:
        result_path = Path(result_dir)
        if len(result_path.parts) >= 3:
            summary_dir = result_path.parent.parent / "summary"
        else:
            summary_dir = Path(args.result_dir) / "summary"
    results_file = summary_dir / "results.jsonl"

    # Ensure summary directory exists
    summary_dir.mkdir(parents=True, exist_ok=True)

    # Append-only JSONL: one short write per task, no global JSON rewrite.
    try:
        line = (json.dumps(result_entry, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(results_file, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)

        print(
            f"📝 Logged result: {domain}/{task_id} -> {result_entry['status']} (score: {score})"
        )

    except Exception as e:
        # Don't let logging errors break the main evaluation
        print(f"⚠️  Failed to log result for {task_id}: {e}")


def log_task_completion(
    example: Dict, result: float, result_dir: str, args: Any
) -> None:
    """
    Convenience wrapper for logging successful task completion.

    Args:
        example: Task configuration dictionary
        result: Task score
        result_dir: Path to task result directory
        args: Command line arguments
    """
    task_id = example.get("id", "unknown")
    domain = extract_domain_from_path(result_dir)
    append_task_result(task_id, domain, result, result_dir, args)


def log_task_error(example: Dict, error_msg: str, result_dir: str, args: Any) -> None:
    """
    Convenience wrapper for logging task errors.

    Args:
        example: Task configuration dictionary
        error_msg: Error message
        result_dir: Path to task result directory
        args: Command line arguments
    """
    task_id = example.get("id", "unknown")
    domain = extract_domain_from_path(result_dir)
    append_task_result(task_id, domain, 0.0, result_dir, args, error_msg)
