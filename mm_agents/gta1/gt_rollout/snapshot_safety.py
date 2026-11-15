"""Reject VM snapshots while non-rewindable guest transactions are active."""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass
from typing import Optional


logger = logging.getLogger("desktopenv.agent")

_SNAP_CHANGES_COMMAND = (
    "if ! command -v snap >/dev/null 2>&1; then exit 0; fi; "
    "LC_ALL=C timeout -k 1s 2s snap changes --abs-time 2>/dev/null"
)
_TERMINAL_SNAP_STATUSES = {"done", "error", "undone"}
_SNAP_ACTIVITY_REASON_PREFIX = "external_async_activity:snap:"
_SNAPSHOT_SAFETY_WAIT_S_ENV = "GT_ROLLOUT_SNAPSHOT_SAFETY_WAIT_S"
_SNAPSHOT_SAFETY_RETRY_S_ENV = "GT_ROLLOUT_SNAPSHOT_SAFETY_RETRY_S"


@dataclass(frozen=True)
class SnapshotSafetyResult:
    safe: bool
    reason: Optional[str] = None
    detail: str = ""
    probe_s: float = 0.0


class SnapshotUnsafeError(RuntimeError):
    """Raised when savevm/loadvm would cross non-rewindable external state."""

    def __init__(self, reason: str):
        super().__init__(f"GT-Rollout snapshot unsafe: {reason}")
        self.reason = reason


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _snapshot_safety_wait_params() -> tuple[float, float]:
    wait_s = _env_float(_SNAPSHOT_SAFETY_WAIT_S_ENV, 60.0)
    if not math.isfinite(wait_s):
        wait_s = 60.0
    wait_s = max(0.0, wait_s)

    retry_s = _env_float(_SNAPSHOT_SAFETY_RETRY_S_ENV, 1.0)
    if not math.isfinite(retry_s):
        retry_s = 1.0
    retry_s = max(0.05, retry_s)
    return wait_s, retry_s


def snapshot_safety_enabled() -> bool:
    return _env_flag("GT_ROLLOUT_SNAPSHOT_SAFETY", True)


def parse_active_snap_changes(output: str) -> list[tuple[str, str, str]]:
    """Return ``(change_id, status, summary)`` for non-terminal snap changes."""
    active: list[tuple[str, str, str]] = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("no changes found"):
            continue
        fields = line.split(None, 4)
        if len(fields) < 2 or fields[0].lower() == "id":
            continue
        change_id, status = fields[0], fields[1]
        if not change_id.isdigit():
            continue
        if status.lower() in _TERMINAL_SNAP_STATUSES:
            continue
        summary = fields[4] if len(fields) >= 5 else ""
        active.append((change_id, status, summary))
    return active


def reset_snapshot_safety_state(agent) -> None:
    """Clear per-step probe cache and telemetry."""
    agent._snapshot_unsafe_reason = None
    agent._snapshot_safety_probe_s = 0.0
    agent._snapshot_safety_last_probe = None


def _probe_failure(reason: str, *, detail: str, probe_s: float) -> SnapshotSafetyResult:
    fail_closed = _env_flag("GT_ROLLOUT_SNAPSHOT_SAFETY_FAIL_CLOSED", True)
    return SnapshotSafetyResult(
        safe=not fail_closed,
        reason=reason if fail_closed else None,
        detail=detail,
        probe_s=probe_s,
    )


def _record_probe_result(agent, result: SnapshotSafetyResult) -> SnapshotSafetyResult:
    agent._snapshot_safety_last_probe = (time.monotonic(), result)
    agent._snapshot_safety_probe_s = float(
        getattr(agent, "_snapshot_safety_probe_s", 0.0) or 0.0
    ) + float(result.probe_s or 0.0)
    if not result.safe and result.reason:
        agent._snapshot_unsafe_reason = result.reason
        logger.info(
            "GT-Rollout snapshot unsafe: %s detail=%r probe=%.3fs",
            result.reason,
            result.detail,
            result.probe_s,
        )
    else:
        logger.debug("GT-Rollout snapshot safety probe: safe in %.3fs", result.probe_s)
    return result


def probe_snapshot_safety(
    agent,
    *,
    force: bool = False,
    deadline: Optional[float] = None,
) -> SnapshotSafetyResult:
    """Probe active Snap transactions through the existing guest controller.

    Results are cached briefly so ``predict()`` and immediate async-savevm
    admission normally pay for one guest command. Lifecycle code forces checks
    immediately around snapshot creation and before snapshot consumption.
    When ``deadline`` is supplied, the remaining monotonic budget is passed to
    the guest controller as its timeout; a probe that overruns that budget is
    fail-closed.
    """
    if not snapshot_safety_enabled():
        return SnapshotSafetyResult(safe=True)

    now = time.monotonic()
    if deadline is not None and (
        not math.isfinite(deadline) or now > deadline
    ):
        return _record_probe_result(
            agent,
            _probe_failure(
                "snapshot_safety_probe_failed:deadline_exceeded",
                detail="snapshot safety probe deadline elapsed before dispatch",
                probe_s=0.0,
            ),
        )
    cached = getattr(agent, "_snapshot_safety_last_probe", None)
    cache_s = max(0.0, _env_float("GT_ROLLOUT_SNAPSHOT_SAFETY_CACHE_S", 0.5))
    if (
        not force
        and isinstance(cached, tuple)
        and len(cached) == 2
        and now - float(cached[0]) <= cache_s
        and isinstance(cached[1], SnapshotSafetyResult)
    ):
        return cached[1]

    started = time.monotonic()
    controller = getattr(agent, "_controller", None)
    execute = getattr(controller, "execute_command", None)
    if not callable(execute):
        elapsed = time.monotonic() - started
        result = _probe_failure(
            "snapshot_safety_probe_failed:no_guest_controller",
            detail="guest controller has no execute_command",
            probe_s=elapsed,
        )
    else:
        timeout_s = _env_float("GT_ROLLOUT_SNAPSHOT_SAFETY_TIMEOUT_S", 3.0)
        if not math.isfinite(timeout_s):
            timeout_s = 3.0
        timeout_s = max(0.1, timeout_s)
        if deadline is not None:
            remaining_s = deadline - time.monotonic()
            if remaining_s < 0:
                return _record_probe_result(
                    agent,
                    _probe_failure(
                        "snapshot_safety_probe_failed:deadline_exceeded",
                        detail="snapshot safety probe deadline elapsed before dispatch",
                        probe_s=0.0,
                    ),
                )
            # Permit a final probe exactly at the deadline; if the controller
            # runs past it, the post-probe check below fails closed.
            timeout_s = min(timeout_s, max(0.1, remaining_s))
        try:
            payload = execute(
                _SNAP_CHANGES_COMMAND,
                shell=True,
                timeout_s=timeout_s,
            )
            elapsed = time.monotonic() - started
            if not isinstance(payload, dict):
                result = _probe_failure(
                    "snapshot_safety_probe_failed:invalid_response",
                    detail=repr(payload)[:300],
                    probe_s=elapsed,
                )
            else:
                returncode = payload.get("returncode", payload.get("return_code"))
                output = str(payload.get("output") or "")
                error = str(payload.get("error") or payload.get("message") or "")
                if returncode != 0:
                    result = _probe_failure(
                        f"snapshot_safety_probe_failed:rc={returncode!r}",
                        detail=error[-300:] or output[-300:],
                        probe_s=elapsed,
                    )
                else:
                    active = parse_active_snap_changes(output)
                    if active:
                        change_id, status, summary = active[0]
                        result = SnapshotSafetyResult(
                            safe=False,
                            reason=(
                                "external_async_activity:snap:"
                                f"{change_id}:{status.lower()}"
                            ),
                            detail=summary[:300],
                            probe_s=elapsed,
                        )
                    else:
                        result = SnapshotSafetyResult(
                            safe=True,
                            detail="snap changes quiescent",
                            probe_s=elapsed,
                        )
        except Exception as exc:
            elapsed = time.monotonic() - started
            result = _probe_failure(
                "snapshot_safety_probe_failed:exception",
                detail=str(exc)[:300],
                probe_s=elapsed,
            )

    if deadline is not None and time.monotonic() > deadline:
        result = _probe_failure(
            "snapshot_safety_probe_failed:deadline_exceeded",
            detail="snapshot safety probe exceeded its monotonic deadline",
            probe_s=result.probe_s,
        )
    return _record_probe_result(agent, result)


def require_snapshot_safe(agent, *, force: bool = False) -> SnapshotSafetyResult:
    """Require a safe snapshot point, waiting only for active Snap changes.

    Guest-controller failures remain fail-closed and are never retried here.
    Active Snap changes are transient guest activity, so force fresh probes
    until the bounded monotonic wait expires.
    """
    result = probe_snapshot_safety(agent, force=force)
    if result.safe:
        agent._snapshot_unsafe_reason = None
        return result

    reason = result.reason or "unknown"
    if not reason.startswith(_SNAP_ACTIVITY_REASON_PREFIX):
        raise SnapshotUnsafeError(reason)

    wait_s, retry_s = _snapshot_safety_wait_params()
    deadline = time.monotonic() + wait_s
    while True:
        remaining_s = deadline - time.monotonic()
        if remaining_s <= 0:
            raise SnapshotUnsafeError(reason)
        time.sleep(min(retry_s, remaining_s))

        result = probe_snapshot_safety(agent, force=True, deadline=deadline)
        if result.safe:
            agent._snapshot_unsafe_reason = None
            return result

        reason = result.reason or "unknown"
        if not reason.startswith(_SNAP_ACTIVITY_REASON_PREFIX):
            raise SnapshotUnsafeError(reason)
