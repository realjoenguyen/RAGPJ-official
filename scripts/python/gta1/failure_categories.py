"""Structured task failure categories for runner retry and monitor sidecars."""

from __future__ import annotations

import json
import os
import re
import time
from multiprocessing import current_process
from pathlib import Path
from typing import Any


TASK_FAILURE_FILENAME = "task_failure.json"

# Match "2fa" only as a standalone token, never as a substring of a hex id.
# Failure messages embed the example UUID (e.g. ...-2fa699f9f197); a bare
# `"2fa" in combined` substring test misclassifies any task whose UUID happens
# to contain those hex chars as human_required/non-retryable, silently dropping
# it from the end-of-run auto-retry pass.
_TWO_FACTOR_RE = re.compile(r"\b2fa\b")


def classify_failure(message: str, error_type: str = "") -> tuple[str, bool]:
    """Return (category, retryable) for a task or VM failure."""
    combined = f"{error_type} {message}".lower()

    if "state1 mismatch" in combined or "gtstate1mismatch" in combined:
        return "state1_mismatch", False
    if "call_human" in combined or (
        _TWO_FACTOR_RE.search(combined)
        or ("google" in combined and "login" in combined)
    ):
        return "human_required", False
    if "reuseactionsexhausted" in combined or "reuse-only" in combined:
        return "reuse_exhausted", False
    if "policycandidatebatchexhausted" in combined:
        return "policy_exhausted", False

    if "vllmunavailable" in combined or "vllm backend unavailable" in combined:
        return "vllm_unavailable", True
    if (
        "not enough ram" in combined
        or "launch pressure" in combined
        or "singularitylaunchpressureerror" in combined
    ):
        return "host_pressure", True
    if (
        "remotehostunavailable" in combined
        or "ssh probe failed" in combined
        or "no route to host" in combined
    ):
        return "host_unavailable", True
    if (
        "vm failed to become ready" in combined
        or "before becoming ready" in combined
        or "no host port mapping found" in combined
        or "startup failed" in combined
    ):
        return "vm_startup", True
    if (
        "vm connection check failed" in combined
        or "failed to get screenshot after" in combined
        or "screenshot is none or not bytes" in combined
        or "vm unreachable" in combined
        or "connection refused" in combined
        or "connect econnrefused" in combined
    ):
        return "vm_unreachable", True
    if "received signal 15" in combined or "timed out after" in combined:
        return "worker_interrupted", True

    return "task_error", True


def build_task_failure_payload(
    *,
    domain: str,
    example_id: str,
    message: str,
    error_type: str = "",
    phase: str = "",
    provider: str = "",
    worker_index: int | None = None,
) -> dict[str, Any]:
    category, retryable = classify_failure(message, error_type=error_type)
    payload: dict[str, Any] = {
        "schema_version": 1,
        "category": category,
        "retryable": retryable,
        "error_type": error_type,
        "message": message,
        "domain": domain,
        "task_id": example_id,
        "phase": phase,
        "provider": provider,
        "pid": os.getpid(),
        "process_name": current_process().name,
        "created_at": time.time(),
    }
    if worker_index is not None:
        payload["worker_index"] = worker_index
    return payload


def write_task_failure(example_result_dir: str, payload: dict[str, Any]) -> None:
    if not example_result_dir:
        return
    try:
        os.makedirs(example_result_dir, exist_ok=True)
        path = os.path.join(example_result_dir, TASK_FAILURE_FILENAME)
        tmp_path = f"{path}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
    except OSError:
        return


def read_task_failure(task_dir: str | Path) -> dict[str, Any] | None:
    path = Path(task_dir) / TASK_FAILURE_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None
