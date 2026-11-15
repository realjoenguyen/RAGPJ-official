import json
import logging
import os
import shlex
import time
import traceback
import base64
from typing import Any, Callable, Dict, Optional

import requests

from desktop_env.qga_policy import qga_allowed_for_current_mode
from desktop_env.controllers.host_recorder import HostRecorder
from desktop_env.controllers.python_actions import PythonActionMixin
from desktop_env.controllers.python_diagnostics import PythonDiagnosticsMixin
from desktop_env.controllers.python_recording import PythonRecordingMixin
from desktop_env.controllers.python_screenshots import PythonScreenshotMixin
from desktop_env.controllers.python_utils import (
    _RSTAdapter,
    _JSON_HEADERS,
    _clip_timeout_to_budget,
    _compact_preview,
    _end_recording_timeout,
    _env_float,
    _env_int,
    _execute_connect_timeout,
    _execute_read_timeout,
    _make_rst_session,
    _maybe_wrap_terminal_hotkey,
    _python_command_timeout,
    _remaining_budget_s,
    _rst_fin_wait2_sockets,
    _screenshot_connect_timeout,
    _screenshot_read_timeout,
    _server_execute_timeout_for_read_timeout,
    _sleep_with_budget,
    _stabilize_terminal_hotkey_command,
)

logger = logging.getLogger("desktopenv.pycontroller")

PYAUTOGUI_INPUT_PATCH = """
import platform as _osworld_platform
import pyautogui as _osworld_pyautogui

_osworld_shift_chars = '~!@#$%^&*()_+' + chr(123) + chr(125) + '|:"<>?'
_osworld_linux_shift_chars = '~!@#$%^&*()_+' + chr(123) + chr(125) + '|:">?'
_osworld_pyautogui.isShiftCharacter = (
    lambda character: character.isupper()
    or character in (
        _osworld_linux_shift_chars
        if _osworld_platform.system() == "Linux"
        else _osworld_shift_chars
    )
)
"""

PYAUTOGUI_PKGS_PREFIX = (
    "import pyautogui; import time; import platform; "
    "pyautogui.FAILSAFE = False; "
    "_osworld_shift_chars = '~!@#$%^&*()_+' + chr(123) + chr(125) + '|:\"<>?'; "
    "_osworld_linux_shift_chars = '~!@#$%^&*()_+' + chr(123) + chr(125) + '|:\">?'; "
    "pyautogui.isShiftCharacter = lambda character: character.isupper() or "
    "character in (_osworld_linux_shift_chars if platform.system() == 'Linux' else _osworld_shift_chars); "
    "{command}"
)

_QGA_USER_HOME = "/home/user"
_QGA_USER_PATH = (
    "/home/user/.local/bin:/usr/local/sbin:/usr/local/bin:"
    "/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
)


def _inject_pyautogui_input_patch(script: str) -> str:
    if "pyautogui" not in script or "_osworld_pyautogui.isShiftCharacter" in script:
        return script

    lines = script.splitlines(keepends=True)
    insert_at = 0

    if lines and lines[0].startswith("#!"):
        insert_at = 1

    if (
        insert_at < len(lines)
        and "coding" in lines[insert_at]
        and lines[insert_at].lstrip().startswith("#")
    ):
        insert_at += 1

    if insert_at < len(lines):
        stripped = lines[insert_at].lstrip()
        if stripped.startswith('"""') or stripped.startswith("'''"):
            quote = stripped[:3]
            if stripped.count(quote) >= 2 and len(stripped) > 3:
                insert_at += 1
            else:
                insert_at += 1
                while insert_at < len(lines):
                    if quote in lines[insert_at]:
                        insert_at += 1
                        break
                    insert_at += 1

    while insert_at < len(lines) and lines[insert_at].lstrip().startswith(
        "from __future__ import "
    ):
        insert_at += 1

    return (
        "".join(lines[:insert_at])
        + PYAUTOGUI_INPUT_PATCH
        + "\n"
        + "".join(lines[insert_at:])
    )


__all__ = [
    "PythonController",
    "_RSTAdapter",
    "_end_recording_timeout",
    "_make_rst_session",
]


class PythonController(
    PythonDiagnosticsMixin,
    PythonScreenshotMixin,
    PythonActionMixin,
    PythonRecordingMixin,
):
    def __init__(
        self,
        vm_ip: str,
        server_port: int,
        pkgs_prefix: str = PYAUTOGUI_PKGS_PREFIX,
        screenshot_timeout: Optional[float] = None,
        vnc_port: Optional[int] = None,
        vm_host: Optional[str] = None,
        qemu_monitor_port: Optional[int] = None,
        qemu_qmp_port: Optional[int] = None,
        qemu_monitor_ssh_host: Optional[str] = None,
        provider_name: str = "",
    ):
        self.vm_ip = vm_ip
        self.http_server = f"http://{vm_ip}:{server_port}"
        # Session with SO_LINGER(0) — sockets RST on close instead of
        # entering FIN-WAIT-2 (which piles up after loadvm cycles).
        self._http: requests.Session = _make_rst_session()
        self._vnc_port: Optional[int] = vnc_port
        self._vm_host: Optional[str] = vm_host
        self._qemu_monitor_port: Optional[int] = qemu_monitor_port
        self._qemu_qmp_port: Optional[int] = qemu_qmp_port
        self._qemu_monitor_ssh_host: Optional[str] = qemu_monitor_ssh_host
        self.provider_name: str = provider_name
        self._qemu_snapshot_mgr = None  # set by GT-rollout agent to proxy HMP probes
        self._qga_client = None  # set by GT-rollout setup when QGA is available
        self._host_recorder: Optional[HostRecorder] = None
        self.pkgs_prefix = pkgs_prefix  # fixme: this is a hacky way to execute python commands. fix it and combine it with installation of packages
        self.retry_times = _env_int("SCREENSHOT_RETRY_TIMES", 2)
        self.retry_interval = _env_float("SCREENSHOT_RETRY_INTERVAL", 2.0)
        self.control_request_timeout = (
            _env_float("OSWORLD_CONTROLLER_REQUEST_TIMEOUT_CONNECT", 3.0),
            _env_float("OSWORLD_CONTROLLER_REQUEST_TIMEOUT_READ", 20.0),
        )
        self.screenshot_total_budget_s = _env_float("SCREENSHOT_TOTAL_BUDGET_S", 120.0)
        self.screenshot_recovery_attempts = _env_int("SCREENSHOT_RECOVERY_ATTEMPTS", 1)
        self.screenshot_recovery_interval = _env_float(
            "SCREENSHOT_RECOVERY_INTERVAL", 5.0
        )
        self.screenshot_recovery_timeout = (
            _env_float("SCREENSHOT_RECOVERY_TIMEOUT_CONNECT", 10.0),
            _env_float("SCREENSHOT_RECOVERY_TIMEOUT_READ", 20.0),
        )
        self.log_guest_memory_each_step = os.getenv(
            "OSWORLD_LOG_GUEST_MEMORY_EACH_STEP", "1"
        ).strip().lower() not in {"0", "false", "no", "off"}
        try:
            self.guest_memory_timeout = float(
                os.getenv("OSWORLD_GUEST_MEMORY_TIMEOUT", "8")
            )
        except Exception:
            self.guest_memory_timeout = 8.0
        try:
            self.guest_memory_low_mb = float(
                os.getenv("OSWORLD_GUEST_MEMORY_LOW_MB", "512")
            )
        except Exception:
            self.guest_memory_low_mb = 512.0
        self.execute_timeout = (
            _execute_connect_timeout(),
            _execute_read_timeout(),
        )
        self.execute_total_budget_s = _env_float(
            "OSWORLD_EXECUTE_TOTAL_BUDGET_S", 120.0
        )
        self.execute_recovery_attempts = _env_int(
            "OSWORLD_EXECUTE_RECOVERY_ATTEMPTS", 1
        )
        self.execute_recovery_interval = _env_float(
            "OSWORLD_EXECUTE_RECOVERY_INTERVAL", 5.0
        )
        self.execute_recovery_timeout = (
            _env_float("OSWORLD_EXECUTE_RECOVERY_TIMEOUT_CONNECT", 10.0),
            _env_float("OSWORLD_EXECUTE_RECOVERY_TIMEOUT_READ", 30.0),
        )
        self._last_guest_memory_snapshot: Optional[Dict[str, Any]] = None
        # (connect_timeout, read_timeout). Increase via SCREENSHOT_TIMEOUT_CONNECT/READ if VMs are slow.
        if screenshot_timeout is None:
            self.screenshot_timeout = (
                _screenshot_connect_timeout(),
                _screenshot_read_timeout(),
            )
        elif (
            isinstance(screenshot_timeout, (tuple, list))
            and len(screenshot_timeout) >= 2
        ):
            self.screenshot_timeout = (
                float(screenshot_timeout[0]),
                float(screenshot_timeout[1]),
            )
        else:
            t = float(screenshot_timeout)
            self.screenshot_timeout = (t, t)

        # Rollout-specific screenshot settings: tighter timeouts, more retries.
        # After loadvm+recovery the server is known-responsive, so a 20s read
        # timeout is too generous — if it doesn't respond in 5s something is wrong.
        self.rollout_screenshot_timeout = (
            _env_float("ROLLOUT_SCREENSHOT_TIMEOUT_CONNECT", 3.0),
            _env_float("ROLLOUT_SCREENSHOT_TIMEOUT_READ", 5.0),
        )
        self.rollout_screenshot_retries = _env_int("ROLLOUT_SCREENSHOT_RETRIES", 4)
        self.rollout_screenshot_retry_interval = _env_float(
            "ROLLOUT_SCREENSHOT_RETRY_INTERVAL",
            0.5,
        )
        # Short pre-sleep before the first rollout screenshot attempt.
        # After loadvm the display compositor hasn't finished re-rendering,
        # so the first frame is often blank — this avoids the 0.5s blank-retry
        # sleep loop by giving the display ~0.3s to settle first.
        self.rollout_screenshot_pre_sleep = _env_float(
            "ROLLOUT_SCREENSHOT_PRE_SLEEP", 0.3
        )

    def set_qga_client(self, qga_client) -> None:
        if not qga_allowed_for_current_mode():
            close = getattr(qga_client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            logger.info("Ignoring QGA client because GT rollout is not active.")
            return
        self._qga_client = qga_client

    @staticmethod
    def _env_flag(name: str, default: bool = False) -> bool:
        raw = os.getenv(name)
        if raw is None:
            return default
        return raw.strip().lower() in {"1", "true", "yes", "on", "y"}

    @staticmethod
    def _build_execute_payload(
        command: Any,
        *,
        shell: bool = False,
        server_timeout_s: Optional[float] = None,
    ) -> str:
        payload = {"command": command, "shell": shell}
        if server_timeout_s is not None:
            payload["timeout"] = server_timeout_s
        return json.dumps(payload)

    def _qga_http_fallback_enabled(self) -> bool:
        return self._env_flag("OSWORLD_QGA_HTTP_FALLBACK", True)

    def _qga_execute_first_enabled(self) -> bool:
        return qga_allowed_for_current_mode() and self._env_flag(
            "OSWORLD_QGA_EXECUTE_FIRST", False
        )

    def _close_qga_after_fallback(self, operation: str, exc: Exception) -> None:
        close = getattr(self._qga_client, "close", None)
        if not callable(close):
            return
        try:
            close()
        except Exception:
            logger.debug(
                "Failed to close QGA client after %s failure: %s",
                operation,
                exc,
                exc_info=True,
            )

    @staticmethod
    def _qga_shell_for_command(command: Any, *, shell: bool = False) -> str:
        if shell:
            script = str(command)
        else:
            argv = shlex.split(command) if isinstance(command, str) else list(command)
            argv = [str(part) for part in argv]
            if not argv:
                raise ValueError("command must not be empty")
            script = "exec " + " ".join(shlex.quote(part) for part in argv)

        script = f"cd {shlex.quote(_QGA_USER_HOME)} && {script}"
        quoted_script = shlex.quote(script)
        user_env = (
            f"DISPLAY=:0 XAUTHORITY={_QGA_USER_HOME}/.Xauthority "
            f"HOME={_QGA_USER_HOME} USER=user PATH={_QGA_USER_PATH}"
        )
        return (
            "if command -v runuser >/dev/null 2>&1 && id user >/dev/null 2>&1; then "
            f"exec runuser -u user -- env {user_env} /bin/bash -lc {quoted_script}; "
            "else "
            f"exec env {user_env} /bin/bash -lc {quoted_script}; "
            "fi"
        )

    def _request_with_retries(
        self,
        method: str,
        endpoint: str,
        *,
        operation: str,
        success_message: str,
        transform: Optional[Callable[[requests.Response], Any]] = None,
        **request_kwargs: Any,
    ) -> Optional[Any]:
        """Run a small VM-server request with the controller's retry policy."""
        url = self.http_server + endpoint
        if "timeout" not in request_kwargs:
            request_kwargs["timeout"] = self.control_request_timeout

        for _ in range(self.retry_times):
            try:
                response = self._http.request(method, url, **request_kwargs)
                if response.status_code == 200:
                    result = transform(response) if transform is not None else response
                    logger.info(success_message)
                    return result
                # 4xx is a logical error (missing path, bad request); retries
                # won't change the outcome. Bail immediately for any 4xx.
                if 400 <= response.status_code < 500:
                    logger.error(
                        "Failed to %s. Status code: %d",
                        operation,
                        response.status_code,
                    )
                    return None
                logger.error(
                    "Failed to %s. Status code: %d",
                    operation,
                    response.status_code,
                )
                logger.info("Retrying to %s.", operation)
            except Exception as e:
                logger.error(
                    "An error occurred while trying to %s: %s",
                    operation,
                    e,
                )
                logger.info("Retrying to %s.", operation)
            time.sleep(self.retry_interval)

        logger.error("Failed to %s.", operation)
        return None

    def execute_command(
        self,
        command: Any,
        *,
        shell: bool = False,
        timeout_s: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Execute a generic command in the guest with the controller retry policy."""
        read_timeout = (
            float(timeout_s)
            if timeout_s is not None
            else float(self.execute_timeout[1])
        )
        execute_timeout = (float(self.execute_timeout[0]), read_timeout)
        if isinstance(command, str):
            command_preview = _compact_preview(command)
        else:
            try:
                command_preview = _compact_preview(" ".join(map(str, command)))
            except TypeError:
                command_preview = _compact_preview(str(command))
        last_error: Optional[str] = None
        started_mono = time.monotonic()
        budget_exhausted = False

        if self._qga_execute_first_enabled() and self._qga_client:
            try:
                result = self._qga_client.guest_exec(
                    "/bin/bash",
                    ["-lc", self._qga_shell_for_command(command, shell=shell)],
                    timeout=read_timeout,
                )
                logger.info("Command executed successfully via QGA")
                return result
            except Exception as e:
                last_error = str(e)
                logger.warning(
                    "QGA execute_command failed for %s: %s; falling back to HTTP /execute",
                    command_preview,
                    e,
                )
                self._close_qga_after_fallback("execute_command", e)
                if not self._qga_http_fallback_enabled():
                    raise

        payload = self._build_execute_payload(
            command,
            shell=shell,
            server_timeout_s=_server_execute_timeout_for_read_timeout(
                execute_timeout[1]
            ),
        )

        for attempt_idx in range(self.retry_times):
            remaining_s = _remaining_budget_s(started_mono, self.execute_total_budget_s)
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            try:
                response = self._http.post(
                    self.http_server + "/execute",
                    headers=_JSON_HEADERS,
                    data=payload,
                    timeout=_clip_timeout_to_budget(execute_timeout, remaining_s),
                )
                if response.status_code == 200:
                    logger.info("Command executed successfully")
                    return response.json()
                last_error = f"status={response.status_code}"
                logger.warning(
                    "Execute command attempt %d/%d failed. Status code: %d",
                    attempt_idx + 1,
                    self.retry_times,
                    response.status_code,
                )
                logger.info("Retrying to execute command.")
            except requests.exceptions.ReadTimeout:
                last_error = f"read timeout after {execute_timeout[1]:.0f}s"
                logger.warning(
                    "Command attempt %d/%d timed out after %.0fs: %s",
                    attempt_idx + 1,
                    self.retry_times,
                    execute_timeout[1],
                    command_preview,
                )
            except Exception as e:
                last_error = str(e)
                logger.warning(
                    "Execute command attempt %d/%d failed for %s: %s",
                    attempt_idx + 1,
                    self.retry_times,
                    self.http_server,
                    e,
                )
                logger.info("Retrying to execute command.")
            if not _sleep_with_budget(
                started_mono, self.execute_total_budget_s, self.retry_interval
            ):
                budget_exhausted = True
                break

        for recovery_idx in range(self.execute_recovery_attempts):
            remaining_s = _remaining_budget_s(started_mono, self.execute_total_budget_s)
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            logger.info(
                "Execute recovery attempt %d/%d (waiting %.0fs for server recovery)...",
                recovery_idx + 1,
                self.execute_recovery_attempts,
                self.execute_recovery_interval,
            )
            if not _sleep_with_budget(
                started_mono,
                self.execute_total_budget_s,
                self.execute_recovery_interval,
            ):
                budget_exhausted = True
                break
            remaining_s = _remaining_budget_s(started_mono, self.execute_total_budget_s)
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            try:
                response = self._http.post(
                    self.http_server + "/execute",
                    headers=_JSON_HEADERS,
                    data=self._build_execute_payload(
                        command,
                        shell=shell,
                        server_timeout_s=_server_execute_timeout_for_read_timeout(
                            self.execute_recovery_timeout[1]
                        ),
                    ),
                    timeout=_clip_timeout_to_budget(
                        self.execute_recovery_timeout, remaining_s
                    ),
                )
                if response.status_code == 200:
                    logger.info(
                        "Execute recovery succeeded on attempt %d/%d",
                        recovery_idx + 1,
                        self.execute_recovery_attempts,
                    )
                    return response.json()
                last_error = f"recovery status={response.status_code}"
            except Exception as e:
                last_error = str(e)
                logger.debug(
                    "Execute recovery attempt %d failed: %s",
                    recovery_idx + 1,
                    e,
                )

        if budget_exhausted:
            logger.warning(
                "Command budget exhausted after %.1fs for %s",
                self.execute_total_budget_s,
                command_preview,
            )

        logger.error(
            "Failed to execute command after retries. Command: %s. Last error: %s",
            command_preview,
            last_error or "<unknown>",
        )
        self.log_last_guest_memory_snapshot(
            "Command execution failed; latest guest RAM snapshot"
        )
        return None

    def close_connections(self) -> None:
        """Drop any pooled HTTP connections to the VM.

        Call after loadvm — QEMU restores the VM's full network state
        (including the SLiRP TCP layer), which can invalidate host-side
        sockets sitting in urllib3 connection pools.

        Strategy: find every live TCP connection to this VM's host:port
        and RST it via socket-level shutdown, then do a throwaway HTTP
        HEAD with ``Connection: close`` to flush any stale pool entries.

        Also actively kill FIN-WAIT-2 sockets targeting this VM's port.
        After loadvm, the guest TCP stack is restored to the snapshot —
        it will never ACK host-side FINs from pre-loadvm connections.
        With rapid loadvm cycles (every ~10s in GT-Rollout), these pile
        up and can exhaust QEMU's SLiRP connection table (observed at
        26-32 stale FIN-WAIT-2 sockets before VM becomes unreachable).
        """
        try:
            port = int(self.http_server.rsplit(":", 1)[1])
        except Exception:
            return

        # Diagnostic: count FIN-WAIT-2 sockets for this port.
        _rst_fin_wait2_sockets(port)

        # Destroy the current HTTP session and create a fresh one.
        # urllib3 keeps sockets alive in its connection pool; session.close()
        # forces all pooled sockets to close.  With SO_LINGER(0) from
        # _RSTAdapter, the close sends RST instead of FIN — preventing
        # FIN-WAIT-2 buildup after loadvm (guest TCP stack is restored to
        # snapshot and will never ACK host-side FINs).
        try:
            self._http.close()
        except Exception:
            pass
        self._http = _make_rst_session()

    def get_accessibility_tree(self) -> Optional[str]:
        """
        Gets the accessibility tree from the server. None -> no accessibility tree or unexpected error.
        """
        return self._request_with_retries(
            "GET",
            "/accessibility",
            operation="get the accessibility tree",
            success_message="Got accessibility tree successfully",
            transform=lambda response: response.json()["AT"],
        )

    def get_terminal_output(self) -> Optional[str]:
        """
        Gets the terminal output from the server. None -> no terminal output or unexpected error.
        """
        return self._request_with_retries(
            "GET",
            "/terminal",
            operation="get the terminal output",
            success_message="Got terminal output successfully",
            transform=lambda response: response.json()["output"],
        )

    def get_file(self, file_path: str) -> Optional[bytes]:
        """
        Gets a file from the server.
        """
        if self._qga_execute_first_enabled() and self._qga_client:
            try:
                if hasattr(self._qga_client, "read_file"):
                    content = self._qga_client.read_file(
                        file_path,
                        timeout=float(self.execute_timeout[1]),
                    )
                    logger.info(
                        "File downloaded successfully via QGA guest-file-read (%d bytes)",
                        len(content),
                    )
                    return content

                quoted_path = shlex.quote(file_path)
                result = self._qga_client.guest_exec(
                    "/bin/bash",
                    [
                        "-lc",
                        (
                            f"p={quoted_path}; "
                            'if [ ! -f "$p" ]; then exit 44; fi; '
                            'base64 -w 0 -- "$p"'
                        ),
                    ],
                    timeout=float(self.execute_timeout[1]),
                )
                returncode = int(result.get("returncode", 0))
                if returncode == 0:
                    content = base64.b64decode(
                        (result.get("output") or "").strip(),
                        validate=True,
                    )
                    logger.info("File downloaded successfully via QGA")
                    return content
                if returncode == 44:
                    logger.error(
                        "Failed to get file via QGA. File not found (path: %s)",
                        file_path,
                    )
                    return None
                raise RuntimeError(
                    "QGA file read failed "
                    f"(returncode={returncode}, stderr={result.get('error', '')!r})"
                )
            except Exception as e:
                logger.warning(
                    "QGA get_file failed for %s: %s; falling back to HTTP /file",
                    file_path,
                    e,
                )
                self._close_qga_after_fallback("get_file", e)
                if not self._qga_http_fallback_enabled():
                    raise

        for _ in range(self.retry_times):
            try:
                response = self._http.post(
                    self.http_server + "/file", data={"file_path": file_path}
                )
                if response.status_code == 200:
                    logger.info("File downloaded successfully")
                    return response.content
                if response.status_code == 404:
                    # File not found; retrying won't create it
                    logger.error(
                        "Failed to get file. Status code: 404 (path: %s)", file_path
                    )
                    return None
                logger.error(
                    "Failed to get file. Status code: %d (path: %s)",
                    response.status_code,
                    file_path,
                )
                logger.info("Retrying to get file.")
            except Exception as e:
                logger.error("An error occurred while trying to get the file: %s", e)
                logger.info("Retrying to get file.")
            time.sleep(self.retry_interval)

        logger.error("Failed to get file (path: %s).", file_path)
        return None

    def execute_python_command(self, command: str) -> Optional[Dict[str, Any]]:
        """
        Executes a python command on the server.
        It can be used to execute the pyautogui commands, or... any other python command. who knows?
        """
        original_command = command
        command, used_terminal_hotkey_wrapper = _maybe_wrap_terminal_hotkey(command)
        # command_list = ["python", "-c", self.pkgs_prefix.format(command=command)]
        command_list = ["python", "-c", self.pkgs_prefix.format(command=command)]
        execute_timeout = _python_command_timeout(command, self.execute_timeout)
        command_preview = _compact_preview(original_command)
        last_error: Optional[str] = None
        started_mono = time.monotonic()
        budget_exhausted = False
        if used_terminal_hotkey_wrapper:
            logger.info(
                "Executing Ctrl+Alt+T with stable key-release/interval sequence"
            )

        if self._qga_execute_first_enabled() and self._qga_client:
            try:
                result = self._qga_client.execute_python(
                    self.pkgs_prefix.format(command=command),
                    timeout=float(execute_timeout[1]),
                )
                logger.info("Command executed successfully via QGA")
                return result
            except Exception as e:
                last_error = str(e)
                logger.warning(
                    "QGA execute failed for %s: %s; falling back to HTTP /execute",
                    command_preview,
                    e,
                )
                self._close_qga_after_fallback("execute_python_command", e)
                if not self._qga_http_fallback_enabled():
                    raise

        for attempt_idx in range(self.retry_times):
            remaining_s = _remaining_budget_s(started_mono, self.execute_total_budget_s)
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            try:
                response = self._http.post(
                    self.http_server + "/execute",
                    headers=_JSON_HEADERS,
                    data=self._build_execute_payload(
                        command_list,
                        server_timeout_s=_server_execute_timeout_for_read_timeout(
                            execute_timeout[1]
                        ),
                    ),
                    timeout=_clip_timeout_to_budget(execute_timeout, remaining_s),
                )
                if response.status_code == 200:
                    logger.info("Command executed successfully")
                    return response.json()
                else:
                    last_error = f"status={response.status_code}"
                    logger.warning(
                        "Execute command attempt %d/%d failed. Status code: %d",
                        attempt_idx + 1,
                        self.retry_times,
                        response.status_code,
                    )
                    logger.info("Retrying to execute command.")
            except requests.exceptions.ReadTimeout:
                last_error = f"read timeout after {execute_timeout[1]:.0f}s"
                logger.warning(
                    "Python command attempt %d/%d timed out after %.0fs: %s",
                    attempt_idx + 1,
                    self.retry_times,
                    execute_timeout[1],
                    command_preview,
                )
            except Exception as e:
                last_error = str(e)
                logger.warning(
                    "Execute command attempt %d/%d failed for %s: %s",
                    attempt_idx + 1,
                    self.retry_times,
                    self.http_server,
                    e,
                )
                logger.info("Retrying to execute command.")
            if not _sleep_with_budget(
                started_mono, self.execute_total_budget_s, self.retry_interval
            ):
                budget_exhausted = True
                break

        for recovery_idx in range(self.execute_recovery_attempts):
            remaining_s = _remaining_budget_s(started_mono, self.execute_total_budget_s)
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            logger.info(
                "Execute recovery attempt %d/%d (waiting %.0fs for server recovery)...",
                recovery_idx + 1,
                self.execute_recovery_attempts,
                self.execute_recovery_interval,
            )
            if not _sleep_with_budget(
                started_mono,
                self.execute_total_budget_s,
                self.execute_recovery_interval,
            ):
                budget_exhausted = True
                break
            remaining_s = _remaining_budget_s(started_mono, self.execute_total_budget_s)
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            try:
                response = self._http.post(
                    self.http_server + "/execute",
                    headers=_JSON_HEADERS,
                    data=self._build_execute_payload(
                        command_list,
                        server_timeout_s=_server_execute_timeout_for_read_timeout(
                            self.execute_recovery_timeout[1]
                        ),
                    ),
                    timeout=_clip_timeout_to_budget(
                        self.execute_recovery_timeout, remaining_s
                    ),
                )
                if response.status_code == 200:
                    logger.info(
                        "Execute recovery succeeded on attempt %d/%d",
                        recovery_idx + 1,
                        self.execute_recovery_attempts,
                    )
                    return response.json()
                last_error = f"recovery status={response.status_code}"
            except Exception as e:
                last_error = str(e)
                logger.debug(
                    "Execute recovery attempt %d failed: %s",
                    recovery_idx + 1,
                    e,
                )

        if budget_exhausted:
            logger.warning(
                "Python command budget exhausted after %.1fs for %s",
                self.execute_total_budget_s,
                command_preview,
            )

        logger.error(
            "Failed to execute command after retries. Command: %s. Last error: %s",
            command_preview,
            last_error or "<unknown>",
        )
        self.log_last_guest_memory_snapshot(
            "Python command execution failed; latest guest RAM snapshot"
        )
        return None

    def run_python_script(self, script: str) -> Optional[Dict[str, Any]]:
        """
        Executes a python script on the server.
        """
        script = _inject_pyautogui_input_patch(script)

        if self._qga_execute_first_enabled() and self._qga_client:
            try:
                result = self._qga_client.execute_python(
                    script,
                    timeout=float(self.execute_timeout[1]),
                )
                logger.info("Python script executed successfully via QGA")
                return result
            except Exception as e:
                logger.warning("QGA run_python_script failed: %s", e)
                self._close_qga_after_fallback("run_python_script", e)
                if not self._qga_http_fallback_enabled():
                    raise

        payload = json.dumps({"code": script})

        for _ in range(self.retry_times):
            try:
                response = self._http.post(
                    self.http_server + "/run_python",
                    headers=_JSON_HEADERS,
                    data=payload,
                    timeout=90,
                )
                if response.status_code == 200:
                    return response.json()
                else:
                    return {
                        "status": "error",
                        "message": "Failed to execute command.",
                        "output": None,
                        "error": response.json()["error"],
                    }
            except requests.exceptions.ReadTimeout:
                break
            except Exception:
                logger.error(
                    "An error occurred while trying to execute the command: %s",
                    traceback.format_exc(),
                )
                logger.info("Retrying to execute command.")
            time.sleep(self.retry_interval)

        logger.error("Failed to execute command.")
        return {
            "status": "error",
            "message": "Failed to execute command.",
            "output": "",
            "error": "Retry limit reached.",
        }

    def run_bash_script(
        self, script: str, timeout: int = 30, working_dir: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Executes a bash script on the server.

        :param script: The bash script content (can be multi-line)
        :param timeout: Execution timeout in seconds (default: 30)
        :param working_dir: Working directory for script execution (optional)
        :return: Dictionary with status, output, error, and returncode, or None if failed
        """
        if self._qga_execute_first_enabled() and self._qga_client:
            try:
                command = script
                if working_dir:
                    command = f"cd {shlex.quote(working_dir)} && {script}"
                result = self._qga_client.guest_exec(
                    "/bin/bash",
                    ["-lc", command],
                    timeout=float(timeout),
                )
                logger.info(
                    "Bash script executed successfully via QGA with return code: %d",
                    result.get("returncode", -1),
                )
                return {
                    "status": "success" if result.get("returncode") == 0 else "error",
                    **result,
                }
            except Exception as e:
                logger.warning("QGA run_bash_script failed: %s", e)
                self._close_qga_after_fallback("run_bash_script", e)
                if not self._qga_http_fallback_enabled():
                    raise

        payload = json.dumps(
            {"script": script, "timeout": timeout, "working_dir": working_dir}
        )

        for _ in range(self.retry_times):
            try:
                response = self._http.post(
                    self.http_server + "/run_bash_script",
                    headers=_JSON_HEADERS,
                    data=payload,
                    timeout=timeout + 100,  # Add buffer to HTTP timeout
                )
                if response.status_code == 200:
                    result = response.json()
                    logger.info(
                        "Bash script executed successfully with return code: %d",
                        result.get("returncode", -1),
                    )
                    return result
                else:
                    logger.error(
                        "Failed to execute bash script. Status code: %d, response: %s",
                        response.status_code,
                        response.text,
                    )
                    logger.info("Retrying to execute bash script.")
            except requests.exceptions.ReadTimeout:
                logger.error("Bash script execution timed out")
                return {
                    "status": "error",
                    "output": "",
                    "error": f"Script execution timed out after {timeout} seconds",
                    "returncode": -1,
                }
            except Exception as e:
                logger.error(
                    "An error occurred while trying to execute the bash script: %s", e
                )
                logger.info("Retrying to execute bash script.")
            time.sleep(self.retry_interval)

        logger.error(
            "Failed to execute bash script after %d retries.", self.retry_times
        )
        return {
            "status": "error",
            "output": "",
            "error": f"Failed to execute bash script after {self.retry_times} retries",
            "returncode": -1,
        }
