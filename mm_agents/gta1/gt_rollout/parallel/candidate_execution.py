"""Shared candidate action execution helpers for parallel GT-rollout."""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import math
import time
from typing import Callable, Dict, Optional, Tuple

import requests

from desktop_env.controllers.settle import (
    _is_gimp_color_profile_confirmation,
    _is_gimp_file_open_confirmation,
    _is_vscode_add_folder_action,
    _looks_like_gimp_color_profile_convert_click,
    _looks_like_gimp_open_button_click,
    _looks_like_vscode_add_folder_click,
)

from .settle import RolloutHTTPController, settle_rollout_vm
from .shared import (
    execute_action_via_qga as execute_action_via_qga_impl,
    pyautogui_command,
    should_skip_action_execution,
)


logger = logging.getLogger("desktopenv.agent")


def _canonical_wait_duration(action_code: str) -> Optional[float]:
    """Return the duration from the exact generated ``agent.wait`` action."""
    try:
        tree = ast.parse((action_code or "").strip(), mode="exec")
    except (SyntaxError, TypeError, ValueError):
        return None
    if len(tree.body) != 2:
        return None
    import_stmt, sleep_stmt = tree.body
    if not isinstance(import_stmt, ast.Import) or len(import_stmt.names) != 1:
        return None
    imported = import_stmt.names[0]
    if imported.name != "time" or imported.asname is not None:
        return None
    if not isinstance(sleep_stmt, ast.Expr) or not isinstance(
        sleep_stmt.value, ast.Call
    ):
        return None
    call = sleep_stmt.value
    if (
        not isinstance(call.func, ast.Attribute)
        or call.func.attr != "sleep"
        or not isinstance(call.func.value, ast.Name)
        or call.func.value.id != "time"
        or len(call.args) != 1
        or call.keywords
    ):
        return None
    duration_node = call.args[0]
    if not isinstance(duration_node, ast.Constant) or isinstance(
        duration_node.value, bool
    ) or not isinstance(duration_node.value, (int, float)):
        return None
    duration = float(duration_node.value)
    if not math.isfinite(duration) or duration < 0:
        return None
    return duration


def qmp_screenshot_bytes(
    qmp_cls,
    ssh_host: Optional[str],
    qmp_port: int,
    *,
    timeout: float = 10.0,
    log_context: str,
) -> Optional[bytes]:
    try:
        mgr = qmp_cls(
            host="localhost",
            port=int(qmp_port),
            ssh_host=ssh_host,
            timeout=10.0,
        )
        try:
            mgr.connect()
            content = mgr.screendump_png(timeout=timeout)
            if content:
                return content
        finally:
            mgr.close()
    except Exception as e:
        logger.debug("%s failed on port %s: %s", log_context, qmp_port, e)
    return None


def execute_action_via_qga_for_owner(
    owner,
    qga_cls,
    qga_port: int,
    action_code: str,
) -> None:
    execute_action_via_qga_impl(qga_cls, owner.ssh_host, qga_port, action_code)


def qmp_screenshot_bytes_for_owner(
    owner,
    qmp_cls,
    qmp_port: int,
    timeout: float = 10.0,
    log_context: str = "QMP screendump",
) -> Optional[bytes]:
    return qmp_screenshot_bytes(
        qmp_cls,
        owner.ssh_host,
        qmp_port,
        timeout=timeout,
        log_context=log_context,
    )


def execute_action_and_capture_post(
    *,
    idx: int,
    base_url: str,
    action_code: str,
    state0_screenshot: bytes,
    timing: Dict,
    qga_port: Optional[int],
    qga_requested: bool,
    qga_strict: bool,
    execute_via_qga: Callable[[int, str], None],
    settle_label: str,
    settle_screenshot_getter: Callable[[], Optional[bytes]],
    post_screenshot_getter: Callable[..., Optional[bytes]],
    log_prefix: str,
    is_app_launch: bool = False,
    pre_hash: Optional[str] = None,
    settle_fn: Optional[Callable] = None,
) -> Tuple[Optional[bytes], Optional[bytes], Dict]:
    if should_skip_action_execution(action_code):
        timing["skipped"] = True
        return state0_screenshot, state0_screenshot, timing

    allow_gimp_checkerboard_recovery = False
    allow_vscode_modal_recovery = False
    looks_like_gimp_open = _looks_like_gimp_open_button_click(action_code)
    looks_like_gimp_convert = _looks_like_gimp_color_profile_convert_click(action_code)
    looks_like_vscode_add_folder = _looks_like_vscode_add_folder_click(action_code)
    if looks_like_gimp_open or looks_like_gimp_convert or looks_like_vscode_add_folder:
        t_active_window = time.time()
        pre_action_controller = RolloutHTTPController(base_url)
        try:
            pre_action_window = pre_action_controller.get_active_window_name()
            if looks_like_gimp_open:
                allow_gimp_checkerboard_recovery = _is_gimp_file_open_confirmation(
                    action_code, pre_action_window
                )
            if looks_like_gimp_convert:
                allow_gimp_checkerboard_recovery = (
                    allow_gimp_checkerboard_recovery
                    or _is_gimp_color_profile_confirmation(
                        action_code, pre_action_window
                    )
                )
            if looks_like_vscode_add_folder:
                allow_vscode_modal_recovery = _is_vscode_add_folder_action(
                    action_code, pre_action_window
                )
        except Exception as exc:
            logger.debug(
                "%s %d: pre-action active-window probe failed: %s",
                log_prefix,
                idx,
                exc,
            )
        finally:
            pre_action_controller.close()
            timing["active_window_s"] = float(
                timing.get("active_window_s", 0.0) or 0.0
            ) + (time.time() - t_active_window)
        if allow_gimp_checkerboard_recovery:
            logger.info(
                "%s %d: enabled GIMP canvas recovery",
                log_prefix,
                idx,
            )
        if allow_vscode_modal_recovery:
            logger.info(
                "%s %d: enabled VS Code Add Folder modal recovery",
                log_prefix,
                idx,
            )
    t_exec = time.time()
    wait_duration = _canonical_wait_duration(action_code)
    if wait_duration is not None:
        time.sleep(wait_duration)
        timing["action_transport"] = "local"
    else:
        qga_error: Optional[Exception] = None
        if qga_port is not None and qga_requested:
            try:
                execute_via_qga(qga_port, action_code)
                timing["action_transport"] = "qga"
            except Exception as e:
                qga_error = e
                if qga_strict:
                    timing["action_exec_s"] = time.time() - t_exec
                    logger.warning(
                        "%s %d: QGA action exec error: %s", log_prefix, idx, e
                    )
                    return state0_screenshot, None, timing
                logger.warning(
                    "%s %d: QGA action exec failed; falling back to HTTP: %s",
                    log_prefix,
                    idx,
                    e,
                )

        if timing["action_transport"] != "qga":
            command_list = pyautogui_command(action_code)
            try:
                requests.post(
                    f"{base_url}/execute",
                    headers={"Content-Type": "application/json"},
                    data=json.dumps({"command": command_list, "shell": False}),
                    timeout=30,
                )
                timing["action_transport"] = "http"
            except Exception as e:
                timing["action_exec_s"] = time.time() - t_exec
                if qga_error is not None:
                    logger.warning(
                        "%s %d: action exec error after QGA fallback: %s",
                        log_prefix,
                        idx,
                        e,
                    )
                else:
                    logger.warning("%s %d: action exec error: %s", log_prefix, idx, e)
                return state0_screenshot, None, timing
    timing["action_exec_s"] = time.time() - t_exec

    if settle_fn is None:
        settle_fn = settle_rollout_vm
    settle_kwargs = {
        "label": settle_label,
        "screenshot_getter": settle_screenshot_getter,
    }
    if allow_gimp_checkerboard_recovery:
        settle_kwargs["allow_gimp_checkerboard_recovery"] = True
    if allow_vscode_modal_recovery:
        settle_kwargs["allow_vscode_modal_recovery"] = True
    if is_app_launch:
        settle_kwargs["is_app_launch"] = True
    settle_s, settle_checks, settle_mode = settle_fn(
        base_url,
        action_code,
        **settle_kwargs,
    )
    timing["ui_settle_s"] = settle_s
    timing["ui_settle_steps_s"].append(settle_s)
    timing["ui_settle_checks"] = settle_checks
    timing["ui_settle_mode"] = settle_mode

    t_screenshot = time.time()
    post_screenshot = post_screenshot_getter(timeout=10.0)
    timing["screenshot_s"] = time.time() - t_screenshot
    if post_screenshot:
        post_hash = hashlib.md5(post_screenshot).hexdigest()[:8]
        if pre_hash is None:
            pre_hash = hashlib.md5(state0_screenshot).hexdigest()[:8]
        logger.info(
            "%s %d post-action: hash=%s (pre=%s, %s)",
            log_prefix,
            idx,
            post_hash,
            pre_hash,
            "DIVERGED" if post_hash != pre_hash else "STALE",
        )
        return state0_screenshot, post_screenshot, timing
    logger.warning("%s %d: post-action screenshot unavailable", log_prefix, idx)
    return state0_screenshot, None, timing
