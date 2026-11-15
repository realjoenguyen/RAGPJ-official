import ctypes
import os
import platform
import shlex
import json
import subprocess, signal
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence
from typing import List, Dict, Tuple, Literal
import concurrent.futures

import Xlib
import lxml.etree
import pyautogui
import requests
import re
from PIL import Image, ImageGrab
from Xlib import display, X
from flask import Flask, request, jsonify, send_file, abort  # , send_from_directory
from lxml.etree import _Element

platform_name: str = platform.system()

if platform_name == "Linux":
    import pyatspi
    from pyatspi import Accessible, StateType, STATE_SHOWING
    from pyatspi import Action as ATAction
    from pyatspi import Component  # , Document
    from pyatspi import Text as ATText
    from pyatspi import Value as ATValue

    BaseWrapper = Any

elif platform_name == "Windows":
    from pywinauto import Desktop
    from pywinauto.base_wrapper import BaseWrapper
    import pywinauto.application
    import win32ui, win32gui

    Accessible = Any

elif platform_name == "Darwin":
    import plistlib

    import AppKit
    import ApplicationServices
    import Foundation
    import Quartz
    import oa_atomacos

    Accessible = Any
    BaseWrapper = Any

else:
    # Platform not supported
    Accessible = None
    BaseWrapper = Any

from pyxcursor import Xcursor

# todo: need to reformat and organize this whole file


TIMEOUT = 180

logger = None
recording_process = None
recording_path = (
    "/storage/recording.mp4" if os.path.isdir("/storage") else "/tmp/recording.mp4"
)
current_vnc_url = None
last_setup_failure_recording_path = None


def register_routes(app):
    global logger
    logger = app.logger

    @app.route("/setup/open_file", methods=["POST"])
    def open_file():
        data = request.json or {}
        path = data.get("path", None)
        norestore = data.get(
            "norestore", False
        )  # Sent by setup controller in debug mode
        wait_for_window = data.get("wait_for_window", True)
        logger.info(
            "open_file path=%s norestore=%s wait_for_window=%s (set OSWORLD_DEBUG_MODE=1 for norestore)",
            path,
            norestore,
            wait_for_window,
        )

        if not path:
            return "Path not supplied!", 400

        path_obj = Path(os.path.expandvars(os.path.expanduser(path)))

        # Check if it's a file path that exists
        is_file_path = path_obj.exists()

        # If it's not a file path, treat it as an application name/command
        if not is_file_path:
            # Check if it's a valid command by trying to find it in PATH
            if not shutil.which(path):
                return f"Application/file not found: {path}", 404

        try:
            if is_file_path:
                # Handle file opening
                if platform.system() == "Windows":
                    os.startfile(path_obj)
                else:
                    if platform.system() == "Linux":
                        # In debug mode (norestore=True): use --norestore for Office files to avoid "Document Recovery" dialog
                        suffix = path_obj.suffix.lower()
                        use_norestore = norestore and suffix in (
                            ".doc",
                            ".docx",
                            ".odt",
                            ".xls",
                            ".xlsx",
                            ".ods",
                            ".ppt",
                            ".pptx",
                            ".odp",
                        )
                        if use_norestore:
                            soffice = shutil.which("libreoffice") or shutil.which(
                                "soffice"
                            )
                            if soffice:
                                subprocess.Popen(
                                    [soffice, "--norestore", str(path_obj)]
                                )
                                logger.info(
                                    "Opened Office file with libreoffice --norestore (debug): %s",
                                    path_obj.name,
                                )
                            else:
                                subprocess.Popen(["xdg-open", str(path_obj)])
                        else:
                            subprocess.Popen(["xdg-open", str(path_obj)])
                    else:
                        open_cmd = (
                            "open" if platform.system() == "Darwin" else "xdg-open"
                        )
                        subprocess.Popen([open_cmd, str(path_obj)])
                file_name = path_obj.name
                file_name_without_ext, _ = os.path.splitext(file_name)
            else:
                # Handle application launching
                if platform.system() == "Windows":
                    subprocess.Popen([path])
                else:
                    subprocess.Popen([path])
                file_name = path
                file_name_without_ext = path

            if not wait_for_window:
                return "Open command issued successfully"

            # Wait for the file/application to open

            start_time = time.time()
            window_found = False
            last_diag_time = start_time

            while time.time() - start_time < TIMEOUT:
                os_name = platform.system()
                # Periodically log polling state so silent hangs are diagnosable.
                # Captures wmctrl output + whether soffice/libreoffice is alive.
                now = time.time()
                if now - last_diag_time >= 30:
                    last_diag_time = now
                    try:
                        wm_diag = subprocess.run(
                            ["wmctrl", "-l"],
                            capture_output=True,
                            text=True,
                            timeout=3,
                        ).stdout.strip()
                    except Exception as diag_err:
                        wm_diag = f"<wmctrl error: {diag_err}>"
                    try:
                        pgrep_diag = subprocess.run(
                            ["pgrep", "-af", "soffice|libreoffice|xdg-open"],
                            capture_output=True,
                            text=True,
                            timeout=3,
                        ).stdout.strip()
                    except Exception as diag_err:
                        pgrep_diag = f"<pgrep error: {diag_err}>"
                    logger.warning(
                        "open_file still waiting for %s after %.0fs. wmctrl -l:\n%s\nsoffice/libreoffice/xdg-open processes:\n%s",
                        file_name,
                        now - start_time,
                        wm_diag or "<no windows>",
                        pgrep_diag or "<no matching processes>",
                    )
                if os_name in ["Windows", "Darwin"]:
                    import pygetwindow as gw

                    # Check for window title containing file name or file name without extension
                    windows = gw.getWindowsWithTitle(file_name)
                    if not windows:
                        windows = gw.getWindowsWithTitle(file_name_without_ext)

                    if windows:
                        # To be more specific, we can try to activate it
                        windows[0].activate()
                        window_found = True
                        break
                elif os_name == "Linux":
                    try:
                        # Using wmctrl to list windows and check if any window title contains the filename
                        result = subprocess.run(
                            ["wmctrl", "-l"],
                            capture_output=True,
                            text=True,
                            check=True,
                            timeout=3,
                        )
                        window_list = result.stdout.strip().split("\n")
                        if not result.stdout.strip():
                            pass  # No windows, just continue waiting
                        else:
                            for window in window_list:
                                if (
                                    file_name in window
                                    or file_name_without_ext in window
                                ):
                                    # a window is found, now activate it
                                    window_id = window.split()[0]
                                    subprocess.run(
                                        ["wmctrl", "-i", "-a", window_id],
                                        check=True,
                                        timeout=3,
                                    )
                                    window_found = True
                                    break
                                # LibreOffice "Document Recovery" dialog blocks the doc window; dismiss it
                                parts = window.split(None, 3)
                                title = parts[3] if len(parts) > 3 else ""
                                if "Document Recovery" in title or (
                                    "Recovery" in title and "LibreOffice" in window
                                ):
                                    try:
                                        rec_id = parts[0]
                                        subprocess.run(
                                            ["wmctrl", "-i", "-a", rec_id],
                                            check=True,
                                            timeout=2,
                                        )
                                        time.sleep(0.5)
                                        pyautogui.press("escape")
                                        time.sleep(0.3)
                                        # "Discard" button opens confirmation; Alt+D then confirm "Yes"
                                        pyautogui.hotkey("alt", "d")
                                        time.sleep(0.7)
                                        # Second dialog: "Are you sure you want to discard...?" (No is default) → Tab to Yes, Enter
                                        pyautogui.press("tab")
                                        time.sleep(0.2)
                                        pyautogui.press("enter")
                                        time.sleep(0.3)
                                        logger.info(
                                            "Dismissed LibreOffice Document Recovery dialog (Escape + Alt+D + Yes)"
                                        )
                                    except Exception as e:
                                        logger.debug(
                                            "Could not dismiss recovery dialog: %s", e
                                        )
                            if window_found:
                                break
                    except (
                        subprocess.CalledProcessError,
                        FileNotFoundError,
                        subprocess.TimeoutExpired,
                    ):
                        # wmctrl might not be installed or the window manager isn't ready.
                        # We just log it once and let the main loop retry.
                        if "wmctrl_failed_once" not in locals():
                            logger.warning(
                                "wmctrl command is not ready, will keep retrying..."
                            )
                            wmctrl_failed_once = True
                        pass  # Let the outer loop retry

                time.sleep(1)

            if window_found:
                return "File opened and window activated successfully"
            else:
                return (
                    f"Failed to find window for {file_name} within {TIMEOUT} seconds.",
                    500,
                )

        except Exception as e:
            return f"Failed to open {path}. Error: {e}", 500

    @app.route("/setup/activate_window", methods=["POST"])
    def activate_window():
        data = request.json
        window_name = data.get("window_name", None)
        if not window_name:
            return "window_name required", 400
        strict: bool = data.get(
            "strict", False
        )  # compare case-sensitively and match the whole string
        by_class_name: bool = data.get("by_class", False)

        os_name = platform.system()

        if os_name == "Windows":
            import pygetwindow as gw

            if by_class_name:
                return (
                    "Get window by class name is not supported on Windows currently.",
                    500,
                )
            windows: List[gw.Window] = gw.getWindowsWithTitle(window_name)

            window: Optional[gw.Window] = None
            if len(windows) == 0:
                return "Window {:} not found (empty results)".format(window_name), 404
            elif strict:
                for wnd in windows:
                    if wnd.title == wnd:
                        window = wnd
                if window is None:
                    return "Window {:} not found (strict mode).".format(
                        window_name
                    ), 404
            else:
                window = windows[0]
            window.activate()

        elif os_name == "Darwin":
            import pygetwindow as gw

            if by_class_name:
                return (
                    "Get window by class name is not supported on macOS currently.",
                    500,
                )
            # Find the VS Code window
            windows = gw.getWindowsWithTitle(window_name)

            window: Optional[gw.Window] = None
            if len(windows) == 0:
                return "Window {:} not found (empty results)".format(window_name), 404
            elif strict:
                for wnd in windows:
                    if wnd.title == wnd:
                        window = wnd
                if window is None:
                    return "Window {:} not found (strict mode).".format(
                        window_name
                    ), 404
            else:
                window = windows[0]

            # Un-minimize the window and then bring it to the front
            window.unminimize()
            window.activate()

        elif os_name == "Linux":
            # Activate the requested window and verify focus to avoid silent false-success.
            wmctrl_flag = "-{:}{:}a".format(
                "x" if by_class_name else "", "F" if strict else ""
            )
            # WM_CLASS fallback flag: same flags as wmctrl_flag but with -x
            # (match by WM_CLASS instead of title). Used when title match
            # returns rc=1 — wmctrl 1.07 does that silently (empty stdout+
            # stderr) for generic names like "Terminal" whose actual window
            # title is `user@host: ~`.
            wmctrl_class_flag = "-x{:}a".format("F" if strict else "")
            retries = 5
            retry_delay_s = 0.2
            last_error_msg = None

            for attempt in range(1, retries + 1):
                wmctrl_result = subprocess.run(
                    ["wmctrl", wmctrl_flag, window_name],
                    capture_output=True,
                    text=True,
                )
                stderr_text = (wmctrl_result.stderr or "").strip()
                stdout_text = (wmctrl_result.stdout or "").strip()
                # Fallback: title match missed — try matching by WM_CLASS.
                # Skip when the caller explicitly asked for by_class (already
                # using WM_CLASS), and only re-run if there's no apparent
                # non-"not-found" error signal in stderr (keeps invalid-arg
                # and display-unreachable failures escalating as-is).
                if (
                    wmctrl_result.returncode != 0
                    and not by_class_name
                    and (
                        not stderr_text
                        or "Cannot find" in stderr_text
                        or stderr_text == ""
                    )
                ):
                    fallback = subprocess.run(
                        ["wmctrl", wmctrl_class_flag, window_name],
                        capture_output=True,
                        text=True,
                    )
                    if fallback.returncode == 0:
                        wmctrl_result = fallback
                        stderr_text = (fallback.stderr or "").strip()
                        stdout_text = (fallback.stdout or "").strip()
                        logger.info(
                            "activate_window: title match for %r failed (rc=1 empty); "
                            "WM_CLASS fallback (wmctrl -x -a) succeeded",
                            window_name,
                        )
                if wmctrl_result.returncode != 0:
                    detail = stderr_text or stdout_text or "unknown error"
                    last_error_msg = f"wmctrl failed (attempt {attempt}/{retries}, rc={wmctrl_result.returncode}): {detail}"
                    if attempt < retries:
                        time.sleep(retry_delay_s)
                        continue
                    if "Cannot find" in detail:
                        return (
                            f"Window {window_name!r} not found via wmctrl ({detail})",
                            404,
                        )
                    return (f"Failed to activate window {window_name!r}: {detail}", 500)

                # wmctrl returned success; verify focused window metadata.
                focused_value = None
                probe_error = None
                try:
                    probe_cmd = (
                        ["xdotool", "getwindowfocus", "getwindowclassname"]
                        if by_class_name
                        else ["xdotool", "getwindowfocus", "getwindowname"]
                    )
                    probe = subprocess.run(
                        probe_cmd,
                        capture_output=True,
                        text=True,
                    )
                    if probe.returncode == 0:
                        focused_value = (probe.stdout or "").strip()
                    else:
                        probe_error = (probe.stderr or probe.stdout or "").strip()
                except FileNotFoundError:
                    # xdotool might be absent in some environments; skip strict verification.
                    focused_value = None
                except Exception as e:
                    probe_error = str(e)

                if focused_value is None:
                    if probe_error:
                        logger.warning(
                            "activate_window: focus probe failed after wmctrl success (attempt %d/%d): %s",
                            attempt,
                            retries,
                            probe_error,
                        )
                    # xdotool couldn't verify focus. For non-strict, trust wmctrl.
                    # For strict, let the client-side wmctrl fallback handle verification.
                    return "Window activated successfully", 200

                if strict:
                    focus_match = focused_value == window_name
                else:
                    focus_match = window_name.lower() in focused_value.lower()

                if focus_match:
                    return "Window activated successfully", 200

                last_error_msg = f"focused window mismatch (attempt {attempt}/{retries}): expected={window_name!r}, got={focused_value!r}"
                if attempt < retries:
                    time.sleep(retry_delay_s)
                    continue
                return (
                    f"Window activation focus mismatch for {window_name!r}; focused value is {focused_value!r}",
                    409,
                )

            return f"Failed to activate window {window_name!r}: {last_error_msg}", 500

        else:
            return f"Operating system {os_name} not supported.", 400

        return "Window activated successfully", 200

    @app.route("/setup/close_window", methods=["POST"])
    def close_window():
        data = request.json
        if "window_name" not in data:
            return "window_name required", 400
        window_name: str = data["window_name"]
        strict: bool = data.get(
            "strict", False
        )  # compare case-sensitively and match the whole string
        by_class_name: bool = data.get("by_class", False)

        os_name: str = platform.system()
        if os_name == "Windows":
            import pygetwindow as gw

            if by_class_name:
                return (
                    "Get window by class name is not supported on Windows currently.",
                    500,
                )
            windows: List[gw.Window] = gw.getWindowsWithTitle(window_name)

            window: Optional[gw.Window] = None
            if len(windows) == 0:
                return "Window {:} not found (empty results)".format(window_name), 404
            elif strict:
                for wnd in windows:
                    if wnd.title == wnd:
                        window = wnd
                if window is None:
                    return "Window {:} not found (strict mode).".format(
                        window_name
                    ), 404
            else:
                window = windows[0]
            window.close()
        elif os_name == "Linux":
            subprocess.run(
                [
                    "wmctrl",
                    "-{:}{:}c".format(
                        "x" if by_class_name else "", "F" if strict else ""
                    ),
                    window_name,
                ]
            )
        elif os_name == "Darwin":
            import pygetwindow as gw

            return "Currently not supported on macOS.", 500
        else:
            return "Not supported platform {:}".format(os_name), 500

        return "Window closed successfully.", 200
