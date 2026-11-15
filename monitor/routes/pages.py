"""Page routes: /, /task/<task_type>/<task_id>, /task/<task_type>/jump,
/task/<task_type>/<task_id>/screenshot/<path:filename>,
/task/<task_type>/<task_id>/analysis_artifact/<path:filename>
"""

import base64
import html
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

from flask import (
    jsonify,
    Response,
    make_response,
    send_file,
    request,
    render_template,
    redirect,
    url_for,
)

from state import (
    TASK_DETAIL_CACHE,
    task_detail_cache_fingerprint,
    LLM_DIAGNOSIS_ALLOWED_FILENAMES,
    TUTORIAL_EDITOR_BASE_URL,
    _PROJECT_ROOT,
    active_benchmark,
)
from task_data import (
    load_task_list,
    get_task_info,
    get_task_info_from_results,
    get_tutorial_path_for_task,
    get_task_list_for_run,
)
from run_utils import (
    get_results_path,
    _get_global_fix_status_dir,
)
from model_args import (
    get_default_config,
    get_task_local_prompt_components,
    get_task_local_prompt_component_content,
    get_task_prompt_components,
    get_task_prompt_component_content,
)
from prompt_rendering import build_prompt_view
from task_status_common import resolve_image_variant
from task_filtering import normalize_task_filter as _normalize_task_filter
from wrong_data import (
    read_wrong_data_evaluation_fix_status as _read_wrong_data_evaluation_fix_status,
)

try:
    from mm_agents.gta1.utils.image_utils import (
        DEFAULT_GROUNDING_FACTOR as _RESIZE_DEFAULT_FACTOR,
        encode_screenshot_canonical as _encode_screenshot_canonical,
    )
except Exception:
    _RESIZE_DEFAULT_FACTOR = 28
    _encode_screenshot_canonical = None

from state1_mismatch import (
    step_has_gt_rollout_mismatch as _step_has_gt_rollout_mismatch,
    task_state1_mismatch_details as _task_state1_mismatch_details,
)
from task_status import (
    get_task_status_with_config,
    _get_config_from_request,
    _minimal_task_status,
    _get_ordered_task_list_cached,
)

from routes.route_helpers import (
    _frontend_asset_version,
    _build_task_detail_url,
    _resolve_task_id_prefix,
    _resolve_task_type_for_task_id,
)

_TASK_PROMPT_STEP_LIMIT = 10
_TUTORIAL_EDITOR_READY_TIMEOUT_S = 10.0
_TUTORIAL_EDITOR_PROBE_TIMEOUT_S = 1.0
_TUTORIAL_EDITOR_PROXY_TIMEOUT_S = 30.0
_TUTORIAL_EDITOR_POLL_INTERVAL_S = 0.1
_TUTORIAL_EDITOR_STOP_TIMEOUT_S = 1.0
_TUTORIAL_EDITOR_LOOPBACK_HOSTS = {"localhost", "127.0.0.1"}
# Host is attacker-controlled, so same-origin writes must also use a
# configured browser-visible hostname.  The localhost defaults preserve the
# SSH -L 9090/8082 workflow; add a remote name with MONITOR_TRUSTED_HOSTS.
_TUTORIAL_TRUSTED_HOST_DEFAULTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _configured_trusted_hosts(env_var):
    configured = os.getenv(env_var)
    if configured is None:
        return _TUTORIAL_TRUSTED_HOST_DEFAULTS

    hosts = set()
    for raw_host in configured.split(","):
        raw_host = raw_host.strip()
        if not raw_host:
            continue
        if "://" not in raw_host:
            raw_host = f"//{raw_host}"
        try:
            parsed = urlparse(raw_host)
            if (
                parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.params
                or parsed.query
                or parsed.fragment
                or parsed.hostname is None
            ):
                continue
            parsed.port  # Validate an optional configured port.
        except ValueError:
            continue
        hosts.add(parsed.hostname.rstrip(".").lower())
    return frozenset(hosts)


_MONITOR_TRUSTED_HOSTS = _configured_trusted_hosts("MONITOR_TRUSTED_HOSTS")
_TUTORIAL_EDITOR_LOCK = threading.Lock()


def _tutorial_editor_connection():
    base_url = TUTORIAL_EDITOR_BASE_URL.rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("TUTORIAL_EDITOR_BASE_URL must be an HTTP URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("TUTORIAL_EDITOR_BASE_URL has an invalid port") from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return base_url, parsed.scheme, parsed.hostname, port


def _tutorial_editor_redirect_url(task_type, task_id):
    return (
        f"/tutorial-editor/#task/{quote(task_type, safe='')}/"
        f"{quote(task_id, safe='')}"
    )


def _tutorial_editor_probe(task_type, task_id, base_url):
    query = urlencode({"task_type": task_type, "task_id": task_id})
    request = Request(
        f"{base_url}/api/tutorial/task?{query}",
        headers={"Accept": "application/json"},
    )
    response = None
    try:
        response = urlopen(request, timeout=_TUTORIAL_EDITOR_PROBE_TIMEOUT_S)
        status = getattr(response, "status", None)
        if status is None:
            status = getattr(response, "getcode", lambda: None)()
        if status != 200:
            return False
        body = response.read()
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        payload = json.loads(body)
        return (
            isinstance(payload, dict)
            and payload.get("ok") is True
            and payload.get("task_type") == task_type
            and payload.get("task_id") == task_id
        )
    except (HTTPError, URLError, OSError, ValueError, json.JSONDecodeError):
        return False
    finally:
        if response is not None:
            close = getattr(response, "close", None)
            if close is not None:
                close()


def _tutorial_editor_port_occupied(host, port):
    try:
        with socket.create_connection(
            (host, port), timeout=_TUTORIAL_EDITOR_PROBE_TIMEOUT_S
        ):
            return True
    except OSError:
        return False


def _tutorial_editor_error(message):
    return f"Tutorial editor unavailable: {message}", 503


def _origin_parts(scheme, netloc):
    scheme = str(scheme or "").lower()
    if scheme not in {"http", "https"}:
        return None
    try:
        parsed = urlparse(f"//{netloc}")
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.params
            or parsed.query
            or parsed.fragment
            or parsed.hostname is None
        ):
            return None
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, parsed.hostname.rstrip(".").lower(), port


def _tutorial_editor_same_origin_request() -> bool:
    """Require a same-origin write on an explicitly trusted monitor host."""

    request_origin = _origin_parts(request.scheme, request.host)
    if not request_origin or request_origin[1] not in _MONITOR_TRUSTED_HOSTS:
        return False

    seen = False
    for header_name in ("Origin", "Referer"):
        value = request.headers.get(header_name)
        if not value:
            continue
        seen = True
        parsed = urlparse(value)
        if header_name == "Origin" and (
            parsed.path or parsed.params or parsed.query or parsed.fragment
        ):
            return False
        if _origin_parts(parsed.scheme, parsed.netloc) != request_origin:
            return False
    return seen


def _stop_tutorial_editor_process(process):
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=_TUTORIAL_EDITOR_STOP_TIMEOUT_S)
        return
    except subprocess.TimeoutExpired:
        pass

    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=_TUTORIAL_EDITOR_STOP_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _ensure_tutorial_editor(task_type, task_id):
    try:
        base_url, scheme, host, port = _tutorial_editor_connection()
    except ValueError as exc:
        return _tutorial_editor_error(str(exc))

    if _tutorial_editor_probe(task_type, task_id, base_url):
        return None
    if scheme != "http" or host.lower() not in _TUTORIAL_EDITOR_LOOPBACK_HOSTS:
        return _tutorial_editor_error(
            "refusing to autostart editor outside HTTP loopback; start it manually"
        )
    if _tutorial_editor_port_occupied(host, port):
        return _tutorial_editor_error(
            f"port {port} is occupied by a non-editor process"
        )

    script_path = os.path.join(
        _PROJECT_ROOT, "scripts", "python", "inspect_all_tutorials.py"
    )
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                script_path,
                "--serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--fail-if-port-in-use",
            ],
            cwd=_PROJECT_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as exc:
        return _tutorial_editor_error(f"could not start server: {exc}")

    deadline = time.monotonic() + max(0.0, _TUTORIAL_EDITOR_READY_TIMEOUT_S)
    while True:
        if _tutorial_editor_probe(task_type, task_id, base_url):
            return None
        returncode = process.poll()
        if returncode is not None:
            return _tutorial_editor_error(
                f"server child exited before becoming ready (exit code {returncode})"
            )
        if time.monotonic() >= deadline:
            _stop_tutorial_editor_process(process)
            return _tutorial_editor_error("server readiness timed out")
        time.sleep(max(0.01, _TUTORIAL_EDITOR_POLL_INTERVAL_S))


def _tutorial_editor_proxy_response(upstream_response):
    status = getattr(upstream_response, "status", None)
    if status is None:
        status = getattr(upstream_response, "getcode", lambda: None)()
    response = Response(upstream_response.read(), status=status or 200)
    headers = getattr(upstream_response, "headers", None)
    content_type = headers.get("Content-Type") if headers is not None else None
    if content_type is not None:
        response.headers["Content-Type"] = content_type
    return response


def _tutorial_editor_proxy(path):
    if path == "/api/tutorial/update" and not _tutorial_editor_same_origin_request():
        return jsonify({"ok": False, "error": "same-origin required"}), 403
    try:
        base_url, _, _, _ = _tutorial_editor_connection()
    except ValueError as exc:
        return _tutorial_editor_error(str(exc))

    query = request.query_string.decode("latin-1")
    upstream_url = f"{base_url}{path}"
    if query:
        upstream_url = f"{upstream_url}?{query}"
    headers = {
        name: request.headers[name]
        for name in ("Accept", "Content-Type")
        if request.headers.get(name) is not None
    }
    if path == "/api/tutorial/update":
        parsed_base_url = urlparse(base_url)
        headers["Origin"] = f"{parsed_base_url.scheme}://{parsed_base_url.netloc}"
    body = request.get_data() if request.method != "GET" else None
    upstream_request = Request(
        upstream_url,
        data=body,
        headers=headers,
        method=request.method,
    )
    upstream_response = None
    try:
        upstream_response = urlopen(
            upstream_request, timeout=_TUTORIAL_EDITOR_PROXY_TIMEOUT_S
        )
    except HTTPError as exc:
        upstream_response = exc
    except (HTTPException, OSError, URLError, ValueError, TimeoutError) as exc:
        return _tutorial_editor_error(f"proxy request failed: {exc}")

    try:
        return _tutorial_editor_proxy_response(upstream_response)
    except (HTTPException, OSError, ValueError, TypeError) as exc:
        return _tutorial_editor_error(f"proxy response failed: {exc}")
    finally:
        close = getattr(upstream_response, "close", None)
        if close is not None:
            close()


def _as_float(value):
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _state0_mismatch_event(step):
    events = step.get("gt_state0_mismatch_events")
    if not isinstance(events, list):
        return {}
    for event in reversed(events):
        if isinstance(event, dict):
            return event
    return {}


def _state0_value(step, event, key):
    value = step.get(key)
    if value is None:
        value = event.get(key)
    return value


def _first_number(*values):
    for value in values:
        number = _as_float(value)
        if number is not None:
            return number
    return None


def _sum_numbers(*values):
    total = 0.0
    seen = False
    for value in values:
        number = _as_float(value)
        if number is None:
            continue
        total += number
        seen = True
    return total if seen else None


def _indexed_number(values, index):
    if not isinstance(values, list) or not isinstance(index, int):
        return None
    if index < 0 or index >= len(values):
        return None
    return _as_float(values[index])


def _state0_expected_restore_timing(step, candidate_idx):
    rst = step.get("rollout_sub_timings") or {}
    if not isinstance(rst, dict):
        return None, None

    state0_capture_s = _first_number(
        rst.get("display_state0_capture_s"),
        rst.get("state0_capture_s"),
    )
    loadvm_s = _first_number(rst.get("display_loadvm_s"), rst.get("loadvm_s"))
    recovery_s = _first_number(rst.get("display_recovery_s"), rst.get("recovery_s"))
    restore_s = _sum_numbers(loadvm_s, recovery_s, state0_capture_s)
    if restore_s is not None:
        return restore_s, "loadvm + recovery + State0 capture"

    first_settle_s = _indexed_number(
        rst.get("per_candidate_first_settle_s"), candidate_idx
    )
    if first_settle_s is None:
        steps = (
            rst.get("per_candidate_settle_steps_s")
            if isinstance(rst.get("per_candidate_settle_steps_s"), list)
            else []
        )
        if isinstance(candidate_idx, int) and 0 <= candidate_idx < len(steps):
            candidate_steps = steps[candidate_idx]
            if isinstance(candidate_steps, list) and candidate_steps:
                first_settle_s = _as_float(candidate_steps[0])
    if first_settle_s is not None:
        return first_settle_s, "candidate first post-action settle"

    candidate_settle_s = _indexed_number(
        rst.get("per_candidate_settle_s"), candidate_idx
    )
    if candidate_settle_s is not None:
        return candidate_settle_s, "candidate total settle"

    total_settle_s = _as_float(rst.get("ui_settle_s"))
    if total_settle_s is not None:
        return total_settle_s, "step total settle fallback"
    return None, None


def _state0_actual_restore_timing(step):
    rst = step.get("rollout_sub_timings") or {}
    if not isinstance(rst, dict):
        return None, None

    async_bg_s = _as_float(rst.get("async_last_loadvm_bg_s"))
    async_wait_s = _as_float(rst.get("async_last_loadvm_wait_s"))
    if async_bg_s is not None and async_bg_s > 0:
        if async_wait_s is not None:
            return async_bg_s, f"async final loadvm; main waited {async_wait_s:.2f} s"
        return async_bg_s, "async final loadvm"
    if async_wait_s is not None and async_wait_s > 0:
        return async_wait_s, "final loadvm wait"

    loadvm_s = _first_number(rst.get("display_loadvm_s"), rst.get("loadvm_s"))
    recovery_s = _first_number(rst.get("display_recovery_s"), rst.get("recovery_s"))
    restore_s = _sum_numbers(loadvm_s, recovery_s)
    if restore_s is not None:
        return restore_s, "loadvm + recovery fallback"
    return None, None


def _enrich_state0_mismatch_timing(task_status):
    steps = task_status.get("steps") if isinstance(task_status, dict) else []
    if not isinstance(steps, list):
        return
    for step in steps:
        if not isinstance(step, dict):
            continue
        event = _state0_mismatch_event(step)
        if not (
            step.get("gt_state0_mismatch_message")
            or step.get("gt_state0_mismatch_obs_capture_file")
            or step.get("gt_state0_mismatch_live_capture_file")
            or event
        ):
            continue

        for key in (
            "gt_state0_mismatch_message",
            "gt_state0_mismatch_context",
            "gt_state0_mismatch_candidate_idx",
            "gt_state0_mismatch_obs_hash",
            "gt_state0_mismatch_live_hash",
            "gt_state0_mismatch_obs_capture_file",
            "gt_state0_mismatch_live_capture_file",
            "gt_state0_mismatch_live_capture_label",
        ):
            value = _state0_value(step, event, key)
            if value is not None and step.get(key) is None:
                step[key] = value

        candidate_idx = _state0_value(step, event, "gt_state0_mismatch_candidate_idx")
        expected_s, expected_note = _state0_expected_restore_timing(step, candidate_idx)
        actual_s, actual_note = _state0_actual_restore_timing(step)
        if expected_s is not None:
            step["gt_state0_expected_restore_s"] = expected_s
            step["gt_state0_expected_restore_note"] = expected_note
        if actual_s is not None:
            step["gt_state0_actual_restore_s"] = actual_s
            step["gt_state0_actual_restore_note"] = actual_note


def _build_task_display_steps(task_status):
    steps = task_status.get("steps") if isinstance(task_status, dict) else []
    if not steps:
        return []

    display_steps = []
    for response_index, step in enumerate(steps):
        try:
            is_mismatch = bool(step.get("state1_mismatch_displays")) or (
                _step_has_gt_rollout_mismatch(step)
                and not step.get("_state1_mismatch_shifted_to_committed_step")
            )
        except Exception:
            is_mismatch = False
        display_steps.append(
            {
                "step": step,
                "response_index": response_index,
                "is_mismatch": is_mismatch,
            }
        )

    if not any(item["is_mismatch"] for item in display_steps):
        return display_steps
    return [
        *[item for item in display_steps if item["is_mismatch"]],
        *[item for item in display_steps if not item["is_mismatch"]],
    ]


def _first_rollout_state_for_candidate(step, selected_idx):
    if not isinstance(step, dict) or not isinstance(selected_idx, int):
        return None
    rollouts = step.get("gt_rollouts")
    if not isinstance(rollouts, list) or not (0 <= selected_idx < len(rollouts)):
        return None
    candidate_rollout = rollouts[selected_idx]
    if isinstance(candidate_rollout, list):
        for item in candidate_rollout:
            if item:
                return item
        return None
    return candidate_rollout


def _prepare_state1_mismatch_display(task_status):
    """Render STATE1 checks on the action step they validate.

    Trajectory fields are attached to the step where the next observation is
    checked, before that step's action runs. For an action-centric task page,
    the visual comparison belongs on step N-1, with step N as the detection
    observation/recheck.
    """
    steps = task_status.get("steps") if isinstance(task_status, dict) else []
    details = (
        task_status.get("state1_mismatch_details")
        if isinstance(task_status, dict)
        else []
    )
    if not isinstance(steps, list) or not isinstance(details, list):
        return

    by_step = {
        step.get("step_num"): step
        for step in steps
        if isinstance(step, dict) and step.get("step_num") is not None
    }
    for step in steps:
        if isinstance(step, dict):
            step.pop("state1_mismatch_displays", None)
            step.pop("_state1_mismatch_shifted_to_committed_step", None)

    for detail in details:
        if not isinstance(detail, dict) or detail.get("mismatch_type") != "state1":
            continue
        detection_step_num = detail.get("step_num")
        detection_step = by_step.get(detection_step_num)
        if not isinstance(detection_step, dict):
            continue

        committed_step_num = (
            detection_step_num - 1 if isinstance(detection_step_num, int) else None
        )
        committed_step = by_step.get(committed_step_num)
        display_step = (
            committed_step if isinstance(committed_step, dict) else detection_step
        )
        if display_step is not detection_step:
            detection_step["_state1_mismatch_shifted_to_committed_step"] = True

        selected_idx = detail.get("selected_idx")
        rollout_capture = detail.get("rollout_capture_file")
        if display_step is committed_step:
            rollout_capture = (
                _first_rollout_state_for_candidate(committed_step, selected_idx)
                or rollout_capture
            )

        actual_label = (
            f"Step {detection_step_num} live recheck"
            if detail.get("live_recheck_s")
            else f"Step {detection_step_num} observation"
        )
        display = dict(detail)
        display.update(
            {
                "display_step_num": display_step.get("step_num"),
                "committed_step_num": committed_step_num,
                "detection_step_num": detection_step_num,
                "rollout_capture_file": rollout_capture,
                "live_capture_file": detail.get("live_capture_file"),
                "actual_label": actual_label,
            }
        )
        display_step.setdefault("state1_mismatch_displays", []).append(display)


def _parse_no_googledrive_arg(default: bool = True) -> bool:
    raw = request.args.get("no_googledrive")
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _request_config_and_run_id():
    default_config = get_default_config()
    action_space = request.args.get("action_space", default_config["action_space"])
    observation_type = request.args.get(
        "observation_type", default_config["observation_type"]
    )
    model_name = request.args.get("model_name", default_config["model_name"])
    return action_space, observation_type, model_name, request.args.get("run_id")


def _render_task_prompt_bundle(
    prompt_bundle,
    *,
    result_dir,
    raw,
    task_type,
    task_id,
    action_space,
    observation_type,
    model_name,
    run_id,
):
    if raw:
        return Response(
            prompt_bundle["content"],
            content_type="text/plain; charset=utf-8",
        )

    component = prompt_bundle.get("component") or ""
    prompt_view = build_prompt_view(
        prompt_bundle["content"],
        result_dir,
        component=component,
        task_type=task_type,
        task_id=task_id,
    )
    return render_template(
        "task_prompt_log.html",
        task_type=task_type,
        task_id=task_id,
        action_space=action_space,
        observation_type=observation_type,
        model_name=model_name,
        run_id=run_id,
        component=component,
        prompt_bundle=prompt_bundle,
        prompt_view=prompt_view,
        raw_url=url_for(
            "task_prompt_log",
            task_type=task_type,
            task_id=task_id,
            action_space=action_space,
            observation_type=observation_type,
            model_name=model_name,
            run_id=run_id,
            component=component,
            raw=1,
        ),
        task_detail_url=url_for(
            "task_detail",
            task_type=task_type,
            task_id=task_id,
            action_space=action_space,
            observation_type=observation_type,
            model_name=model_name,
            run_id=run_id,
        ),
    )


def _resized_screenshot_response(screenshot_path, max_pixels):
    """Re-encode a screenshot at ``max_pixels`` via the real prompt-building
    resize path. Returns None (caller falls back to the raw file) if the
    image can't be decoded or re-encoded."""
    resize_factor = (
        request.args.get("resize_factor", type=int) or _RESIZE_DEFAULT_FACTOR
    )
    try:
        with open(screenshot_path, "rb") as f:
            raw_bytes = f.read()
    except OSError:
        return None
    encoded = _encode_screenshot_canonical(
        raw_bytes,
        max_pixels=max_pixels,
        resize_factor=resize_factor,
    )
    if encoded is None:
        return None
    return Response(base64.b64decode(encoded), mimetype="image/png")


def register_page_routes(app):
    """Register page-serving route handlers on the app."""

    @app.route("/")
    def index():
        """Main monitor page."""
        run_id = request.args.get("run_id")

        if run_id:
            action_space, observation_type, model_name = _get_config_from_request()
            results_path = get_results_path(
                action_space, observation_type, model_name, run_id
            )
            if not os.path.isdir(results_path):
                return (
                    f"Run not found for config {action_space}/{observation_type}/{model_name} "
                    f"with run_id={run_id}",
                    404,
                )

        return render_template("index.html", asset_version=_frontend_asset_version(app))

    @app.route("/task/<task_type>/<task_id>")
    def task_detail(task_type, task_id):
        try:
            default_config = get_default_config()
            action_space = request.args.get(
                "action_space", default_config["action_space"]
            )
            observation_type = request.args.get(
                "observation_type", default_config["observation_type"]
            )
            model_name = request.args.get("model_name", default_config["model_name"])
            run_id = request.args.get("run_id")
            task_filter = _normalize_task_filter(request.args.get("filter", "all"))
            no_googledrive = _parse_no_googledrive_arg(default=True)

            results_path = get_results_path(
                action_space, observation_type, model_name, run_id
            )
            task_info = get_task_info(task_type, task_id) or get_task_info_from_results(
                task_type, task_id, results_path
            )
            if not task_info:
                return "Task not found", 404
            task_info = dict(task_info)
            task_info.setdefault("instruction", "")

            result_dir = os.path.join(results_path, task_type, task_id)

            detail_cache_key = (
                results_path,
                task_type,
                task_id,
                action_space,
                observation_type,
                model_name,
                run_id or "",
            )
            current_fingerprint = task_detail_cache_fingerprint(result_dir)
            cached_detail = TASK_DETAIL_CACHE.get(detail_cache_key)
            if cached_detail is not None and cached_detail[0] == current_fingerprint:
                task_status = cached_detail[1]
            else:
                try:
                    task_status = get_task_status_with_config(
                        task_type,
                        task_id,
                        action_space,
                        observation_type,
                        model_name,
                        run_id,
                    )
                except Exception as e:
                    print(
                        f"task_detail: get_task_status_with_config failed: {e}",
                        flush=True,
                    )
                    import traceback

                    traceback.print_exc()
                    task_status = _minimal_task_status(result_dir)
                # Cache completed/error tasks, keyed by file fingerprint so a
                # re-run (--resume / --force_rerun_task) overwriting traj.jsonl
                # or result.txt naturally invalidates the cached value.
                status_str = task_status.get("status", "")
                if status_str.startswith("Done") or status_str == "Error":
                    TASK_DETAIL_CACHE[detail_cache_key] = (
                        task_detail_cache_fingerprint(result_dir),
                        task_status,
                    )
            try:
                state1_details = _task_state1_mismatch_details(result_dir)
                if state1_details:
                    task_status["state1_mismatch_details"] = state1_details
                    task_status["state1_mismatch_detail"] = state1_details[-1]
                    task_status["state1_mismatch"] = True
                    details_by_step = {
                        detail.get("step_num"): detail
                        for detail in state1_details
                        if detail.get("step_num") is not None
                    }
                    for step in task_status.get("steps") or []:
                        if not isinstance(step, dict):
                            continue
                        detail = details_by_step.get(step.get("step_num"))
                        if detail:
                            step["state1_mismatch_detail"] = detail
            except Exception:
                pass
            _prepare_state1_mismatch_display(task_status)
            _enrich_state0_mismatch_timing(task_status)

            tutorial_path = get_tutorial_path_for_task(task_type, task_id)
            tutorial_url = (
                url_for("task_tutorial", task_type=task_type, task_id=task_id)
                if tutorial_path
                else None
            )
            task_prompt_components = []
            try:
                task_prompt_components = get_task_local_prompt_components(result_dir)
            except Exception as e:
                print(
                    f"task_detail: failed to load task-local prompt components: {e}",
                    flush=True,
                )
            if not task_prompt_components and run_id and task_info.get("instruction"):
                try:
                    task_prompt_components = get_task_prompt_components(
                        run_id,
                        task_info.get("instruction"),
                        max_sections_per_component=_TASK_PROMPT_STEP_LIMIT,
                    )
                except Exception as e:
                    print(
                        f"task_detail: failed to load worker prompt components: {e}",
                        flush=True,
                    )
            tutorial_edit_url = (
                url_for(
                    "task_tutorial_editor", task_type=task_type, task_id=task_id
                )
            )
            wrong_data_evaluation_fixed = False
            wrong_data_evaluation_updated_at = None
            if task_status.get("llm_wrong_data") is True and run_id:
                global_fix_dir = _get_global_fix_status_dir(task_type, task_id)
                fix_state = _read_wrong_data_evaluation_fix_status(global_fix_dir)
                wrong_data_evaluation_fixed = bool(fix_state.get("fixed", False))
                wrong_data_evaluation_updated_at = fix_state.get("updated_at")
            prev_task_url = None
            next_task_url = None
            try:
                ordered_tasks = _get_ordered_task_list_cached(
                    action_space=action_space,
                    observation_type=observation_type,
                    model_name=model_name,
                    run_id=run_id,
                    filter_name=task_filter,
                    no_googledrive=no_googledrive,
                )
                if len(ordered_tasks) > 1:
                    idx = -1
                    for i, task in enumerate(ordered_tasks):
                        if (
                            task.get("task_type") == task_type
                            and task.get("task_id") == task_id
                        ):
                            idx = i
                            break
                    if idx >= 0:
                        prev_idx = len(ordered_tasks) - 1 if idx == 0 else idx - 1
                        next_idx = 0 if idx == len(ordered_tasks) - 1 else idx + 1
                        prev_task = ordered_tasks[prev_idx]
                        next_task = ordered_tasks[next_idx]
                        prev_task_url = _build_task_detail_url(
                            prev_task["task_type"],
                            prev_task["task_id"],
                            action_space,
                            observation_type,
                            model_name,
                            run_id,
                            task_filter,
                            no_googledrive,
                        )
                        next_task_url = _build_task_detail_url(
                            next_task["task_type"],
                            next_task["task_id"],
                            action_space,
                            observation_type,
                            model_name,
                            run_id,
                            task_filter,
                            no_googledrive,
                        )
            except Exception as e:
                print(
                    f"task_detail: failed to compute prev/next links: {e}",
                    flush=True,
                )

            rendered = render_template(
                "task_detail.html",
                task_id=task_id,
                task_type=task_type,
                task_info=task_info,
                task_status=task_status,
                task_display_steps=_build_task_display_steps(task_status),
                dataset=active_benchmark(),
                action_space=action_space,
                observation_type=observation_type,
                model_name=model_name,
                run_id=run_id,
                task_filter=task_filter,
                no_googledrive=no_googledrive,
                tutorial_url=tutorial_url,
                tutorial_edit_url=tutorial_edit_url,
                task_prompt_components=task_prompt_components,
                wrong_data_evaluation_fixed=wrong_data_evaluation_fixed,
                wrong_data_evaluation_updated_at=wrong_data_evaluation_updated_at,
                prev_task_url=prev_task_url,
                next_task_url=next_task_url,
                screen_width=1920,
                screen_height=1080,
            )
            response = make_response(rendered)
            # Neighbor pages are dynamic; prefetched HTML must be revalidated
            # before N/P navigation reuses it.
            response.headers["Cache-Control"] = "private, no-cache"
            return response
        except Exception as e:
            import traceback

            err_msg = traceback.format_exc()
            print(f"task_detail failed: {e}\n{err_msg}", flush=True)
            if app.debug:
                raise
            return (
                "<h1>Internal Server Error</h1><pre>" + html.escape(err_msg) + "</pre>",
                500,
                {"Content-Type": "text/html; charset=utf-8"},
            )

    @app.route(
        "/task/<task_type>/<task_id>/tutorial/edit",
        endpoint="task_tutorial_editor",
    )
    def task_tutorial_editor(task_type, task_id):
        with _TUTORIAL_EDITOR_LOCK:
            error = _ensure_tutorial_editor(task_type, task_id)
        if error is not None:
            return error
        return redirect(_tutorial_editor_redirect_url(task_type, task_id))

    @app.route("/tutorial-editor/", methods=["GET"])
    def tutorial_editor_proxy_index():
        return _tutorial_editor_proxy("/")

    @app.route("/api/tutorial/task", methods=["GET"])
    def tutorial_editor_proxy_task():
        return _tutorial_editor_proxy("/api/tutorial/task")

    @app.route("/api/tutorial/update", methods=["POST"])
    def tutorial_editor_proxy_update():
        return _tutorial_editor_proxy("/api/tutorial/update")

    @app.route(
        "/tutorial_images/<task_type>/<task_id>/<path:filename>",
        methods=["GET"],
    )
    def tutorial_editor_proxy_image(task_type, task_id, filename):
        return _tutorial_editor_proxy(
            "/tutorial_images/"
            f"{quote(task_type, safe='')}/{quote(task_id, safe='')}/"
            f"{quote(filename, safe='/')}"
        )

    @app.route("/task/<task_type>/<task_id>/task_prompt_log")
    @app.route("/task/<task_type>/<task_id>/worker_prompt_log")
    def task_prompt_log(task_type, task_id):
        """Serve task-scoped prompt slices with inline screenshots."""
        action_space, observation_type, model_name, run_id = (
            _request_config_and_run_id()
        )
        component = (request.args.get("component") or "").strip().lower()
        if not component:
            return "component required", 400

        task_info = get_task_info(task_type, task_id)
        if not task_info:
            return "Task not found", 404

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        result_dir = os.path.join(results_path, task_type, task_id)
        raw = (request.args.get("raw") or "").strip().lower() in {"1", "true", "yes"}
        prompt_render_context = {
            "result_dir": result_dir,
            "raw": raw,
            "task_type": task_type,
            "task_id": task_id,
            "action_space": action_space,
            "observation_type": observation_type,
            "model_name": model_name,
            "run_id": run_id,
        }

        prompt_bundle = get_task_local_prompt_component_content(result_dir, component)
        if prompt_bundle:
            return _render_task_prompt_bundle(prompt_bundle, **prompt_render_context)

        if not run_id:
            return "run_id required", 400

        prompt_bundle = get_task_prompt_component_content(
            run_id,
            dict(task_info).get("instruction", ""),
            component,
            max_sections_per_component=_TASK_PROMPT_STEP_LIMIT,
        )
        if not prompt_bundle:
            return "Worker 0 prompt component not found for this task", 404

        return _render_task_prompt_bundle(prompt_bundle, **prompt_render_context)

    @app.route("/task/<task_type>/jump")
    def task_jump(task_type):
        """Jump to a task detail page by task ID while preserving current config query params."""
        action_space, observation_type, model_name, run_id = (
            _request_config_and_run_id()
        )
        task_filter = _normalize_task_filter(request.args.get("filter", "all"))
        no_googledrive = _parse_no_googledrive_arg(default=True)

        raw_target = (request.args.get("target_task_id") or "").strip()
        if not raw_target:
            return "Missing target_task_id", 400

        target_task_type = task_type
        target_task_id = raw_target
        explicit_task_type = False
        if "/" in raw_target:
            maybe_type, maybe_id = raw_target.split("/", 1)
            maybe_type = maybe_type.strip()
            maybe_id = maybe_id.strip()
            if maybe_type and maybe_id:
                target_task_type = maybe_type
                target_task_id = maybe_id
                explicit_task_type = True

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        task_list_for_lookup = (
            get_task_list_for_run(results_path, no_googledrive=no_googledrive)
            if results_path and os.path.isdir(results_path)
            else load_task_list()
        )

        # Expand partial task ID prefix to full UUID (e.g. "4d117223" -> "4d117223-a354-...").
        expanded = _resolve_task_id_prefix(target_task_id, task_list_for_lookup)
        if expanded:
            target_task_id = expanded

        if not explicit_task_type:
            resolved_task_type = _resolve_task_type_for_task_id(
                target_task_id,
                preferred_task_type=task_type,
                task_list=task_list_for_lookup,
            )
            if resolved_task_type:
                target_task_type = resolved_task_type

        return redirect(
            _build_task_detail_url(
                target_task_type,
                target_task_id,
                action_space,
                observation_type,
                model_name,
                run_id,
                task_filter,
                no_googledrive,
            )
        )

    @app.route("/task/<task_type>/<task_id>/screenshot/<path:filename>")
    def task_screenshot(task_type, task_id, filename):
        """Get task screenshot.

        Optional ``max_pixels``/``resize_factor`` query params re-encode the
        image through the same resize path used to build the actual LLM
        prompt (mm_agents.gta1.utils.image_utils.encode_screenshot_canonical),
        so the prompt-log viewer can show what the model actually received
        instead of always the full-resolution original.
        """
        action_space, observation_type, model_name, run_id = (
            _request_config_and_run_id()
        )

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        result_dir = os.path.join(results_path, task_type, task_id)
        real_dir = os.path.realpath(result_dir)
        if not os.path.realpath(os.path.join(result_dir, filename)).startswith(
            real_dir + os.sep
        ):
            return "Forbidden", 403
        resolved = resolve_image_variant(result_dir, filename)
        if not resolved:
            return "Screenshot does not exist", 404
        screenshot_path = os.path.join(result_dir, resolved)

        max_pixels = request.args.get("max_pixels", type=int)
        response = None
        if max_pixels and _encode_screenshot_canonical is not None:
            response = _resized_screenshot_response(screenshot_path, max_pixels)
        if response is None:
            response = send_file(screenshot_path, mimetype=None)
        response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
        try:
            mtime = os.path.getmtime(screenshot_path)
            response.headers["Last-Modified"] = datetime.utcfromtimestamp(
                mtime
            ).strftime("%a, %d %b %Y %H:%M:%S GMT")
        except OSError:
            pass
        return response

    @app.route("/task/<task_type>/<task_id>/analysis_artifact/<path:filename>")
    def task_analysis_artifact(task_type, task_id, filename):
        """Serve saved LLM diagnosis artifacts from the task result directory."""
        if filename not in LLM_DIAGNOSIS_ALLOWED_FILENAMES:
            return "Artifact does not exist", 404

        action_space, observation_type, model_name, run_id = (
            _request_config_and_run_id()
        )

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        artifact_path = os.path.join(results_path, task_type, task_id, filename)
        if not os.path.isfile(artifact_path):
            return "Artifact does not exist", 404

        mimetype = "text/plain"
        if filename.endswith(".json"):
            mimetype = "application/json"
        elif filename.endswith(".md"):
            mimetype = "text/markdown"
        return send_file(artifact_path, mimetype=mimetype)
