"""Shared helpers for parallel GT-rollout execution."""

from __future__ import annotations

import hashlib
import logging
import os
import re
from io import BytesIO
from typing import Any, Dict, List, Optional

import requests

from desktop_env.controllers.python_utils import _maybe_wrap_terminal_hotkey


_NOOP_ACTIONS = ("WAIT", "FAIL", "DONE")
_MIN_USABLE_SCREENSHOT_SIZE = (320, 200)
_NEAR_BLACK_CHANNEL_LEVEL = 16
_MAX_NEAR_BLACK_FRACTION = 0.999
logger = logging.getLogger("desktopenv.agent")

PARALLEL_MANAGER_TIMING_KEYS = (
    "parallel_qemu_cmd_s",
    "parallel_pause_main_s",
    "parallel_resume_main_s",
    "parallel_overlay_s",
    "parallel_prewarm_s",
    "parallel_vmstate_copy_s",
    "parallel_port_alloc_s",
    "parallel_vm_launch_s",
    "parallel_vm_stop_s",
    "parallel_candidate_workers_s",
    "parallel_cleanup_s",
    "parallel_finalize_s",
    "parallel_worker_barrier_s",
    "parallel_rollout_barrier_s",
    "parallel_barrier_s",
    "loadvm_s",
    "parallel_post_load_repair_s",
    "recovery_s",
)


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def per_candidate_vmstate_copies_enabled() -> bool:
    mode = os.environ.get("GT_ROLLOUT_VMSTATE_COPIES", "").strip().lower()
    mode = mode.replace("-", "_")
    return mode in {"1", "true", "yes", "on", "per_candidate", "candidates"}


def candidate_vmstate_copy_root(master_path: str) -> str:
    configured_base = os.environ.get("GT_ROLLOUT_VMSTATE_COPY_BASE", "").strip()
    if not configured_base:
        return os.path.join(os.path.dirname(master_path), "gt_rollout_vmstate_copies")

    parent = os.path.basename(os.path.dirname(master_path.rstrip(os.sep)))
    safe_parent = re.sub(r"[^A-Za-z0-9_.-]+", "_", parent or "vmstate")
    digest = hashlib.sha1(master_path.encode("utf-8")).hexdigest()[:12]
    return os.path.join(
        configured_base,
        f"{safe_parent}-{digest}",
        "gt_rollout_vmstate_copies",
    )


def parallel_qga_requested() -> bool:
    if "GT_PARALLEL_QGA" in os.environ:
        return env_flag("GT_PARALLEL_QGA", False)
    return env_flag("OSWORLD_ENABLE_QGA", False)


def parallel_qga_strict() -> bool:
    return env_flag("GT_PARALLEL_QGA_STRICT", False)


def reset_state0_cursor_replay(owner) -> None:
    """Forget per-VM cursor application after candidate VMs are restored."""
    applied = getattr(owner, "_state0_cursor_sync_applied", None)
    if isinstance(applied, dict):
        # Manager and warm pool intentionally share this dict across ownership
        # transfers, so mutate it rather than replacing it.
        applied.clear()


def state0_cursor_action_code(position) -> str:
    """Build the one cursor motion primitive shared by main and clone VMs."""
    x, y = int(position[0]), int(position[1])
    return f"import pyautogui; pyautogui.moveTo({x}, {y}, duration=0)"


def execute_state0_cursor_via_http(http, base_url: str, position) -> None:
    """Execute cursor motion and reject HTTP-success/subprocess-failure replies."""
    response = http.post(
        f"{base_url.rstrip('/')}/execute",
        json={
            "command": pyautogui_command(state0_cursor_action_code(position)),
            "shell": False,
        },
        timeout=(2, 10),
        headers={"Connection": "close"},
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("returncode") != 0:
        raise RuntimeError(f"guest /execute failed: {payload!r}")


def state0_cursor_replay_pending(owner, idx: int) -> bool:
    """Return whether this VM still needs the published cursor generation."""
    if not env_flag("GT_ROLLOUT_SYNC_STATE0_CURSOR", True):
        return False
    position = getattr(owner, "_state0_cursor_position", None)
    epoch = int(getattr(owner, "_state0_cursor_sync_epoch", 0) or 0)
    if not isinstance(position, (list, tuple)) or len(position) != 2 or epoch <= 0:
        return False
    applied = getattr(owner, "_state0_cursor_sync_applied", None)
    return not isinstance(applied, dict) or applied.get(int(idx)) != epoch


def replay_state0_cursor(
    owner,
    idx: int,
    qga_port,
    execute_via_qga,
    *,
    base_url: Optional[str] = None,
) -> bool:
    """Replay the main pointer once per rollout step to preserve hover UI."""
    if not state0_cursor_replay_pending(owner, idx):
        return False
    position = getattr(owner, "_state0_cursor_position", None)
    epoch = int(getattr(owner, "_state0_cursor_sync_epoch", 0) or 0)

    applied = getattr(owner, "_state0_cursor_sync_applied", None)
    if not isinstance(applied, dict):
        applied = {}
        owner._state0_cursor_sync_applied = applied

    x, y = int(position[0]), int(position[1])
    action_code = state0_cursor_action_code(position)
    transport = ""

    def execute_via_http() -> None:
        execute_state0_cursor_via_http(requests, base_url, position)

    try:
        if qga_port and callable(execute_via_qga):
            execute_via_qga(int(qga_port), action_code)
            transport = "qga"
        elif base_url:
            execute_via_http()
            transport = "http"
        else:
            return False
    except Exception as exc:
        if qga_port and callable(execute_via_qga) and base_url:
            try:
                execute_via_http()
                transport = "http"
            except Exception as http_exc:
                logger.warning(
                    "GT-Rollout: candidate %d State0 cursor replay failed "
                    "(qga=%s, http=%s)",
                    idx,
                    exc,
                    http_exc,
                )
                return False
        else:
            logger.warning(
                "GT-Rollout: candidate %d State0 cursor replay failed: %s",
                idx,
                exc,
            )
            return False

    applied[int(idx)] = epoch
    logger.info(
        "GT-Rollout: candidate %d State0 cursor replayed at (%d, %d), "
        "epoch=%d transport=%s",
        idx,
        x,
        y,
        epoch,
        transport,
    )
    return True


def make_candidate_timing(*, skipped: bool = False) -> Dict[str, Any]:
    return {
        "policy_s": 0.0,
        "grounding_s": 0.0,
        "eval_s": 0.0,
        "action_exec_s": 0.0,
        "ui_settle_s": 0.0,
        "ui_settle_steps_s": [],
        "ui_settle_checks": 0,
        "ui_settle_mode": "",
        "screenshot_s": 0.0,
        "loadvm_s": 0.0,
        "recovery_s": 0.0,
        "state0_capture_s": 0.0,
        "state0_wait_s": 0.0,
        "state0_settle_s": 0.0,
        "active_window_s": 0.0,
        "loading_tracker_s": 0.0,
        "state_assert_s": 0.0,
        "post_loadvm_s": 0.0,
        "vlc_rect_s": 0.0,
        "parallel_overhead_s": 0.0,
        "action_transport": "",
        "skipped": skipped,
    }


def make_parallel_manager_timing() -> Dict[str, float]:
    return {key: 0.0 for key in PARALLEL_MANAGER_TIMING_KEYS}


def add_parallel_timing(timing: Dict[str, Any], key: str, elapsed_s: float) -> None:
    if key not in PARALLEL_MANAGER_TIMING_KEYS:
        return
    try:
        elapsed = float(elapsed_s or 0.0)
    except (TypeError, ValueError):
        return
    if elapsed <= 0.0:
        return
    timing[key] = float(timing.get(key, 0.0) or 0.0) + elapsed


def merge_parallel_timings(dst: Dict[str, Any], src: Optional[Dict[str, Any]]) -> None:
    if not isinstance(src, dict):
        return
    for key in PARALLEL_MANAGER_TIMING_KEYS:
        add_parallel_timing(dst, key, src.get(key, 0.0))


def is_valid_screenshot_bytes(data: Optional[bytes]) -> bool:
    if not isinstance(data, (bytes, bytearray)) or not data:
        return False
    if not (
        (len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n")
        or (len(data) >= 3 and data[:3] == b"\xff\xd8\xff")
    ):
        return False
    try:
        from PIL import Image

        with Image.open(BytesIO(data)) as img:
            img.verify()
    except Exception:
        return False
    return True


def screenshot_health_reason(data: Optional[bytes]) -> Optional[str]:
    """Return why an image is unusable as a guest display, or ``None``.

    Transport validity alone is insufficient for QMP screendumps: QEMU can
    return a perfectly valid PNG after the guest display has collapsed.  The
    two production examples this guards are a 1280x800 frame with only a tiny
    cursor-sized dash (df67aebb) and a 1920x1080 black frame containing only
    ``Display output is not active`` (a462a795).

    Keep this deliberately conservative.  Normal dark desktops and terminals
    have enough chrome/text to stay below the 99.9% near-black threshold.
    """
    if not is_valid_screenshot_bytes(data):
        return "invalid image bytes"

    try:
        from PIL import Image, ImageChops

        with Image.open(BytesIO(data)) as img:
            rgb = img.convert("RGB")
            width, height = rgb.size
            min_width, min_height = _MIN_USABLE_SCREENSHOT_SIZE
            if width < min_width or height < min_height:
                return f"undersized image {width}x{height}"

            red, green, blue = rgb.split()
            max_channel = ImageChops.lighter(ImageChops.lighter(red, green), blue)
            histogram = max_channel.histogram()
            near_black_pixels = sum(histogram[: _NEAR_BLACK_CHANNEL_LEVEL + 1])
            total_pixels = width * height
            near_black_fraction = near_black_pixels / total_pixels
            if near_black_fraction >= _MAX_NEAR_BLACK_FRACTION:
                return (
                    "near-black image "
                    f"({near_black_fraction:.6%} pixels <= "
                    f"{_NEAR_BLACK_CHANNEL_LEVEL})"
                )
    except Exception as exc:
        return f"image health check failed: {exc}"

    return None


def is_usable_screenshot_bytes(data: Optional[bytes]) -> bool:
    """Return whether screenshot bytes represent a usable guest display."""
    return screenshot_health_reason(data) is None


def should_skip_action_execution(action_code: str) -> bool:
    action = (action_code or "").strip()
    return (
        not action
        or action in _NOOP_ACTIONS
        or action.startswith("CALL_HUMAN:")
        or "agent.done(" in action
        or "agent.fail(" in action
        or "agent.answer(" in action
    )


def pyautogui_script(action_code: str) -> str:
    action_code, _ = _maybe_wrap_terminal_hotkey(action_code)
    return f"import pyautogui; import time; pyautogui.FAILSAFE = False; {action_code}"


def pyautogui_command(action_code: str) -> List[str]:
    return ["python", "-c", pyautogui_script(action_code)]


def execute_action_via_qga(
    qga_cls,
    ssh_host: Optional[str],
    qga_port: int,
    action_code: str,
    *,
    timeout: Optional[float] = None,
) -> None:
    qga = qga_cls(
        host="localhost",
        port=int(qga_port),
        ssh_host=ssh_host,
        timeout=float(os.environ.get("OSWORLD_QGA_CONNECT_TIMEOUT", "5")),
    )
    try:
        qga.connect()
        result = qga.execute_python(
            pyautogui_script(action_code),
            timeout=(
                float(timeout)
                if timeout is not None
                else float(os.environ.get("GT_PARALLEL_QGA_ACTION_TIMEOUT", "30"))
            ),
        )
        if int(result.get("returncode", 0)) != 0:
            raise RuntimeError(
                "QGA execute failed "
                f"rc={result.get('returncode')} stderr={(result.get('error') or '')[-500:]}"
            )
    finally:
        qga.close()
