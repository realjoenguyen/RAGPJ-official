from __future__ import annotations

import datetime
import json
import os
import socket
import subprocess
import time
from dataclasses import dataclass
from typing import Dict

import requests

from .common import (
    _BROWSER_URL_OPEN_MARKERS,
    _CALL_HUMAN_ALLOWED_KEYWORDS,
    _WEB_URL_RE,
    logger,
)
from .diagnostics import _probe_guest_memory, _probe_host_pressure, _probe_vm_count
from .errors import TaskWallTimeLimitExceeded
from .post_task import setup_logger
from .trajectory import (
    _next_traj_step_num,
    _save_final_screenshot,
    _save_step_screenshot,
    _write_step_error_entry,
    _write_traj_entry,
)


@dataclass
class _ActionOutcome:
    done: bool = False
    call_human_unresolved: bool = False
    step_idx_delta: int = 0
    continue_action_loop: bool = False


def _get_vnc_host(env):
    """Resolve VNC host from env provider."""
    provider = getattr(env, "provider", None)
    host = (
        getattr(provider, "_remote_vm_host", None)
        or (
            getattr(provider, "_docker_host_for_requests", lambda: None)()
            if hasattr(provider, "_docker_host_for_requests")
            else None
        )
        or os.environ.get("SINGULARITY_SSH_HOST")
        or socket.gethostname()
    )
    if host in ("localhost", "127.0.0.1"):
        host = socket.gethostname()
    return host


def _tutorial_source_type(args):
    value = getattr(args, "tutorial_source_type", None)
    if value is not None:
        return value
    need_tutorial = (
        getattr(args, "rag_policy", False)
        or getattr(args, "rag_judge", False)
        or getattr(args, "rwom", False)
    )
    if not need_tutorial:
        return None
    if getattr(args, "ai_tutorials", False):
        return "ai_generated"
    return "human_with_url"


def _is_explicit_desktop_log_out_action(action):
    """Return whether semantic action explicitly clicks desktop Log Out."""
    if not isinstance(action, str):
        return False
    normalized = " ".join(action.split()).lower()
    if not normalized.startswith("agent.click(") or "instruction=" not in normalized:
        return False
    if "'log out'" not in normalized and '"log out"' not in normalized:
        return False
    return not any(
        marker in normalized for marker in ("power off", "cancel", "close")
    )


def _build_ssh_tunnel_command(vnc_host, vnc_port, local_port=8006):
    """Build SSH tunnel command for Mac VNC access."""
    if not vnc_port or not vnc_host:
        return "N/A"
    _HPC_DOMAIN = ".cluster.example.edu"
    _ACCESS = "user@gateway.example.edu"
    _GATEWAY = "vmhost1"
    _DIRECT_HOSTS = {"vmhost1", "gpu-node10"}
    short = vnc_host.split(".")[0]
    vnc_url = f'"http://localhost:{local_port}/vnc.html?resize=scale&autoconnect=true&password=password"'
    kill_prefix = f"lsof -ti:{local_port} | xargs kill -9 2>/dev/null; sleep 1; "
    if short in _DIRECT_HOSTS:
        target = f"{short}{_HPC_DOMAIN}"
        return f"{kill_prefix}ssh -L {local_port}:localhost:{vnc_port} -J {_ACCESS} user@{target} -f -N && open {vnc_url}"
    return f"{kill_prefix}ssh -L {local_port}:{vnc_host}:{vnc_port} -J {_ACCESS} user@{_GATEWAY}{_HPC_DOMAIN} -f -N && open {vnc_url}"


def _send_slack_webhook(message, logger):
    """Send a Slack notification via webhook. Best-effort, never raises."""
    try:
        import pathlib

        cfg_path = pathlib.Path.home() / ".notify-slack-cfg"
        if not cfg_path.exists():
            return
        webhook_key = cfg_path.read_text().strip()
        url = f"https://hooks.slack.com/services/{webhook_key}"
        payload = {
            "text": message,
            "icon_emoji": ":ghost:",
            "username": "Bash Notifier",
        }
        result = subprocess.run(
            [
                "curl",
                "-s",
                "-XPOST",
                "-H",
                "Content-Type: application/json",
                "-d",
                json.dumps(payload),
                url,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        logger.info("Slack notification sent (response: %s)", result.stdout.strip())
    except Exception as e:
        logger.warning("Failed to send Slack notification: %s", e)


def _poll_vnc_connection(env, vnc_host, vnc_port, timeout=600, grace=60, logger=None):
    """Poll for VNC connection. Returns (connected: bool, wait_seconds: int)."""
    poll_interval = 10
    waited = 0
    connected_at = None
    while waited < timeout:
        time.sleep(poll_interval)
        waited += poll_interval
        if connected_at is None and vnc_port:
            try:
                is_remote = vnc_host not in (
                    "localhost",
                    "127.0.0.1",
                    os.uname().nodename,
                )
                if is_remote:
                    cmd = [
                        "ssh",
                        "-o",
                        "ConnectTimeout=5",
                        vnc_host,
                        "ss",
                        "-tn",
                        f"sport = :{vnc_port}",
                    ]
                else:
                    cmd = ["ss", "-tn", f"sport = :{vnc_port}"]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
                if any(
                    "ESTAB" in line for line in (r.stdout or "").strip().split("\n")
                ):
                    connected_at = waited
                    if logger:
                        logger.info(
                            "VNC connection detected at %ds — waiting %ds grace",
                            waited,
                            grace,
                        )
            except Exception as e:
                if logger:
                    logger.debug("VNC connection check failed: %s", e)
        if connected_at is not None and waited - connected_at >= grace:
            if logger:
                logger.info("Grace period elapsed — resuming agent")
            return True, waited
        env._get_obs()  # keep connection alive
        if logger:
            logger.info(
                "CALL_HUMAN poll: %ds/%ds, connected=%s",
                waited,
                timeout,
                connected_at is not None,
            )
    return connected_at is not None, waited


def _handle_call_human(env, example, action, call_human_reason, logger):
    """Handle CALL_HUMAN: send Slack notification, poll for VNC connection, return (resolved, obs)."""
    vnc_port = getattr(env, "vnc_port", None)
    vnc_host = _get_vnc_host(env)
    task_id = example.get("id", "unknown")
    local_port = vnc_port or 8006

    ssh_cmd = _build_ssh_tunnel_command(vnc_host, vnc_port, local_port)
    logger.info("CALL_HUMAN triggered: %s", call_human_reason)

    _send_slack_webhook(
        f"🚨 CALL_HUMAN: {call_human_reason}\nTask: {task_id}\nRun on Mac:\n{ssh_cmd}\n"
        f"Auto-resumes 60s after VNC connection detected (10 min timeout).",
        logger,
    )

    connected, waited = _poll_vnc_connection(env, vnc_host, vnc_port, logger=logger)
    obs = env._get_obs()
    if connected:
        logger.info("CALL_HUMAN resolved — agent continues")
    else:
        logger.info("CALL_HUMAN timeout after %ds — marking task ERROR", waited)
    return connected, obs


def _normalize_predict_result(predict_result):
    """Normalize agent.predict() output to the common step_data dict shape."""
    if isinstance(predict_result, dict):
        return predict_result
    if isinstance(predict_result, tuple):
        step_data = {"response": predict_result[0], "actions": predict_result[1]}
        if len(predict_result) >= 3:
            step_data["num_proposed_actions"] = predict_result[2]
        return step_data
    return {"response": "", "actions": []}


def _predict_step(agent, instruction, obs):
    """Run agent.predict() and return normalized step data plus timing."""
    predict_start = time.time()
    step_data = _normalize_predict_result(agent.predict(instruction, obs))
    llm_runtime_s = time.time() - predict_start
    return step_data, llm_runtime_s, predict_start


def _step_screenshot_name(step_idx, action_timestamp):
    return f"step_{step_idx + 1}_{action_timestamp}.png"


def _call_human_reason_allowed(call_human_reason):
    reason_lower = call_human_reason.lower()
    return any(keyword in reason_lower for keyword in _CALL_HUMAN_ALLOWED_KEYWORDS)


def _maybe_handle_call_human_action(
    env,
    example,
    action,
    response,
    reward,
    info,
    obs,
    step_idx,
    traj_path,
    action_timestamp,
    screenshot_file,
    example_result_dir,
    max_px,
):
    if not info.get("call_human"):
        return obs, None

    call_human_reason = (
        action.split(":", 1)[1] if ":" in action else "Human help requested"
    )
    if not _call_human_reason_allowed(call_human_reason):
        logger.warning(
            "CALL_HUMAN rejected (not CAPTCHA/verification/access issue): %s",
            call_human_reason,
        )
        info["call_human"] = False
        obs = env._get_obs()
        _write_step_error_entry(
            traj_path,
            step_idx,
            action_timestamp,
            action,
            response,
            reward,
            info,
            screenshot_file,
            f"CALL_HUMAN REJECTED: '{call_human_reason}' is not a valid use case.",
        )
        return obs, _ActionOutcome(step_idx_delta=1, continue_action_loop=True)

    # Write traj entry for this step so the screenshot is visible in the monitor.
    _write_step_error_entry(
        traj_path,
        step_idx,
        action_timestamp,
        action,
        response,
        reward,
        info,
        screenshot_file,
        f"CALL_HUMAN: {call_human_reason}",
    )
    # Immediately error out — no Slack notification or VNC polling.
    logger.error("CALL_HUMAN triggered — raising error: %s", call_human_reason)
    raise RuntimeError(f"CALL_HUMAN: {call_human_reason}")


def _command_to_text(command) -> str:
    """Normalize a setup command into searchable text."""
    if isinstance(command, str):
        return command
    if isinstance(command, (list, tuple)):
        return " ".join(str(part) for part in command)
    return ""


def _task_has_dynamic_chrome_content(example: Dict) -> bool:
    """Return True when setup is likely to open a live website in Chrome."""
    for step in example.get("config", []):
        if not isinstance(step, dict):
            continue
        step_type = step.get("type")
        params = step.get("parameters")
        if not isinstance(params, dict):
            params = {}

        if step_type == "chrome_open_tabs":
            return True

        command = params.get("command")
        command_text = _command_to_text(command)
        if not command_text:
            continue

        # Tasks like chrome/3299584d-... edit Chrome's startup URLs so the
        # first frame is already a live site even though setup never uses the
        # dedicated chrome_open_tabs helper.
        if (
            ".config/google-chrome" in command_text
            and "startup_urls" in command_text
            and _WEB_URL_RE.search(command_text)
        ):
            return True

        # Future-proof direct browser-open commands such as:
        #   ["google-chrome", "https://example.com"]
        #   "xdg-open https://example.com"
        if _WEB_URL_RE.search(command_text) and any(
            marker in command_text for marker in _BROWSER_URL_OPEN_MARKERS
        ):
            return True

    return False


def _maybe_setup_gt_rollout_agent(agent, env, args, example_result_dir):
    """Wire GT-rollout to the current VM after env.reset() assigns fresh paths."""
    if not getattr(args, "gt_rollout", False):
        return
    try:
        from mm_agents.gta1.gta1_agent_gt_rollout import GTA1AgentGTRollout
        from scripts.python.gta1.gt_rollout_setup import (
            setup_gt_rollout_agent as _setup_gt_rollout_agent,
        )
    except Exception as e:
        logger.warning("GT-Rollout setup import failed: %s", e)
        return

    if isinstance(agent, GTA1AgentGTRollout):
        _setup_gt_rollout_agent(
            agent,
            env,
            example_result_dir=example_result_dir,
            parallel_rollout=getattr(args, "parallel_rollout", False),
        )


def _maybe_setup_vm_control_plane(env, args):
    """Wire QMP/QGA for non-GT Singularity runs when hot-path flags are enabled."""
    if getattr(args, "gt_rollout", False):
        return
    try:
        from scripts.python.gta1.gt_rollout_setup import (
            setup_vm_control_plane as _setup_vm_control_plane,
        )
    except Exception as e:
        logger.warning("VM control-plane setup import failed: %s", e)
        return
    try:
        _setup_vm_control_plane(env)
    except Exception as e:
        logger.warning(
            "VM control-plane setup failed; HTTP fallback remains available: %s", e
        )


def _setup_task(
    agent,
    env,
    example,
    instruction,
    example_result_dir,
    args,
    judge_rag_context,
    judge_rag_image_paths,
    judge_rag_parts,
    policy_rag_context,
    policy_rag_image_paths,
    policy_rag_parts,
):
    """Reset env and agent for a new task."""
    runtime_logger = setup_logger(example, example_result_dir)
    setup_timing_s = {}

    def _record_setup_timing(key: str, started_at: float) -> None:
        setup_timing_s[key] = round(max(0.0, time.time() - started_at), 3)

    vnc_url = getattr(env, "vnc_url_autoconnect", None) or getattr(env, "vnc_url", None)
    if vnc_url:
        runtime_logger.info("VNC Web Access URL: %s", vnc_url)

    _env_reset_t0 = time.time()
    obs = env.reset(task_config=example)
    _record_setup_timing("env_reset_wrapper_s", _env_reset_t0)
    _env_setup_timing = getattr(env, "last_setup_timing_s", None)
    if isinstance(_env_setup_timing, dict):
        for _key, _value in _env_setup_timing.items():
            try:
                setup_timing_s[_key] = round(float(_value), 3)
            except (TypeError, ValueError):
                continue

    _control_plane_t0 = time.time()
    _maybe_setup_vm_control_plane(env, args)
    _record_setup_timing("control_plane_s", _control_plane_t0)

    # Flag tasks whose initial Chrome state is expected to be dynamic.
    agent._has_open_tabs = _task_has_dynamic_chrome_content(example)
    if hasattr(agent, "set_task_result_dir"):
        try:
            agent.set_task_result_dir(example_result_dir)
        except Exception:
            pass

    _gt_rollout_t0 = time.time()
    _maybe_setup_gt_rollout_agent(agent, env, args, example_result_dir)
    _record_setup_timing("gt_rollout_setup_s", _gt_rollout_t0)

    _agent_reset_t0 = time.time()
    try:
        agent.reset(
            runtime_logger,
            vm_ip=env.vm_ip,
            judge_rag_context=judge_rag_context,
            judge_rag_image_paths=judge_rag_image_paths,
            judge_rag_parts=judge_rag_parts,
            policy_rag_context=policy_rag_context,
            policy_rag_image_paths=policy_rag_image_paths,
            policy_rag_parts=policy_rag_parts,
        )
    except TypeError:
        agent.reset(runtime_logger, vm_ip=env.vm_ip)
    except Exception:
        agent.reset(vm_ip=env.vm_ip)
    _record_setup_timing("agent_reset_s", _agent_reset_t0)

    # DesktopEnv.reset() already captures the initial observation after setup.
    # Re-capturing it here doubles the screenshot work and, under host pressure,
    # can add two more full screenshot timeout/retry cycles. Keep the old path as
    # a recovery fallback for custom envs or a transient empty reset screenshot.
    if not (
        isinstance(obs, dict)
        and isinstance(obs.get("screenshot"), (bytes, bytearray))
        and obs["screenshot"]
    ):
        _connection_obs_t0 = time.time()
        env.controller.check_vm_connection()
        obs = env._get_obs()
        _record_setup_timing("connection_obs_s", _connection_obs_t0)
    else:
        setup_timing_s["connection_obs_s"] = 0.0

    traj_path = os.path.join(example_result_dir, "traj.jsonl")
    recording_start_time = getattr(env.setup_controller, "recording_start_time", None)
    with open(traj_path, "a") as f:
        f.write(
            json.dumps(
                {
                    "recording_start_time": recording_start_time,
                    "instruction": instruction,
                    "tutorial_source_type": _tutorial_source_type(args),
                }
            )
            + "\n"
        )

    return runtime_logger, obs, traj_path, setup_timing_s


def _run_step_loop(
    agent,
    env,
    example,
    instruction,
    args,
    example_result_dir,
    max_steps,
    traj_path,
    obs,
    task_start_time,
    setup_timing_s=None,
):
    """Run the agent step loop. Returns (obs, done, call_human_unresolved, step_idx)."""
    if hasattr(agent, "set_task_step_budget"):
        from gta1.sb_dataset import is_scienceboard

        # ScienceBoard tasks carry their own budget (often 5, below --max_steps);
        # the prompts must show it, and its evaluator scores the final state.
        agent.set_task_step_budget(
            max_steps, final_step_terminal_only=not is_scienceboard(args)
        )
    done = False
    _call_human_unresolved = False
    step_idx = 0
    first_llm_time = None
    max_px = getattr(args, "max_image_pixels", None)
    _default_wall_limit = 4 * 60 * 60
    _task_wall_limit = getattr(args, "task_wall_limit_seconds", _default_wall_limit)
    _task_start_wall = time.time()

    while not done and step_idx < max_steps:
        _elapsed_wall = time.time() - _task_start_wall
        if _task_wall_limit and _elapsed_wall >= _task_wall_limit:
            logger.warning(
                "Task wall-time limit reached (%.0fs / %ds).",
                _elapsed_wall,
                _task_wall_limit,
            )
            invalidate = getattr(agent, "invalidate_warm_pool", None)
            if callable(invalidate):
                # If teardown requests owner shutdown, preserve that original
                # exception. A finally-raised timeout would otherwise mask it
                # and make signal-driven cleanup look like ordinary timeout.
                invalidate("task wall-time timeout")
            # Do not return a normal step-loop result: run_single_example
            # must skip post-task evaluation, and the worker must treat
            # this VM as failed before claiming another task.
            raise TaskWallTimeLimitExceeded(
                f"task wall-time limit exceeded ({_task_wall_limit}s)"
            )

        _probe_vm_count(env, step_idx)

        try:
            step_data, llm_runtime_s, predict_start = _predict_step(
                agent, instruction, obs
            )
        except Exception as predict_exc:
            err_str = str(predict_exc)
            if "maximum context length" in err_str:
                logger.error(
                    "Context length exceeded — marking task as ERROR: %s",
                    predict_exc,
                )
                action_timestamp = datetime.datetime.now().strftime("%Y%m%d@%H%M%S")
                screenshot_file, _, _ = _save_step_screenshot(
                    obs, example_result_dir, step_idx, action_timestamp, max_px
                )
                _write_step_error_entry(
                    traj_path,
                    step_idx,
                    action_timestamp,
                    action="ERROR",
                    response=f"Context length exceeded: {predict_exc}",
                    reward=0.0,
                    info={},
                    screenshot_file=screenshot_file,
                    error_message=f"Context length exceeded (non-retryable): {predict_exc}",
                )
                # Write ERROR to result.txt so monitor shows it as Error status
                with open(
                    os.path.join(example_result_dir, "result.txt"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write("ERROR\n")
                _call_human_unresolved = True  # skip evaluation in post-task
                break
            raise
        if first_llm_time is None:
            first_llm_time = predict_start

        response = step_data.get("response", "")
        actions = step_data.get("actions", [])
        attempt_actions = step_data.get("step_execution_attempt_actions")
        final_attempt_action = (
            attempt_actions[-1]
            if isinstance(attempt_actions, (list, tuple)) and attempt_actions
            else None
        )
        normalized_task_instruction = (
            " ".join(instruction.split()).lower()
            if isinstance(instruction, str)
            else ""
        )
        task_prohibits_log_out = (
            "do not log out" in normalized_task_instruction
            or "do not logout" in normalized_task_instruction
        )
        if task_prohibits_log_out and _is_explicit_desktop_log_out_action(
            final_attempt_action
        ):
            logger.warning(
                "Blocking desktop Log Out action; converting to terminal FAIL."
            )
            actions = ["FAIL"]

        for action in actions:
            action_timestamp = datetime.datetime.now().strftime("%Y%m%d@%H%M%S")
            logger.info("Step %d: %s", step_idx + 1, action)

            (
                screenshot_file,
                screenshot_width,
                screenshot_height,
            ) = _save_step_screenshot(
                obs, example_result_dir, step_idx, action_timestamp, max_px
            )
            # GT-Rollout focus probe: log active X11 window immediately before
            # and after dispatching the committed action. The rollout loop logs
            # focus per candidate, but the *commit* path had no probe — making
            # it impossible to tell whether commit clicks land on a focused
            # Chrome window or get eaten by gnome-shell click-to-focus. No-op
            # for agents that don't expose _get_active_window_name.
            _probe_fn = getattr(agent, "_get_active_window_name", None)
            if _probe_fn is not None:
                try:
                    logger.info(
                        "COMMIT-DISPATCH step %d: active window BEFORE: %r",
                        step_idx + 1,
                        _probe_fn(),
                    )
                except Exception as _e:
                    logger.warning("COMMIT-DISPATCH probe BEFORE failed: %s", _e)

            # Pre-commit Chrome Network Service kill on the LIVE VM. Symmetric
            # to the rollout VM's post-loadvm netsvc kill — see
            # the Chrome savevm/loadvm fix. The live VM doesn't
            # loadvm, so its Chrome socket pool has aged for the entire
            # rollout phase (~30-60 s). Server-side keep-alive often expires
            # in that window, leaving Chrome with half-dead sockets. A
            # next-navigate on a half-dead socket stalls for 5-15 s before
            # Chrome retries on a fresh 4-tuple. Killing netsvc before the
            # action forces that fresh 4-tuple up-front so the live navigation
            # matches the rollout's fresh-socket-pool timing (~1.5-2 s for
            # howlongtoread.com/results). Gated on
            # GT_LIVE_CHROME_NETSVC_KILL=1 (default on). Set to 0 to disable.
            # Skip obvious non-browser tasks so LibreOffice/GIMP/etc. don't pay
            # the extra control-server request or inherit its failure surface.
            _app_category = str(
                example.get("_app_category") or example.get("snapshot") or ""
            ).lower()
            _non_browser_task = _app_category.startswith("libreoffice_") or (
                _app_category in {"gimp", "vlc", "vs_code", "thunderbird", "os"}
            )
            if (
                os.environ.get("GT_LIVE_CHROME_NETSVC_KILL", "1").strip().lower()
                in (
                    "1",
                    "true",
                    "yes",
                    "on",
                )
                and not _non_browser_task
            ):
                try:
                    from desktop_env.controllers.browser_loading import (
                        kill_chrome_network_service,
                    )

                    _ctl = getattr(env, "controller", None)
                    _http = getattr(_ctl, "http_server", None) if _ctl else None
                    if _http:
                        _rest = _http.split("://", 1)[1].rstrip("/")
                        _vm_ip, _port_str = _rest.rsplit(":", 1)
                        _server_port = int(_port_str.split("/", 1)[0])
                        _kres = kill_chrome_network_service(
                            _vm_ip,
                            _server_port,
                            qga_client=getattr(_ctl, "_qga_client", None),
                        )
                        if isinstance(_kres, dict):
                            logger.info(
                                "COMMIT-DISPATCH step %d: pre-commit netsvc kill %s "
                                "(transport=%s, respawned=%s, %.2fs)",
                                step_idx + 1,
                                _kres.get("status", "?"),
                                _kres.get("transport", "?"),
                                _kres.get("respawned"),
                                _kres.get("elapsed_s", 0.0),
                            )
                except Exception as _e:
                    logger.warning(
                        "COMMIT-DISPATCH step %d: pre-commit netsvc kill failed: %s",
                        step_idx + 1,
                        _e,
                    )

            # Diagnostic: verify that the live VM state at dispatch-time matches
            # the obs screenshot (which reflects the savevm state the rollout
            # ran from). If dhash diverges here, the final loadvm didn't fully
            # restore the savevm state — which would explain STATE1 MISMATCHes
            # even when both rollout and "live" start from supposedly the same
            # savevm. Env-gated via GT_ROLLOUT_PRE_ACTION_DHASH_DIAG=1.
            if os.environ.get("GT_ROLLOUT_PRE_ACTION_DHASH_DIAG", "0") == "1":
                try:
                    _ctl = getattr(env, "controller", None)
                    _obs_ss = obs.get("screenshot") if isinstance(obs, dict) else None
                    if _ctl is not None and _obs_ss:
                        _get_ss = getattr(_ctl, "get_screenshot_fast", None) or getattr(
                            _ctl, "get_screenshot", None
                        )
                        _live_ss = (
                            _get_ss(quality=40)
                            if _get_ss and "quality" in _get_ss.__code__.co_varnames
                            else (_get_ss() if _get_ss else None)
                        )
                        if _live_ss:
                            from mm_agents.gta1.gt_rollout.state_checks import (
                                _perceptual_distance,
                            )

                            _dist = _perceptual_distance(_live_ss, _obs_ss)
                            logger.info(
                                "PRE-ACTION DHASH DIAG step %d: live-vs-obs dhash_distance=%s "
                                "(>0 means final loadvm didn't fully restore savevm state)",
                                step_idx + 1,
                                _dist,
                            )
                except Exception as _e:
                    logger.warning("PRE-ACTION DHASH DIAG failed: %s", _e)

            # URL probe: fetch Chrome's active-tab URL BEFORE the action via
            # CDP /json/list. If the click/keypress should trigger a navigation,
            # the URL after the action will differ. When rollout navigates but
            # live doesn't (the recurring 4-task mismatch pattern), URL_BEFORE
            # == URL_AFTER on live proves the click was a no-op.
            # Env-gated via GT_ROLLOUT_URL_PROBE=1.
            _url_probe_on = os.environ.get("GT_ROLLOUT_URL_PROBE", "0") == "1"
            _url_before = None
            if _url_probe_on:
                try:
                    from desktop_env.controllers.browser_loading import (
                        _resolve_cdp_host,
                    )

                    _vm_ip = (
                        _resolve_cdp_host(getattr(env, "vm_ip", None)) or "localhost"
                    )
                    _chrome_port = getattr(env, "chromium_port", 9222)
                    _r = requests.get(
                        f"http://{_vm_ip}:{_chrome_port}/json/list", timeout=2
                    )
                    _pages = [p for p in _r.json() if p.get("type") == "page"]
                    _url_before = _pages[0].get("url") if _pages else None
                    logger.info(
                        "URL-PROBE step %d BEFORE action: %s",
                        step_idx + 1,
                        _url_before,
                    )
                except Exception as _e:
                    logger.warning("URL-PROBE BEFORE failed: %s", _e)

            obs, reward, done, info = env.step(action, args.sleep_after_execution)
            if isinstance(obs, dict) and info.get("execution_error"):
                # Surface guest-side execution failures (e.g. UNO ValueError in
                # set_cell_values) in the next observation so the policy can
                # recover instead of assuming the action took effect.
                obs["last_action_execution_error"] = info["execution_error"]
                logger.warning(
                    "Step %d action execution error: %s",
                    step_idx + 1,
                    info["execution_error"],
                )
            if _probe_fn is not None:
                try:
                    logger.info(
                        "COMMIT-DISPATCH step %d: active window AFTER:  %r",
                        step_idx + 1,
                        _probe_fn(),
                    )
                except Exception as _e:
                    logger.warning("COMMIT-DISPATCH probe AFTER failed: %s", _e)

            if _url_probe_on:
                try:
                    from desktop_env.controllers.browser_loading import (
                        _resolve_cdp_host,
                    )

                    _vm_ip = (
                        _resolve_cdp_host(getattr(env, "vm_ip", None)) or "localhost"
                    )
                    _chrome_port = getattr(env, "chromium_port", 9222)
                    _r = requests.get(
                        f"http://{_vm_ip}:{_chrome_port}/json/list", timeout=2
                    )
                    _pages = [p for p in _r.json() if p.get("type") == "page"]
                    _url_after = _pages[0].get("url") if _pages else None
                    _changed = "YES" if _url_before != _url_after else "NO"
                    logger.info(
                        "URL-PROBE step %d AFTER action: %s  (changed=%s)",
                        step_idx + 1,
                        _url_after,
                        _changed,
                    )
                except Exception as _e:
                    logger.warning("URL-PROBE AFTER failed: %s", _e)
            _guest_mem_mb, _guest_mem_used_mb = _probe_guest_memory(env, step_idx)
            _probe_host_pressure(env)

            obs, action_outcome = _maybe_handle_call_human_action(
                env=env,
                example=example,
                action=action,
                response=response,
                reward=reward,
                info=info,
                obs=obs,
                step_idx=step_idx,
                traj_path=traj_path,
                action_timestamp=action_timestamp,
                screenshot_file=screenshot_file,
                example_result_dir=example_result_dir,
                max_px=max_px,
            )
            if action_outcome is not None:
                if action_outcome.call_human_unresolved:
                    done = action_outcome.done
                    _call_human_unresolved = True
                    break
                step_idx += action_outcome.step_idx_delta
                if action_outcome.continue_action_loop:
                    continue

            if hasattr(agent, "notify_action_committed"):
                agent.notify_action_committed()

            logger.info("Reward: %.2f", reward)
            logger.info("Done: %s", done)

            _write_traj_entry(
                traj_path,
                step_idx,
                action_timestamp,
                action,
                response,
                reward,
                done,
                info,
                step_data,
                llm_runtime_s,
                first_llm_time,
                task_start_time,
                _guest_mem_mb,
                _guest_mem_used_mb,
                agent,
                screenshot_file,
                screenshot_width,
                screenshot_height,
                setup_timing_s,
            )
            if done:
                _save_final_screenshot(obs, example_result_dir, max_px)
                logger.info("The episode is done.")
                break

        if not done and step_idx + 1 >= max_steps:
            _save_final_screenshot(obs, example_result_dir, max_px)
        step_idx += 1

    # GT-Rollout: clean up snapshot after task ends
    if hasattr(agent, "cleanup_snapshot"):
        try:
            agent.cleanup_snapshot()
        except Exception as e:
            # Snapshot/pool teardown is part of task success. Returning a
            # normal episode result here would let the worker retain/rebind
            # ownership after failed cleanup.
            logger.error("GT-Rollout snapshot cleanup failed: %s", e)
            raise

    return obs, done, _call_human_unresolved, step_idx
