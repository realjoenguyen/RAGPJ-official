from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

logger = logging.getLogger("desktopenv.env")

_POST_STEP_CDP_WAIT_ATTEMPTS = 1
_POST_STEP_CDP_WAIT_INTERVAL = 0.0
_POST_STEP_CDP_REQUEST_TIMEOUT = 0.5

_APP_LAUNCH_RE = re.compile(
    r"pyautogui\.hotkey\(\s*['\"]win['\"]\s*\).*"
    r"pyautogui\.write\(.*"
    r"pyautogui\.hotkey\(\s*['\"]enter['\"]\s*\)",
    re.DOTALL,
)


def _is_app_launch_action(action: Any) -> bool:
    """Detect grounded code produced by ACI.open() on Linux."""
    if isinstance(action, dict):
        cmd = action.get("command") or ""
    elif isinstance(action, str):
        cmd = action
    else:
        return False
    return bool(_APP_LAUNCH_RE.search(cmd))


def _chrome_recover_blocked_tabs(controller, urls_to_open, **readiness_kwargs):
    """Dispatch CDP-free blocked-tab recovery without importing setup eagerly."""
    from desktop_env.controllers.setup_tab_methods import (
        _chrome_recover_blocked_tabs as recover_blocked_tabs,
    )

    return recover_blocked_tabs(controller, urls_to_open, **readiness_kwargs)


def _recover_blocked_tabs_after_step(env) -> None:
    """Recover bot-blocked Chrome tabs before exposing post-step observation.

    Recovery is intentionally gated before importing or touching CDP helpers so
    ordinary and non-proxy tasks pay no extra work. The underlying recovery
    routine is CDP-free (raw target HTTP) and handles its own inconclusive/
    non-fatal failures; this wrapper keeps an unexpected failure from turning
    an otherwise completed agent step into an environment exception.
    """
    from desktop_env.controllers.setup import task_uses_chrome_block_recovery

    if not getattr(env, "current_use_proxy", False):
        return

    task_id = getattr(env, "task_id", None)
    setup_controller = getattr(env, "setup_controller", None)
    if task_id is None and setup_controller is not None:
        task_id = getattr(setup_controller, "task_id", None)
    if not task_uses_chrome_block_recovery(task_id):
        return
    if setup_controller is None:
        logger.warning(
            "Post-step blocked-tab recovery skipped: setup controller unavailable"
        )
        return

    try:
        recovery = getattr(setup_controller, "_chrome_recover_blocked_tabs", None)
        readiness_kwargs = {
            "cdp_wait_attempts": _POST_STEP_CDP_WAIT_ATTEMPTS,
            "cdp_wait_interval": _POST_STEP_CDP_WAIT_INTERVAL,
            "cdp_request_timeout": _POST_STEP_CDP_REQUEST_TIMEOUT,
        }
        if callable(recovery):
            recovery([], **readiness_kwargs)
        else:
            _chrome_recover_blocked_tabs(
                setup_controller, [], **readiness_kwargs
            )
    except Exception as err:
        logger.warning("Post-step blocked-tab recovery failed: %s", err)


def step_env(env, action, pause=2):
    env._step_no += 1
    env.action_history.append(action)

    # Mark environment as used when step is called
    env.is_environment_used = True

    action_type = action.get("action_type") if isinstance(action, dict) else action
    # CALL_HUMAN:reason is a special action prefix
    if isinstance(action_type, str) and action_type.startswith("CALL_HUMAN:"):
        action_type = "CALL_HUMAN"
    # GTA1 emits Python-call form (`agent.done()` / `agent.fail()`) instead of
    # bare "DONE" / "FAIL". Normalize so the step loop treats them as terminal
    # and avoids dispatching them to the VM as python commands.
    elif isinstance(action_type, str):
        if "agent.done(" in action_type:
            action_type = "DONE"
        elif "agent.fail(" in action_type:
            action_type = "FAIL"
    is_special_action = action_type in {"WAIT", "FAIL", "DONE", "CALL_HUMAN"}
    reward = 0  # todo: Define reward calculation for each example
    done = action_type in {"FAIL", "DONE"}
    info = (
        {"fail": True}
        if action_type == "FAIL"
        else {"done": True}
        if action_type == "DONE"
        else {"call_human": True}
        if action_type == "CALL_HUMAN"
        else {}
    )
    # Log action briefly; avoid dumping long code blocks
    action_str = str(action) if not isinstance(action, str) else action
    max_log_len = 120
    if len(action_str) > max_log_len or "\n" in action_str:
        first_line = action_str.split("\n")[0].strip()
        if len(first_line) > max_log_len:
            action_log = first_line[: max_log_len - 3] + "..."
        else:
            n_lines = action_str.count("\n") + 1
            action_log = first_line + (f" ... ({n_lines} lines)" if n_lines > 1 else "")
    else:
        action_log = action_str
    logger.info(
        f"Step {env._step_no} in trajectory {env._traj_no} with action: {action_log}"
    )
    env.controller.log_guest_memory_snapshot_for_step(env._step_no, env._traj_no)
    env.controller.log_step_diagnostics(env._step_no, env._traj_no)
    # Track main-VM settle wall-clock so the monitor can show
    # "main + rollout" settle per step (symmetric with rollout VMs).
    main_vm_settle_s = 0.0
    _pre_action_loading_check = None
    _pre_action_readiness_check = None
    _allow_gimp_checkerboard_recovery = False
    _allow_vscode_modal_recovery = False
    if not is_special_action and getattr(env, "adaptive_settle_per_step", False):
        _pre_action_loading_check = env._prime_browser_loading_check()
        from desktop_env.controllers.libreoffice_loading import (
            build_libreoffice_loading_check,
        )
        from desktop_env.controllers.terminal_loading import (
            build_terminal_command_loading_check,
        )

        _pre_action_readiness_check = build_terminal_command_loading_check(
            env.controller,
            action,
        )
        if _pre_action_readiness_check is None:
            _pre_action_readiness_check = build_libreoffice_loading_check(
                env.controller
            )
        from desktop_env.controllers.settle import (
            _is_gimp_color_profile_confirmation,
            _is_gimp_file_open_confirmation,
            _is_vscode_add_folder_action,
            _looks_like_gimp_color_profile_convert_click,
            _looks_like_gimp_open_button_click,
            _looks_like_vscode_add_folder_click,
        )

        _looks_like_gimp_repaint_action = _looks_like_gimp_open_button_click(
            action
        ) or _looks_like_gimp_color_profile_convert_click(action)
        if _looks_like_gimp_repaint_action or _looks_like_vscode_add_folder_click(
            action
        ):
            try:
                _pre_action_window = env.controller.get_active_window_name()
            except Exception:
                _pre_action_window = ""
            _allow_gimp_checkerboard_recovery = _is_gimp_file_open_confirmation(
                action, _pre_action_window
            ) or _is_gimp_color_profile_confirmation(action, _pre_action_window)
            if _allow_gimp_checkerboard_recovery:
                logger.info("Enabled GIMP canvas recovery for this step")
            _allow_vscode_modal_recovery = _is_vscode_add_folder_action(
                action, _pre_action_window
            )
            if _allow_vscode_modal_recovery:
                logger.info("Enabled VS Code background-modal recovery for this step")
    # handle the special actions
    if is_special_action:
        if action_type == "WAIT":
            _t_wait = time.time()
            time.sleep(pause)
            main_vm_settle_s += time.time() - _t_wait

    if env.action_space == "computer_13":
        # the set of all possible actions defined in the action representation
        env.controller.execute_action(action)
    elif env.action_space == "pyautogui" or env.action_space == "claude_computer_use":
        if is_special_action:
            env.controller.execute_action(action)
        else:
            # the set of all possible python commands insides `pyautogui`
            execution_result = None
            if isinstance(action, str):
                execution_result = env.controller.execute_python_command(action)
            elif isinstance(action, dict):
                execution_result = env.controller.execute_python_command(
                    action["command"]
                )
            if execution_result is None:
                info["execution_error"] = "Failed to execute python command."
            elif isinstance(execution_result, dict):
                returncode = execution_result.get("returncode")
                if returncode not in (None, 0):
                    stderr = str(
                        execution_result.get("error")
                        or execution_result.get("message")
                        or ""
                    ).strip()
                    # Keep the tail: python tracebacks put the exception last.
                    if len(stderr) > 800:
                        stderr = "..." + stderr[-800:]
                    info["execution_error"] = (
                        f"Python command exited with returncode {returncode}."
                        + (f" stderr: {stderr}" if stderr else "")
                    )

    # Diagnostic: CDP Enter belt-and-suspenders. If the action just
    # executed contains an xdotool Return keypress AND the flag is set,
    # dispatch an Enter directly into Chrome's WebContents via CDP.
    if os.environ.get("GT_ROLLOUT_CDP_ENTER", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ) and isinstance(action, (str, dict)):
        _action_str = (
            action if isinstance(action, str) else (action.get("command") or "")
        )
        if "'Return'" in _action_str or '"Return"' in _action_str:
            try:
                from desktop_env.controllers.browser_loading import (
                    dispatch_cdp_enter,
                )

                ok = dispatch_cdp_enter(
                    getattr(env, "vm_ip", None),
                    getattr(env, "chromium_port", None),
                )
                if ok is True:
                    logger.info(
                        "CDP-ENTER diagnostic: dispatched Input.dispatchKeyEvent Enter"
                    )
            except Exception as _e:
                logger.warning("CDP-ENTER diagnostic failed: %s", _e)

    if not is_special_action:
        _t_settle = time.time()
        if getattr(env, "adaptive_settle_per_step", False):
            from desktop_env.controllers.browser_loading import (
                BROWSER_EXTENDED_SETTLE_MAX_S,
            )
            from desktop_env.controllers.settle import adaptive_settle

            _loading_check = _pre_action_loading_check
            if _loading_check is None:
                _loading_check = env._build_browser_loading_check()
            _extended_max_s = (
                BROWSER_EXTENDED_SETTLE_MAX_S if _loading_check is not None else None
            )
            _readiness_hard_cap_s = getattr(
                _pre_action_readiness_check,
                "extended_max_s",
                None,
            )
            _readiness_settle_kwargs = {}
            if _readiness_hard_cap_s is not None:
                _readiness_settle_kwargs["hard_cap_s"] = float(_readiness_hard_cap_s)
            adaptive_settle(
                env.controller,
                loading_check=_loading_check,
                readiness_check=_pre_action_readiness_check,
                extended_max_s=_extended_max_s,
                is_app_launch=_is_app_launch_action(action),
                allow_gimp_checkerboard_recovery=_allow_gimp_checkerboard_recovery,
                allow_vscode_modal_recovery=_allow_vscode_modal_recovery,
                **_readiness_settle_kwargs,
            )
        else:
            time.sleep(pause)
        main_vm_settle_s += time.time() - _t_settle
    _t_blocked_recovery = time.time()
    _recover_blocked_tabs_after_step(env)
    main_vm_settle_s += time.time() - _t_blocked_recovery
    info["main_vm_settle_s"] = main_vm_settle_s
    observation = env._get_obs()

    return observation, reward, done, info
