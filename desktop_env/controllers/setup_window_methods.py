from __future__ import annotations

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


def _setup_window_qga_enabled(self) -> bool:
    if not qga_allowed_for_current_mode():
        return False
    qga = getattr(self, "_qga_client", None)
    if qga is None:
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


def _qga_shell(self, command: str) -> Dict[str, Any]:
    return self._execute_setup(command, shell=True) or {}


def _qga_focused_window_title(self) -> Optional[str]:
    result = _qga_shell(
        self, "xdotool getwindowfocus getwindowname 2>/dev/null || true"
    )
    title = (result.get("output") or "").strip()
    return title or None


def _qga_focused_window_class(self) -> Optional[str]:
    result = _qga_shell(
        self, "xdotool getwindowfocus getwindowclassname 2>/dev/null || true"
    )
    classname = (result.get("output") or "").strip()
    return classname or None


def _qga_window_candidates(window_name: str) -> List[str]:
    candidates = [window_name]
    tokens = [
        t
        for t in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", window_name)
        if t.lower()
        not in {
            "the",
            "and",
            "media",
            "player",
            "file",
            "doc",
            "docx",
            "xlsx",
            "pptx",
            "pdf",
            "mp4",
            "mp3",
            "png",
            "jpg",
            "jpeg",
            "srt",
            "csv",
            "txt",
            "json",
            "html",
        }
    ]
    tokens.sort(key=len, reverse=True)
    for token in tokens:
        if token not in candidates:
            candidates.append(token)
    return candidates


def _activate_window_setup_via_qga(
    self,
    window_name: str,
    strict: bool,
    by_class: bool,
    retries: int,
    retry_interval: float,
) -> None:
    last_focus = None
    last_result: Dict[str, Any] = {}
    for attempt in range(1, retries + 1):
        commands: List[Tuple[str, bool]] = [(window_name, by_class)]
        if not by_class and not strict:
            commands.extend(
                (candidate, True) for candidate in _qga_window_candidates(window_name)
            )

        for candidate, class_match in commands:
            wmctrl_flag = "-x -a" if class_match else "-a"
            last_result = _qga_shell(
                self, f"wmctrl {wmctrl_flag} {shlex.quote(candidate)}"
            )
            if last_result.get("returncode") != 0:
                continue

            self._last_activate_window_name = window_name
            self._last_activate_window_strict = strict
            self._last_activate_window_by_class = by_class
            last_focus = _qga_focused_window_title(self)
            window_matched = bool(
                by_class
                or (
                    last_focus
                    and self._window_focus_matches_expected(
                        window_name, last_focus, strict
                    )
                )
            )
            if not window_matched and not strict and not by_class:
                wm_class = _qga_focused_window_class(self)
                window_matched = bool(
                    wm_class and window_name.lower() in wm_class.lower()
                )
            if window_matched:
                logger.info(
                    "ACTIVATE_WINDOW via QGA succeeded on attempt %d/%d",
                    attempt,
                    retries,
                )
                return

        if attempt < retries:
            if last_focus and len(last_focus) < 40 and last_focus != window_name:
                logger.info(
                    "ACTIVATE_WINDOW via QGA dismissing possible dialog %r with Escape",
                    last_focus,
                )
                try:
                    _qga_shell(
                        self,
                        "python3 -c \"import pyautogui; pyautogui.press('escape')\"",
                    )
                except Exception:
                    pass
            logger.warning(
                "ACTIVATE_WINDOW via QGA did not focus %r yet (focused=%r rc=%s), retrying in %.1fs (%d/%d)",
                window_name,
                last_focus,
                last_result.get("returncode"),
                retry_interval,
                attempt,
                retries,
            )
            time.sleep(retry_interval)

    if strict:
        raise Exception(
            f"Activate window strict mismatch after {retries} retries: expected {window_name!r}, got {last_focus!r}"
        )
    logger.warning(
        "ACTIVATE_WINDOW via QGA could not confirm focus for %r after %d retries (focused=%r rc=%s)",
        window_name,
        retries,
        last_focus,
        last_result.get("returncode"),
    )


def _activate_window_setup(
    self,
    window_name: str,
    strict: bool = False,
    by_class: bool = False,
    retries: int = 60,
    retry_interval: float = 2.0,
):
    if not window_name:
        raise Exception(f"Setup Open - Invalid path ({window_name}).")

    if _setup_window_qga_enabled(self):
        return _activate_window_setup_via_qga(
            self,
            window_name=window_name,
            strict=strict,
            by_class=by_class,
            retries=retries,
            retry_interval=retry_interval,
        )

    payload = json.dumps(
        {"window_name": window_name, "strict": strict, "by_class": by_class}
    )
    headers = {"Content-Type": "application/json"}

    for attempt in range(1, retries + 1):
        try:
            response = requests.post(
                self.http_server + "/setup" + "/activate_window",
                headers=headers,
                data=payload,
            )
            if response.status_code == 200:
                self._last_activate_window_name = window_name
                self._last_activate_window_strict = strict
                self._last_activate_window_by_class = by_class
                focused_window = self._get_focused_window_title_for_logging()
                logger.info(
                    "ACTIVATE_WINDOW attempt %d/%d: requested_window=%r strict=%s by_class=%s focused_window=%r",
                    attempt,
                    retries,
                    window_name,
                    strict,
                    by_class,
                    focused_window,
                )
                # Check if the window is actually focused
                window_matched = focused_window and (
                    by_class
                    or self._window_focus_matches_expected(
                        window_name, focused_window, strict
                    )
                )
                # Fallback: check WM_CLASS when title doesn't match (e.g.
                # GNOME Terminal title is "user@host: ~" not "Terminal")
                if not window_matched and not strict and not by_class:
                    wm_class = self._get_focused_window_class()
                    if wm_class and window_name.lower() in wm_class.lower():
                        window_matched = True
                        logger.info(
                            "ACTIVATE_WINDOW title mismatch but WM_CLASS=%r matches %r",
                            wm_class,
                            window_name,
                        )
                    elif not wm_class:
                        logger.debug(
                            "ACTIVATE_WINDOW WM_CLASS probe returned None for focused_window=%r",
                            focused_window,
                        )
                    else:
                        logger.debug(
                            "ACTIVATE_WINDOW WM_CLASS=%r does not contain %r",
                            wm_class,
                            window_name,
                        )
                # Fallback: when xdotool returns None (broken/unavailable),
                # use wmctrl -l to verify the window exists in the window list.
                if not window_matched and focused_window is None and not by_class:
                    wmctrl_match = self._wmctrl_window_matches(window_name, strict)
                    if wmctrl_match:
                        window_matched = True
                        logger.info(
                            "ACTIVATE_WINDOW xdotool returned None but wmctrl -l confirms window %r exists (strict=%s)",
                            window_name,
                            strict,
                        )
                    else:
                        available = self._list_vm_windows()
                        logger.warning(
                            "ACTIVATE_WINDOW xdotool=None and wmctrl fallback found no match for %r (strict=%s). Available windows: %r",
                            window_name,
                            strict,
                            available,
                        )
                if window_matched:
                    logger.info(
                        "ACTIVATE_WINDOW succeeded on attempt %d/%d",
                        attempt,
                        retries,
                    )
                    return
                # Window not focused yet — retry if we have attempts left
                if attempt < retries:
                    # If a short-titled dialog (e.g. "Validity", "Warning") is
                    # blocking, try pressing Escape to dismiss it before retrying.
                    if (
                        focused_window
                        and len(focused_window) < 40
                        and focused_window != window_name
                    ):
                        logger.info(
                            "ACTIVATE_WINDOW dismissing possible dialog %r with Escape",
                            focused_window,
                        )
                        try:
                            requests.post(
                                self.http_server + "/setup/execute",
                                headers=headers,
                                data=json.dumps(
                                    {
                                        "command": [
                                            "python3",
                                            "-c",
                                            "import pyautogui; pyautogui.press('escape')",
                                        ],
                                        "shell": False,
                                    }
                                ),
                                timeout=10,
                            )
                        except Exception:
                            pass
                    logger.warning(
                        "ACTIVATE_WINDOW window not focused yet (focused_window=%r), retrying in %.1fs (%d/%d)",
                        focused_window,
                        retry_interval,
                        attempt,
                        retries,
                    )
                    time.sleep(retry_interval)
                    continue
                # Last attempt — log warning but don't fail (preserve original behavior)
                logger.warning(
                    "ACTIVATE_WINDOW focus mismatch after %d retries: requested_window=%r strict=%s focused_window=%r",
                    retries,
                    window_name,
                    strict,
                    focused_window,
                )
                if strict:
                    raise Exception(
                        f"Activate window strict mismatch after {retries} retries: expected {window_name!r}, got {focused_window!r}"
                    )
            else:
                # 404/500 = server couldn't locate/activate the window
                # (wmctrl "Cannot find" → 404; wmctrl non-zero with empty
                # stderr → 500 "unknown error"). Under heavy concurrent-VM
                # load, gnome-terminal / LibreOffice / VS Code can take
                # well past the server's ~1s internal retry to appear in
                # the window list. Retry with the configured client-side
                # interval so the ~171s outer loop actually gets used.
                if response.status_code in (404, 500) and attempt < retries:
                    # Server runs `wmctrl -a <name>` which matches on the
                    # window TITLE only. wmctrl 1.07 returns rc=1 silently
                    # (empty stdout+stderr) when no window title matches —
                    # the server then bubbles that up as 500 "unknown
                    # error". For generic identifiers like "Terminal" the
                    # actual title is `user@host: ~`, so title-match can
                    # never succeed. Fall back to WM_CLASS match via
                    # `wmctrl -x -a` through the /execute endpoint — this
                    # matches `gnome-terminal-server.Gnome-terminal` for
                    # Terminal, `libreoffice.Writer` for LibreOffice, etc.
                    if not by_class and response.status_code in (404, 500):
                        # First: try `wmctrl -x -a <full_name>` — catches
                        # simple names like "Terminal" whose lowercase
                        # substring-matches gnome-terminal-server.Gnome-terminal.
                        # Then fall back to the most-distinctive alpha
                        # token extracted from the name (e.g. "VLC" from
                        # "video.mp4 - VLC media player") so composite
                        # names activate by the app's short WM_CLASS.
                        fallback_candidates: list[str] = [window_name]
                        try:
                            import re as _re

                            _tokens = [
                                t
                                for t in _re.findall(
                                    r"[A-Za-z][A-Za-z0-9]{2,}", window_name
                                )
                                if t.lower()
                                not in {
                                    "the",
                                    "and",
                                    "media",
                                    "player",
                                    "file",
                                    "doc",
                                    "docx",
                                    "xlsx",
                                    "pptx",
                                    "pdf",
                                    "mp4",
                                    "mp3",
                                    "png",
                                    "jpg",
                                    "jpeg",
                                    "srt",
                                    "csv",
                                    "txt",
                                    "json",
                                    "html",
                                }
                            ]
                            _tokens.sort(key=len, reverse=True)
                            for _t in _tokens:
                                if _t not in fallback_candidates:
                                    fallback_candidates.append(_t)
                        except Exception:
                            pass
                        matched_candidate = None
                        for candidate in fallback_candidates:
                            try:
                                fallback_cmd = (
                                    f"DISPLAY=:0 wmctrl -x -a {shlex.quote(candidate)}"
                                )
                                fb_resp = requests.post(
                                    self.http_server + "/setup/execute",
                                    headers=headers,
                                    data=json.dumps(
                                        {"command": fallback_cmd, "shell": True}
                                    ),
                                    timeout=10,
                                )
                                fb_body = fb_resp.json() if fb_resp.content else {}
                                if (
                                    fb_resp.status_code == 200
                                    and fb_body.get("returncode") == 0
                                ):
                                    matched_candidate = candidate
                                    break
                            except Exception as fb_err:
                                logger.debug(
                                    "ACTIVATE_WINDOW WM_CLASS fallback execute failed on %r: %s",
                                    candidate,
                                    fb_err,
                                )
                        if matched_candidate is not None:
                            self._last_activate_window_name = window_name
                            self._last_activate_window_strict = strict
                            self._last_activate_window_by_class = by_class
                            logger.info(
                                "ACTIVATE_WINDOW: title-match %d for %r; "
                                "WM_CLASS fallback (wmctrl -x -a %r) succeeded on attempt %d/%d",
                                response.status_code,
                                window_name,
                                matched_candidate,
                                attempt,
                                retries,
                            )
                            return
                    # Terminal-specific recovery: after ~6s of the title
                    # and WM_CLASS fallbacks both missing, retry Ctrl+Alt+T
                    # using the same stable key-release/interval sequence
                    # used by agent actions. This keeps the setup path on
                    # the GNOME shortcut mechanism instead of bypassing it
                    # with a direct gnome-terminal launch.
                    if (
                        attempt == 3
                        and not by_class
                        and window_name.strip().lower() == "terminal"
                    ):
                        try:
                            stable_hotkey, _ = _stabilize_terminal_hotkey_command(
                                "pyautogui.hotkey('ctrl', 'alt', 't')"
                            )
                            requests.post(
                                self.http_server + "/setup/execute",
                                headers=headers,
                                data=json.dumps(
                                    {
                                        "command": [
                                            "python",
                                            "-c",
                                            "import pyautogui; "
                                            "pyautogui.FAILSAFE = False; "
                                            f"{stable_hotkey}",
                                        ],
                                        "shell": False,
                                    }
                                ),
                                timeout=10,
                            )
                            logger.info(
                                "ACTIVATE_WINDOW: retried stable Ctrl+Alt+T for %r after WM_CLASS fallback also missed (attempt %d/%d)",
                                window_name,
                                attempt,
                                retries,
                            )
                        except Exception as spawn_err:
                            logger.debug(
                                "ACTIVATE_WINDOW: stable Ctrl+Alt+T retry failed: %s",
                                spawn_err,
                            )
                    logger.warning(
                        "ACTIVATE_WINDOW got %d for %r; window likely not open yet, retrying in %.1fs (%d/%d)",
                        response.status_code,
                        window_name,
                        retry_interval,
                        attempt,
                        retries,
                    )
                    time.sleep(retry_interval)
                    continue
                # 409 = server activated the window but focus went to another
                # window (e.g. a modal dialog the agent left open). Try pressing
                # Escape to dismiss the dialog, then retry on the next loop iter.
                if response.status_code == 409 and attempt < retries:
                    logger.info(
                        "ACTIVATE_WINDOW got 409 focus mismatch for %r; pressing Escape to dismiss possible dialog before retry %d/%d",
                        window_name,
                        attempt + 1,
                        retries,
                    )
                    try:
                        requests.post(
                            self.http_server + "/setup/execute",
                            headers=headers,
                            data=json.dumps(
                                {
                                    "command": [
                                        "python3",
                                        "-c",
                                        "import pyautogui; pyautogui.press('escape')",
                                    ],
                                    "shell": False,
                                }
                            ),
                            timeout=10,
                        )
                    except Exception:
                        pass
                    time.sleep(retry_interval)
                    continue
                self._last_activate_window_name = None
                self._last_activate_window_strict = False
                self._last_activate_window_by_class = False
                logger.error(
                    "Failed to activate window %r. Response: %s",
                    window_name,
                    response.text,
                )
                raise Exception(
                    f"Activate window failed for {window_name!r}: {response.status_code} {response.text}"
                )
        except requests.exceptions.RequestException as e:
            self._last_activate_window_name = None
            self._last_activate_window_strict = False
            self._last_activate_window_by_class = False
            logger.error("An error occurred while trying to send the request: %s", e)
            raise


def _close_window_setup(
    self, window_name: str, strict: bool = False, by_class: bool = False
):
    if not window_name:
        raise Exception(f"Setup Open - Invalid path ({window_name}).")

    if _setup_window_qga_enabled(self):
        wmctrl_flag = "-x -c" if by_class else "-c"
        result = _qga_shell(self, f"wmctrl {wmctrl_flag} {shlex.quote(window_name)}")
        if result.get("returncode") not in (0, None):
            logger.warning(
                "Close window via QGA returned rc=%s stderr=%r",
                result.get("returncode"),
                result.get("error", ""),
            )
        return

    payload = json.dumps(
        {"window_name": window_name, "strict": strict, "by_class": by_class}
    )
    headers = {"Content-Type": "application/json"}

    # send request to server to open file
    try:
        response = requests.post(
            self.http_server + "/setup" + "/close_window",
            headers=headers,
            data=payload,
        )
        if response.status_code == 200:
            logger.info("Command executed successfully")
        else:
            logger.error(
                f"Failed to close window {window_name}. Status code: %s",
                response.text,
            )
    except requests.exceptions.RequestException as e:
        logger.error("An error occurred while trying to send the request: %s", e)
