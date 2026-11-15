"""Adaptive settle helpers for rollout VMs."""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, Dict, Optional, Tuple

import requests

from desktop_env.controllers.libreoffice_loading import (
    build_libreoffice_loading_check,
)
from desktop_env.controllers.settle import adaptive_settle
from desktop_env.controllers.terminal_loading import (
    build_terminal_command_loading_check,
)
from mm_agents.gta1.gt_rollout.state_checks import (
    _STATE0_STRICT_DHASH_TOLERANCE,
    _perceptual_distance,
)

logger = logging.getLogger("desktopenv.agent")
_STATE0_SETTLE_FALSE_VALUES = {"0", "false", "no", "off"}


def _state0_settle_enabled() -> bool:
    return (
        os.environ.get("GT_ROLLOUT_STATE0_SETTLE", "1").strip().lower()
        not in _STATE0_SETTLE_FALSE_VALUES
    )


class RolloutHTTPController:
    """Controller adapter exposing the methods adaptive_settle needs.

    Cold and warm parallel rollout VMs are not full DesktopEnv controllers.
    When a QMP screenshot getter is available, the shared settle code uses it
    before falling back to the guest Flask HTTP server.
    """

    def __init__(
        self,
        base_url: str,
        screenshot_getter: Optional[Callable[[], Optional[bytes]]] = None,
        *,
        strict_screenshot_getter: bool = False,
    ) -> None:
        self.http_server = base_url.rstrip("/")
        self._http = requests.Session()
        self._screenshot_getter = screenshot_getter
        self._strict_screenshot_getter = strict_screenshot_getter

    def _qemu_screenshot_requested(self) -> bool:
        return self._screenshot_getter is not None

    def _get_qemu_screenshot_once(self) -> Optional[bytes]:
        if self._screenshot_getter is None:
            return None
        return self._screenshot_getter()

    def _qemu_screenshot_strict_active(self) -> bool:
        return self._strict_screenshot_getter and self._screenshot_getter is not None

    def execute_command(
        self,
        command: Any,
        *,
        shell: bool = False,
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        resp = self._http.post(
            f"{self.http_server}/execute",
            json={
                "command": command,
                "shell": shell,
                "timeout": float(timeout_s or 5.0),
            },
            timeout=(2, float(timeout_s or 5.0)),
            headers={"Connection": "close"},
        )
        resp.raise_for_status()
        return resp.json()

    def get_active_window_name(self) -> str:
        result = self.execute_command(
            [
                "bash",
                "-lc",
                "DISPLAY=:0 timeout 1 xdotool getactivewindow getwindowname",
            ],
            timeout_s=2.0,
        )
        if result.get("returncode") not in (None, 0):
            return ""
        return str(result.get("output") or "").strip()

    def close(self) -> None:
        self._http.close()

    def get_screenshot(self) -> bytes:
        resp = self._http.get(
            f"{self.http_server}/screenshot",
            timeout=(2, 10),
            headers={"Connection": "close"},
        )
        resp.raise_for_status()
        return resp.content

    def get_screenshot_fast(self, quality: int = 40) -> bytes:
        resp = self._http.get(
            f"{self.http_server}/screenshot?fast=1&quality={quality}",
            timeout=(2, 5),
            headers={"Connection": "close"},
        )
        resp.raise_for_status()
        return resp.content


def capture_stable_state0(
    screenshot_getter: Callable[[], Optional[bytes]],
    *,
    timing: Optional[dict] = None,
    initial_frame: Optional[bytes] = None,
) -> Optional[bytes]:
    """Capture parallel pre-action State 0 via the shared adaptive settle loop."""
    if timing is not None:
        timing["state0_settle_s"] = 0.0

    frame = initial_frame if initial_frame is not None else screenshot_getter()
    if frame is None or not _state0_settle_enabled():
        return frame

    controller = RolloutHTTPController(
        "",
        screenshot_getter=screenshot_getter,
        strict_screenshot_getter=True,
    )
    # Seed the fallback with the readiness capture. The shared visual loop
    # replaces this attribute after every successful adaptive poll.
    controller._last_qemu_settle_screenshot = frame

    started = time.monotonic()
    try:
        elapsed_s, checks = adaptive_settle(
            controller,
            loading_check=None,
            extended_max_s=None,
            is_app_launch=False,
        )
        if timing is not None:
            timing["state0_settle_s"] = max(0.0, float(elapsed_s))
        logger.info(
            "Parallel State0 adaptive settle: elapsed=%.2fs checks=%d",
            elapsed_s,
            checks,
        )
    except Exception as exc:
        if timing is not None:
            timing["state0_settle_s"] = time.monotonic() - started
        logger.warning(
            "Parallel State0 adaptive settle failed; using latest frame: %s",
            exc,
        )

    settled_frame = getattr(controller, "_last_qemu_settle_screenshot", None)
    return settled_frame if settled_frame is not None else frame


def refresh_prepared_state0(
    prepared_frame: Optional[bytes],
    screenshot_getter: Callable[[], Optional[bytes]],
    *,
    timing: Dict[str, Any],
) -> Optional[bytes]:
    """Validate a background State0 at action time; restabilize only on drift."""
    started = time.monotonic()
    try:
        fresh_frame = screenshot_getter()
    except Exception as exc:
        logger.warning("Prepared State0 freshness screenshot failed: %s", exc)
        fresh_frame = None

    distance = (
        _perceptual_distance(prepared_frame, fresh_frame)
        if prepared_frame is not None and fresh_frame is not None
        else None
    )
    if distance is not None and distance <= _STATE0_STRICT_DHASH_TOLERANCE:
        refreshed_frame = fresh_frame
    else:
        if fresh_frame is None:
            logger.warning(
                "Prepared State0 freshness unavailable; recapturing synchronously"
            )
        else:
            logger.info(
                "Prepared State0 drifted before action (dhash=%s); "
                "restabilizing synchronously",
                distance,
            )
        settle_timing: Dict[str, Any] = {}
        refreshed_frame = capture_stable_state0(
            screenshot_getter,
            timing=settle_timing,
            initial_frame=fresh_frame,
        )
        timing["state0_settle_s"] = float(
            timing.get("state0_settle_s", 0.0) or 0.0
        ) + float(settle_timing.get("state0_settle_s", 0.0) or 0.0)

    elapsed_s = time.monotonic() - started
    timing["state0_capture_s"] = (
        float(timing.get("state0_capture_s", 0.0) or 0.0) + elapsed_s
    )
    timing["state0_wait_s"] = float(timing.get("state0_wait_s", 0.0) or 0.0) + elapsed_s
    return refreshed_frame


def _parallel_adaptive_enabled() -> bool:
    return os.environ.get("GT_PARALLEL_ADAPTIVE_SETTLE", "1") != "0"


def _parallel_fixed_settle_s() -> float:
    raw = os.environ.get("GT_PARALLEL_FIXED_SETTLE_S")
    if raw is None:
        raw = os.environ.get("GT_FIXED_SETTLE_S", "5.0")
    return float(raw)


def settle_rollout_vm(
    base_url: str,
    action_code: str,
    *,
    label: str,
    screenshot_getter: Optional[Callable[[], Optional[bytes]]] = None,
    allow_gimp_checkerboard_recovery: bool = False,
    allow_vscode_modal_recovery: bool = False,
    is_app_launch: Optional[bool] = None,
) -> Tuple[float, int, str]:
    """Wait for a parallel rollout VM UI to settle after an action.

    Returns ``(settle_seconds, screenshot_checks, mode)``. Adaptive mode uses
    the same dhash stability loop as serial GT-rollout, but without Chrome CDP
    browser CDP checks. Non-browser readiness checks still run through the
    shared guest accessibility probe.
    """
    if _parallel_adaptive_enabled():
        try:
            launch_action = (
                bool(is_app_launch)
                if is_app_launch is not None
                else "agent.open(" in (action_code or "")
            )
            controller = RolloutHTTPController(
                base_url, screenshot_getter=screenshot_getter
            )
            try:
                readiness_check = build_terminal_command_loading_check(
                    controller,
                    action_code,
                )
                if readiness_check is None:
                    readiness_check = build_libreoffice_loading_check(controller)
                readiness_hard_cap_s = getattr(
                    readiness_check,
                    "extended_max_s",
                    None,
                )
                readiness_settle_kwargs = {}
                if readiness_hard_cap_s is not None:
                    readiness_settle_kwargs["hard_cap_s"] = float(readiness_hard_cap_s)
                elapsed_s, checks = adaptive_settle(
                    controller,
                    loading_check=None,
                    readiness_check=readiness_check,
                    extended_max_s=None,
                    is_app_launch=launch_action,
                    allow_gimp_checkerboard_recovery=allow_gimp_checkerboard_recovery,
                    allow_vscode_modal_recovery=allow_vscode_modal_recovery,
                    **readiness_settle_kwargs,
                )
            finally:
                controller.close()
            logger.info(
                "%s adaptive settle: elapsed=%.2fs checks=%d",
                label,
                elapsed_s,
                checks,
            )
            return elapsed_s, checks, "adaptive"
        except Exception as exc:
            logger.warning(
                "%s adaptive settle failed; falling back to fixed sleep: %s",
                label,
                exc,
            )

    fixed_s = _parallel_fixed_settle_s()
    t0 = time.time()
    time.sleep(fixed_s)
    elapsed_s = time.time() - t0
    logger.info("%s fixed settle: elapsed=%.2fs", label, elapsed_s)
    mode = "fixed" if not _parallel_adaptive_enabled() else "fixed_fallback"
    return elapsed_s, 0, mode
