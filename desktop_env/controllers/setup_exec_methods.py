from __future__ import annotations

import hashlib
import re

from desktop_env.controllers.setup import *
from desktop_env.controllers.setup import (
    _DIRECT_CONNECTION_PROXIES,
    _chrome_force_us_url_if_redirected,
    _compute_dhash,
    _connect_chrome_cdp,
    _is_benign_recording_start_response,
    _is_benign_setup_returncode,
    _proxies_for_url,
    _resolve_host_for_cdp,
    _safe_sync_playwright,
    _setup_adaptive_settle,
    _stabilize_terminal_hotkey_command,
    _wait_for_chrome_cdp_ready,
)
from desktop_env.qga_policy import qga_allowed_for_current_mode


_PROXY_URL_CREDENTIALS_RE = re.compile(
    r"(?P<prefix>\bhttps?://)[^/@\s\"']+:[^/@\s\"']+@"
)
_UPSTREAM_PROXY_CREDENTIALS_RE = re.compile(
    r"(?P<prefix>\bUpstream\s+\S+\s+)[^@\s\"']+@"
)


def _redact_command_credentials(command_text: str) -> str:
    command_text = _PROXY_URL_CREDENTIALS_RE.sub(r"\g<prefix><redacted>@", command_text)
    return _UPSTREAM_PROXY_CREDENTIALS_RE.sub(r"\g<prefix><redacted>@", command_text)


def _launch_setup(
    self,
    command: Union[str, List[str]],
    shell: bool = False,
    wait_for_cdp: bool = False,
):
    if not command:
        raise Exception("Empty command to launch.")

    if not shell and isinstance(command, str) and len(shlex.split(command)) > 1:
        logger.warning(
            "Command should be a list of strings. Now it is a string. Will split it by space."
        )
        command = shlex.split(command)

    def _guess_cmd_name(cmd: Union[str, List[str]], shell_flag: bool) -> str:
        if isinstance(cmd, list):
            return cmd[0] if cmd else ""
        # When shell=True, commands can start with VAR=... prefixes.
        parts = shlex.split(cmd)
        if not shell_flag:
            return parts[0] if parts else ""
        for p in parts:
            if "=" in p and not p.startswith(("/", "./")):
                # Likely an env assignment like FOO=bar
                continue
            return p
        return parts[0] if parts else ""

    def _contains_proxy_flag(cmd: Union[str, List[str]]) -> bool:
        if isinstance(cmd, list):
            return any(
                item.startswith("--proxy-pac-url=")
                or item.startswith("--proxy-server=")
                for item in cmd
            )
        return ("--proxy-pac-url=" in cmd) or ("--proxy-server=" in cmd)

    def _append_flag_if_missing(cmd: Union[str, List[str]], flag: str):
        if isinstance(cmd, list):
            if flag not in cmd:
                cmd.append(flag)
            return cmd
        if flag not in cmd:
            return f"{cmd} {flag}"
        return cmd

    # When launching Chrome/Chromium, add flags to suppress "Chrome didn't shut down correctly" / "Restore pages?" dialog
    cmd_name = _guess_cmd_name(command, shell)
    cmd_basename = os.path.basename(cmd_name)
    is_chrome_cmd = cmd_basename in CHROME_COMMAND_NAMES
    # if cmd_name in ("google-chrome", "chromium", "chromium-browser") and isinstance(
    #     command, list
    # ):
    # if "--disable-session-crashed-bubble" not in command:
    #     command.append("--disable-session-crashed-bubble")
    # if "--disable-features=InfiniteSessionRestore" not in command:
    #     command.append("--disable-features=InfiniteSessionRestore")

    if is_chrome_cmd:
        # Always add anti-bot + background-suppression flags (no proxy cost).
        for flag in CHROME_ANTI_BOT_FLAGS:
            command = _append_flag_if_missing(command, flag)

        if self.use_proxy:
            full_proxy_task = task_uses_full_chrome_proxy(
                getattr(self, "task_id", None)
            )
            if not _contains_proxy_flag(command):
                if USE_CHROME_PAC_PROXY_MODE:
                    # Mirror the managed policy so routing stays PAC-driven even
                    # if the policy fails to load. --proxy-server here would
                    # send ALL traffic through the residential upstream whenever
                    # the policy breaks (the 2026-07 DataImpulse cost blowout).
                    # The uploaded PAC already selects full-proxy vs cost-saving
                    # content per task.
                    command = _append_flag_if_missing(
                        command, f"--proxy-pac-url={PROXY_PAC_HTTP_URL}"
                    )
                else:
                    command = _append_flag_if_missing(command, CHROME_PROXY_SERVER_FLAG)
                    if not full_proxy_task and CHROME_PROXY_BYPASS_FLAG:
                        command = _append_flag_if_missing(
                            command, CHROME_PROXY_BYPASS_FLAG
                        )
            if USE_CHROME_PAC_PROXY_MODE:
                proxy_mode_desc = (
                    "PAC via HTTP, full external proxy content"
                    if full_proxy_task
                    else "PAC via HTTP, cost-saving content"
                )
            else:
                proxy_mode_desc = (
                    "full external proxy"
                    if full_proxy_task
                    else "proxy-server + bypass-list"
                )
            logger.info(
                "Chrome launch in proxy mode (%s): %s",
                proxy_mode_desc,
                command,
            )
        else:
            logger.info("Chrome launch with anti-bot flags (no proxy): %s", command)

    # For VLC tasks, ensure the HTTP interface is available so evaluators can fetch /requests/status.xml.
    # This is required because the metric getter polls http://<vm_ip>:<vlc_port>/requests/status.xml.
    if cmd_name in ("vlc", "cvlc"):
        vlc_http_flags = (
            "--extraintf http "
            "--http-host 0.0.0.0 "
            "--http-port 8080 "
            "--http-password password"
        )
        if isinstance(command, list):
            if "--extraintf" not in command and "http" not in command:
                command.extend(vlc_http_flags.split())
        else:
            if "--extraintf" not in command and "http-password" not in command:
                command = f"{command} {vlc_http_flags}"
    payload = json.dumps({"command": command, "shell": shell})
    headers = {"Content-Type": "application/json"}

    try:
        logger.info("REQUEST ADDRESS: %s", self.http_server + "/setup" + "/launch")
        response = requests.post(
            self.http_server + "/setup" + "/launch", headers=headers, data=payload
        )
        if response.status_code == 200:
            logger.info("Command executed successfully")
            if wait_for_cdp:
                _wait_for_chrome_cdp_ready(self.vm_ip, self.chromium_port)
            # Wait for Chrome/Chromium window to appear before setup is considered complete.
            elif is_chrome_cmd:
                wait_seconds = int(os.environ.get("CHROME_LAUNCH_WAIT_SECONDS", "5"))
                logger.info(
                    "Waiting %ds for Chrome window to appear before continuing setup.",
                    wait_seconds,
                )
                time.sleep(wait_seconds)
        else:
            logger.error("Failed to launch application. Status code: %s", response.text)
            if wait_for_cdp:
                raise RuntimeError(
                    f"Failed to launch CDP application: HTTP {response.status_code}"
                )
    except requests.exceptions.RequestException as e:
        logger.error("An error occurred while trying to send the request: %s", e)
        if wait_for_cdp:
            raise


def _configure_chrome_proxy_policy(
    self, client_password: str = "", enable: bool = True
) -> None:
    """Configure managed Chrome policy so manual launches still follow the PAC.

    The policy JSON is uploaded as a file and sudo-installed into the managed
    policy dirs. Never inline the JSON in a double-quoted ``bash -c`` string:
    bash strips the JSON's own double quotes, Chrome rejects the mangled file
    silently, and every Chrome falls back to the --proxy-server flag (full
    residential proxy — the 2026-07 DataImpulse cost blowout).
    """
    if enable:
        policy_local = None
        try:
            policy_content = json.loads(CHROME_PROXY_POLICY_CONTENT)
            if task_uses_scholar_chrome_proxy(getattr(self, "task_id", None)):
                policy_content.update(
                    {
                        "DefaultSearchProviderEnabled": True,
                        "DefaultSearchProviderName": "DuckDuckGo HTML",
                        "DefaultSearchProviderSearchURL": (
                            "https://html.duckduckgo.com/html/?q={searchTerms}"
                        ),
                    }
                )
            policy_payload = json.dumps(policy_content, sort_keys=True)
            expected_policy_sha256 = hashlib.sha256(
                policy_payload.encode("utf-8")
            ).hexdigest()
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", delete=False, encoding="utf-8"
            ) as f:
                f.write(policy_payload)
                policy_local = f.name
            self._upload_file_setup(
                [{"local_path": policy_local, "path": CHROME_PROXY_POLICY_VM_TMP}]
            )
        finally:
            if policy_local and os.path.exists(policy_local):
                try:
                    os.unlink(policy_local)
                except Exception:
                    pass
        for policy_path in CHROME_PROXY_POLICY_PATHS:
            policy_dir = os.path.dirname(policy_path)
            command = (
                f"echo '{client_password}' | sudo -S bash -c "
                f"'mkdir -p {policy_dir} && "
                f"install -m 644 {CHROME_PROXY_POLICY_VM_TMP} {policy_path}'"
            )
            self._execute_setup([command], shell=True)
        # Fail loudly unless the installed policy is the exact JSON generated
        # for this task. Valid but stale policy can silently select wrong PAC
        # routing or omit the Scholar default-search settings.
        verify_cmd = (
            f"echo '{expected_policy_sha256}  {CHROME_PROXY_POLICY_PATHS[0]}' "
            "| sha256sum -c - >/dev/null"
            f" && python3 -c \"import json; json.load(open('{CHROME_PROXY_POLICY_PATHS[0]}'))\""
            " && echo POLICY_JSON_OK"
        )
        result = self._execute_setup([verify_cmd], shell=True) or {}
        combined = f"{result.get('output', '')}{result.get('error', '')}"
        if "POLICY_JSON_OK" not in combined:
            raise RuntimeError(
                f"Chrome proxy policy at {CHROME_PROXY_POLICY_PATHS[0]} does not match "
                "the task policy or is not valid JSON; "
                f"PAC routing would be silently disabled. Verify output: {combined[:300]}"
            )
    else:
        for policy_path in CHROME_PROXY_POLICY_PATHS:
            command = f"echo '{client_password}' | sudo -S rm -f {policy_path} 2>/dev/null || true"
            self._execute_setup([command], shell=True)


def _replace_screen_env_in_command(
    self, command: Union[str, List[str]]
) -> Union[str, List[str]]:
    """Replace {CLIENT_PASSWORD}, {SCREEN_WIDTH}, etc. placeholders in command."""
    password = self.client_password
    width = self.screen_width
    height = self.screen_height
    width_half = str(width // 2)
    height_half = str(height // 2)
    if isinstance(command, str):
        return (
            command.replace("{CLIENT_PASSWORD}", password)
            .replace("{SCREEN_WIDTH_HALF}", width_half)
            .replace("{SCREEN_HEIGHT_HALF}", height_half)
            .replace("{SCREEN_WIDTH}", str(width))
            .replace("{SCREEN_HEIGHT}", str(height))
        )
    return [
        item.replace("{CLIENT_PASSWORD}", password)
        .replace("{SCREEN_WIDTH_HALF}", width_half)
        .replace("{SCREEN_HEIGHT_HALF}", height_half)
        .replace("{SCREEN_WIDTH}", str(width))
        .replace("{SCREEN_HEIGHT}", str(height))
        for item in command
    ]


@staticmethod
def _command_to_log_string(command: Union[str, List[str]]) -> str:
    if isinstance(command, str):
        command_text = command
    else:
        command_text = " ".join(str(item) for item in command)
    return _redact_command_credentials(command_text)


@staticmethod
def _looks_like_ctrl_s_hotkey(command: Union[str, List[str]]) -> bool:
    return bool(CTRL_S_HOTKEY_PATTERN.search(_command_to_log_string(command)))


@staticmethod
def _stabilize_terminal_hotkey_in_setup_command(
    command: Union[str, List[str]],
) -> Tuple[Union[str, List[str]], bool]:
    if isinstance(command, str):
        return _stabilize_terminal_hotkey_command(command)

    changed = False
    stabilized: List[Any] = []
    for item in command:
        if isinstance(item, str):
            new_item, item_changed = _stabilize_terminal_hotkey_command(item)
            stabilized.append(new_item)
            changed = changed or item_changed
        else:
            stabilized.append(item)
    return stabilized, changed


# Map of requested window name → additional title patterns that indicate a match.
# E.g. "Terminal" windows often have titles like "user@host: ~/dir".
_WINDOW_TITLE_PATTERNS = {
    "terminal": [
        r"@.*:.*~",  # "user@host: ~" or "user@host: ~/path"
        r"@.*:\s*/",  # "user@host: /some/path"
    ],
}


@staticmethod
def _window_focus_matches_expected(
    expected_window_name: str,
    focused_window_title: str,
    strict: bool,
) -> bool:
    if strict:
        return focused_window_title == expected_window_name
    if expected_window_name.lower() in focused_window_title.lower():
        return True
    # Check known title patterns for this window name
    patterns = _WINDOW_TITLE_PATTERNS.get(expected_window_name.lower(), [])
    for pat in patterns:
        if re.search(pat, focused_window_title):
            return True
    return False


def _get_focused_window_class(self) -> Optional[str]:
    """Best-effort focused window WM_CLASS probe."""
    payload = json.dumps(
        {
            "command": [
                "bash",
                "-lc",
                "xdotool getwindowfocus getwindowclassname 2>/dev/null || true",
            ],
            "shell": False,
        }
    )
    headers = {"Content-Type": "application/json"}
    try:
        response = requests.post(
            self.http_server + "/setup" + "/execute",
            headers=headers,
            data=payload,
            timeout=10,
        )
        if response.status_code != 200:
            return None
        result: Dict[str, Any] = response.json()
        classname = (result.get("output") or "").strip()
        return classname if classname else None
    except Exception:
        return None


def _get_focused_window_title_for_logging(self) -> Optional[str]:
    """Best-effort focused window probe for postconfig diagnostics."""
    payload = json.dumps(
        {
            "command": [
                "bash",
                "-lc",
                "xdotool getwindowfocus getwindowname 2>/dev/null || true",
            ],
            "shell": False,
        }
    )
    headers = {"Content-Type": "application/json"}
    try:
        response = requests.post(
            self.http_server + "/setup" + "/execute",
            headers=headers,
            data=payload,
            timeout=10,
        )
        if response.status_code != 200:
            logger.warning(
                "Focused-window probe failed with non-200 response: %s %s",
                response.status_code,
                response.text,
            )
            return None
        result: Dict[str, Any] = response.json()
        title = (result.get("output") or "").strip()
        if title:
            return title
        stderr_text = (result.get("error") or "").strip()
        if stderr_text:
            logger.debug("Focused-window probe stderr: %s", stderr_text)
        return None
    except Exception as e:
        logger.warning("Focused-window probe failed: %s", e)
        return None


def _list_vm_windows(self) -> List[str]:
    """Run wmctrl -l on the VM and return a list of window titles."""
    payload = json.dumps(
        {
            "command": ["bash", "-lc", "wmctrl -l 2>/dev/null || true"],
            "shell": False,
        }
    )
    headers = {"Content-Type": "application/json"}
    try:
        response = requests.post(
            self.http_server + "/setup/execute",
            headers=headers,
            data=payload,
            timeout=10,
        )
        if response.status_code != 200:
            return []
        result: Dict[str, Any] = response.json()
        output = (result.get("output") or "").strip()
        if not output:
            return []
        titles = []
        for line in output.splitlines():
            # wmctrl -l format: <window_id> <desktop> <host> <title...>
            parts = line.split(None, 3)
            if len(parts) >= 4:
                titles.append(parts[3])
        return titles
    except Exception as e:
        logger.debug("wmctrl -l probe failed: %s", e)
        return []


def _wmctrl_window_matches(self, window_name: str, strict: bool) -> bool:
    """Check if the target window exists in wmctrl window list."""
    titles = self._list_vm_windows()
    if not titles:
        return False
    for title in titles:
        if strict:
            if title == window_name:
                return True
        else:
            if window_name.lower() in title.lower():
                return True
    return False


def _setup_qga_execute_first() -> bool:
    if not qga_allowed_for_current_mode():
        return False
    return os.getenv("OSWORLD_QGA_EXECUTE_FIRST", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    } or os.getenv("OSWORLD_QGA_HOT_PATH", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    }


def _setup_qga_strict() -> bool:
    if not qga_allowed_for_current_mode():
        return False
    return os.getenv("OSWORLD_QGA_STRICT", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    } or os.getenv("OSWORLD_QGA_HOT_PATH", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    }


_QGA_USER_HOME = "/home/user"
_QGA_USER_PATH = (
    "/home/user/.local/bin:/usr/local/sbin:/usr/local/bin:"
    "/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
)


def _command_to_shell(command: Union[str, List[str]], shell: bool) -> str:
    if shell:
        if isinstance(command, str):
            return command
        return " ".join(str(item) for item in command)
    if isinstance(command, str):
        command = shlex.split(command)
    return " ".join(shlex.quote(str(item)) for item in command)


def _qga_user_shell_command(command: Union[str, List[str]], shell: bool) -> str:
    shell_command = (
        f"cd {shlex.quote(_QGA_USER_HOME)} && {_command_to_shell(command, shell)}"
    )
    quoted_command = shlex.quote(shell_command)
    user_env = (
        f"env DISPLAY=:0 XAUTHORITY={_QGA_USER_HOME}/.Xauthority "
        f"HOME={_QGA_USER_HOME} USER=user PATH={_QGA_USER_PATH}"
    )
    return (
        "if command -v runuser >/dev/null 2>&1 && id user >/dev/null 2>&1; then "
        f"exec runuser -u user -- {user_env} /bin/bash -lc {quoted_command}; "
        "else "
        f"exec {user_env} /bin/bash -lc {quoted_command}; "
        "fi"
    )


def _execute_setup_via_qga(
    self,
    command: Union[str, List[str]],
    shell: bool,
) -> Dict[str, Any]:
    qga = getattr(self, "_qga_client", None)
    if qga is None:
        raise RuntimeError("QGA setup execution requested but no QGA client is wired")
    timeout = float(os.getenv("OSWORLD_SETUP_QGA_EXEC_TIMEOUT", "120"))
    return qga.guest_exec(
        "/bin/bash",
        ["-lc", _qga_user_shell_command(command, shell)],
        timeout=timeout,
    )


def _execute_setup(
    self,
    command: Union[str, List[str]],
    stdout: str = "",
    stderr: str = "",
    shell: bool = False,
    until: Optional[Dict[str, Any]] = None,
):
    if not command:
        raise Exception("Empty command to launch.")

    until_cond: Dict[str, Any] = until or {}
    terminates: bool = False
    nb_failings = 0

    command = self._replace_screen_env_in_command(command)
    command, stabilized_terminal_hotkey = (
        self._stabilize_terminal_hotkey_in_setup_command(command)
    )
    command_for_log = self._command_to_log_string(command)
    if stabilized_terminal_hotkey:
        logger.info(
            "SETUP_EXECUTE: stabilized Ctrl+Alt+T with key-release/interval sequence"
        )
    is_ctrl_s_hotkey = self._looks_like_ctrl_s_hotkey(command)
    qga_execute_first = (
        _setup_qga_execute_first() and getattr(self, "_qga_client", None) is not None
    )
    focused_window_before = None
    if is_ctrl_s_hotkey and not qga_execute_first:
        focused_window_before = self._get_focused_window_title_for_logging()
        logger.info(
            "EVAL_SAVE_HOTKEY precheck: expected_window=%r strict=%s by_class=%s focused_window_before=%r command=%s",
            self._last_activate_window_name,
            self._last_activate_window_strict,
            self._last_activate_window_by_class,
            focused_window_before,
            command_for_log,
        )
    payload = json.dumps({"command": command, "shell": shell})
    headers = {"Content-Type": "application/json"}

    results: Optional[Dict[str, str]] = None
    if qga_execute_first:
        while not terminates:
            try:
                resp_json = _execute_setup_via_qga(self, command, shell)
                results = resp_json
                if stdout:
                    with open(os.path.join(self.cache_dir, stdout), "w") as f:
                        f.write(resp_json.get("output", ""))
                if stderr:
                    with open(os.path.join(self.cache_dir, stderr), "w") as f:
                        f.write(resp_json.get("error", ""))
                return_code = resp_json.get("returncode")
                if isinstance(return_code, int) and return_code != 0:
                    if _is_benign_setup_returncode(return_code, command_for_log):
                        logger.info(
                            "Best-effort cleanup command self-terminated after matching target process (%s): %s",
                            return_code,
                            command_for_log,
                        )
                    else:
                        logger.warning(
                            "Command returned non-zero return code (%s): %s",
                            return_code,
                            command_for_log,
                        )
                else:
                    logger.info(
                        "Command executed successfully via QGA: %s", command_for_log
                    )
            except Exception as e:
                logger.warning(
                    "QGA setup execute failed for %s: %s; falling back to HTTP /setup/execute",
                    command_for_log,
                    e,
                )
                if _setup_qga_strict():
                    raise
                break

            if len(until_cond) == 0:
                terminates = True
            elif results is not None:
                r = results
                terminates = (
                    "returncode" in until_cond
                    and r.get("returncode") == until_cond["returncode"]
                    or "stdout" in until_cond
                    and until_cond["stdout"] in r.get("output", "")
                    or "stderr" in until_cond
                    and until_cond["stderr"] in r.get("error", "")
                )
            if terminates:
                if is_ctrl_s_hotkey and EVAL_SAVE_EXTRA_WAIT_SECONDS > 0:
                    logger.info(
                        "EVAL_SAVE_HOTKEY settle wait: sleeping %.2fs after Ctrl+S dispatch",
                        EVAL_SAVE_EXTRA_WAIT_SECONDS,
                    )
                    time.sleep(EVAL_SAVE_EXTRA_WAIT_SECONDS)
                return results
            time.sleep(0.3)

    while not terminates:
        try:
            response = requests.post(
                self.http_server + "/setup" + "/execute",
                headers=headers,
                data=payload,
            )
            if response.status_code == 200:
                resp_json = response.json()
                results = resp_json
                if stdout:
                    with open(os.path.join(self.cache_dir, stdout), "w") as f:
                        f.write(resp_json["output"])
                if stderr:
                    with open(os.path.join(self.cache_dir, stderr), "w") as f:
                        f.write(resp_json["error"])
                return_code = resp_json.get("returncode")
                if isinstance(return_code, int) and return_code != 0:
                    if _is_benign_setup_returncode(return_code, command_for_log):
                        logger.info(
                            "Best-effort cleanup command self-terminated after matching target process (%s): %s",
                            return_code,
                            command_for_log,
                        )
                    else:
                        logger.warning(
                            "Command returned non-zero return code (%s): %s",
                            return_code,
                            command_for_log,
                        )
                else:
                    logger.info(
                        "Command executed successfully: %s",
                        command_for_log,
                    )
                if is_ctrl_s_hotkey:
                    focused_window_after = self._get_focused_window_title_for_logging()
                    expected_window = self._last_activate_window_name
                    focus_match_expected: Optional[bool] = None
                    if (
                        expected_window
                        and focused_window_before
                        and not self._last_activate_window_by_class
                    ):
                        focus_match_expected = self._window_focus_matches_expected(
                            expected_window,
                            focused_window_before,
                            self._last_activate_window_strict,
                        )
                    save_status = "unknown"
                    if isinstance(return_code, int) and return_code != 0:
                        save_status = "failed_nonzero_returncode"
                    elif focus_match_expected is True:
                        save_status = "likely_success"
                    elif focus_match_expected is False:
                        save_status = "likely_wrong_focus"
                    elif focused_window_before:
                        save_status = "likely_dispatched_focus_unverified"
                    else:
                        save_status = "unknown_focus"
                    logger.info(
                        "EVAL_SAVE_HOTKEY result: status=%s returncode=%r expected_window=%r strict=%s by_class=%s focused_window_before=%r focused_window_after=%r",
                        save_status,
                        return_code,
                        expected_window,
                        self._last_activate_window_strict,
                        self._last_activate_window_by_class,
                        focused_window_before,
                        focused_window_after,
                    )
                    if focus_match_expected is False:
                        logger.warning(
                            "EVAL_SAVE_HOTKEY focus mismatch: expected window %r but focused window before save was %r",
                            expected_window,
                            focused_window_before,
                        )
                    if EVAL_SAVE_EXTRA_WAIT_SECONDS > 0:
                        logger.info(
                            "EVAL_SAVE_HOTKEY settle wait: sleeping %.2fs after Ctrl+S dispatch",
                            EVAL_SAVE_EXTRA_WAIT_SECONDS,
                        )
                        time.sleep(EVAL_SAVE_EXTRA_WAIT_SECONDS)
            else:
                logger.error(
                    "Failed to launch application. Status code: %s", response.text
                )
                if is_ctrl_s_hotkey:
                    logger.error(
                        "EVAL_SAVE_HOTKEY result: status=failed_http_response expected_window=%r focused_window_before=%r command=%s response=%s",
                        self._last_activate_window_name,
                        focused_window_before,
                        command_for_log,
                        response.text,
                    )
                results = None
                nb_failings += 1
        except requests.exceptions.RequestException as e:
            logger.error("An error occurred while trying to send the request: %s", e)
            traceback.print_exc()
            if is_ctrl_s_hotkey:
                logger.error(
                    "EVAL_SAVE_HOTKEY result: status=request_exception expected_window=%r focused_window_before=%r command=%s error=%s",
                    self._last_activate_window_name,
                    focused_window_before,
                    command_for_log,
                    e,
                )

            results = None
            nb_failings += 1

        if len(until_cond) == 0:
            terminates = True
        elif results is not None:
            r: Dict[str, str] = results
            terminates = (
                "returncode" in until_cond
                and r["returncode"] == until_cond["returncode"]
                or "stdout" in until_cond
                and until_cond["stdout"] in r["output"]
                or "stderr" in until_cond
                and until_cond["stderr"] in r["error"]
            )
        terminates = terminates or nb_failings >= 5
        if not terminates:
            time.sleep(0.3)

    return results


def _execute_with_verification_setup(
    self,
    command: List[str],
    verification: Dict[str, Any] = None,
    max_wait_time: int = 10,
    check_interval: float = 1.0,
    shell: bool = False,
):
    """Execute command with verification of results

    Args:
        command: Command to execute
        verification: Dict with verification criteria:
            - window_exists: Check if window with this name exists
            - command_success: Execute this command and check if it succeeds
        max_wait_time: Maximum time to wait for verification
        check_interval: Time between verification checks
        shell: Whether to use shell
    """
    if not command:
        raise Exception("Empty command to launch.")

    verification = verification or {}

    payload = json.dumps(
        {
            "command": command,
            "shell": shell,
            "verification": verification,
            "max_wait_time": max_wait_time,
            "check_interval": check_interval,
        }
    )
    headers = {"Content-Type": "application/json"}

    try:
        response = requests.post(
            self.http_server + "/setup" + "/execute_with_verification",
            headers=headers,
            data=payload,
            timeout=max_wait_time + 10,
        )
        if response.status_code == 200:
            result = response.json()
            logger.info(
                "Command executed and verified successfully: %s -> %s",
                " ".join(command) if isinstance(command, list) else command,
                response.text,
            )
            return result
        else:
            logger.error(
                "Failed to execute with verification. Status code: %s",
                response.text,
            )
            raise Exception(f"Command verification failed: {response.text}")
    except requests.exceptions.RequestException as e:
        logger.error("An error occurred while trying to send the request: %s", e)
        traceback.print_exc()
        raise Exception(f"Request failed: {e}")


def _command_setup(self, command: List[str], **kwargs):
    self._execute_setup(command, **kwargs)


def _sleep_setup(self, seconds: float):
    time.sleep(seconds)


def _act_setup(self, action_seq: List[Union[Dict[str, Any], str]]):
    # TODO
    raise NotImplementedError()


def _replay_setup(self, trajectory: str):
    """
    Args:
        trajectory (str): path to the replay trajectory file
    """

    # TODO
    raise NotImplementedError()
