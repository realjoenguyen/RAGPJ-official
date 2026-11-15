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


TIMEOUT = 1800

logger = None
recording_process = None
recording_path = (
    "/storage/recording.mp4" if os.path.isdir("/storage") else "/tmp/recording.mp4"
)
current_vnc_url = None
last_setup_failure_recording_path = None


def _read_positive_float_env(var_name: str, default: float) -> float:
    raw = os.getenv(var_name)
    if raw is None:
        return default
    try:
        value = float(raw)
        if value <= 0:
            raise ValueError("must be > 0")
        return value
    except Exception:
        logger.warning(
            "Invalid %s=%r; falling back to default %.1f", var_name, raw, default
        )
        return default


def register_routes(app):
    global logger
    logger = app.logger

    def _coerce_positive_float(value: Any, default: float) -> float:
        try:
            parsed = float(value)
            if parsed <= 0:
                raise ValueError("must be > 0")
            return parsed
        except Exception:
            return default


    def _run_command_with_timeout(
        command: Any, *, shell: bool, timeout_s: float, creationflags: int
    ) -> subprocess.CompletedProcess:
        start_new_session = platform_name != "Windows"
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=shell,
            text=True,
            creationflags=creationflags,
            start_new_session=start_new_session,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            if start_new_session:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception:
                    process.kill()
            else:
                process.kill()
            stdout, stderr = process.communicate()
            raise subprocess.TimeoutExpired(
                command, timeout_s, output=stdout, stderr=stderr
            ) from exc
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


    @app.route("/vnc_url", methods=["GET", "POST"])
    def vnc_url():
        """GET: return current task's VNC URL (with password). POST: set it (called by host at task start)."""
        global current_vnc_url
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            url = data.get("vnc_url")
            if url is not None:
                current_vnc_url = str(url).strip() or None
                logger.info(
                    "VNC URL set for current task: %s",
                    (current_vnc_url[:80] + "...")
                    if current_vnc_url and len(current_vnc_url) > 80
                    else current_vnc_url,
                )
            return jsonify({"status": "success", "vnc_url": current_vnc_url})
        # GET
        if current_vnc_url:
            return jsonify({"vnc_url": current_vnc_url})
        return jsonify(
            {"vnc_url": None, "message": "No VNC URL set for this task yet."}
        ), 200


    @app.route("/setup/execute", methods=["POST"])
    @app.route("/execute", methods=["POST"])
    def execute_command():
        data = request.get_json(silent=True) or {}
        # The 'command' key in the JSON request should contain the command to be executed.
        shell = data.get("shell", False)
        command = data.get("command", "" if shell else [])
        default_timeout_s = _read_positive_float_env(
            "OSWORLD_SERVER_EXECUTE_TIMEOUT", 120.0
        )
        timeout_s = _coerce_positive_float(data.get("timeout"), default_timeout_s)

        if isinstance(command, str) and not shell:
            command = shlex.split(command)

        # Expand user directory
        if isinstance(command, list):
            for i, arg in enumerate(command):
                if isinstance(arg, str) and arg.startswith("~/"):
                    command[i] = os.path.expanduser(arg)

        # Execute the command without any safety checks.
        try:
            if platform_name == "Windows":
                flags = subprocess.CREATE_NO_WINDOW
            else:
                flags = 0
            result = _run_command_with_timeout(
                command,
                shell=shell,
                creationflags=flags,
                timeout_s=timeout_s,
            )
            return jsonify(
                {
                    "status": "success",
                    "output": result.stdout,
                    "error": result.stderr,
                    "returncode": result.returncode,
                }
            )
        except subprocess.TimeoutExpired as e:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": f"Command timed out after {timeout_s:.1f}s",
                        "output": e.output or "",
                        "error": e.stderr or "",
                        "returncode": -1,
                    }
                ),
                500,
            )
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500


    @app.route("/setup/execute_with_verification", methods=["POST"])
    @app.route("/execute_with_verification", methods=["POST"])
    def execute_command_with_verification():
        """Execute command and verify the result based on provided verification criteria"""
        data = request.json
        shell = data.get("shell", False)
        command = data.get("command", "" if shell else [])
        verification = data.get("verification", {})
        max_wait_time = data.get("max_wait_time", 10)  # Maximum wait time in seconds
        check_interval = data.get("check_interval", 1)  # Check interval in seconds

        if isinstance(command, str) and not shell:
            command = shlex.split(command)

        # Expand user directory
        for i, arg in enumerate(command):
            if arg.startswith("~/"):
                command[i] = os.path.expanduser(arg)

        # Execute the main command
        try:
            if platform_name == "Windows":
                flags = subprocess.CREATE_NO_WINDOW
            else:
                flags = 0
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=shell,
                text=True,
                timeout=120,
                creationflags=flags,
            )

            # If no verification is needed, return immediately
            if not verification:
                return jsonify(
                    {
                        "status": "success",
                        "output": result.stdout,
                        "error": result.stderr,
                        "returncode": result.returncode,
                    }
                )

            # Wait and verify the result
            import time

            start_time = time.time()
            while time.time() - start_time < max_wait_time:
                verification_passed = True

                # Check window existence if specified
                if "window_exists" in verification:
                    window_name = verification["window_exists"]
                    try:
                        if platform_name == "Linux":
                            wmctrl_result = subprocess.run(
                                ["wmctrl", "-l"], capture_output=True, text=True, check=True
                            )
                            if window_name.lower() not in wmctrl_result.stdout.lower():
                                verification_passed = False
                        elif platform_name in ["Windows", "Darwin"]:
                            import pygetwindow as gw

                            windows = gw.getWindowsWithTitle(window_name)
                            if not windows:
                                verification_passed = False
                    except Exception:
                        verification_passed = False

                # Check command execution if specified
                if "command_success" in verification:
                    verify_cmd = verification["command_success"]
                    try:
                        verify_result = subprocess.run(
                            verify_cmd,
                            shell=True,
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if verify_result.returncode != 0:
                            verification_passed = False
                    except Exception:
                        verification_passed = False

                if verification_passed:
                    return jsonify(
                        {
                            "status": "success",
                            "output": result.stdout,
                            "error": result.stderr,
                            "returncode": result.returncode,
                            "verification": "passed",
                            "wait_time": time.time() - start_time,
                        }
                    )

                time.sleep(check_interval)

            # Verification failed
            return jsonify(
                {
                    "status": "verification_failed",
                    "output": result.stdout,
                    "error": result.stderr,
                    "returncode": result.returncode,
                    "verification": "failed",
                    "wait_time": max_wait_time,
                }
            ), 500

        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500


    def _get_machine_architecture() -> str:
        """Get the machine architecture, e.g., x86_64, arm64, aarch64, i386, etc."""
        architecture = platform.machine().lower()
        if architecture in [
            "amd32",
            "amd64",
            "x86",
            "x86_64",
            "x86-64",
            "x64",
            "i386",
            "i686",
        ]:
            return "amd"
        elif architecture in ["arm64", "aarch64", "aarch32"]:
            return "arm"
        else:
            return "unknown"


    @app.route("/setup/launch", methods=["POST"])
    def launch_app():
        data = request.json
        shell = data.get("shell", False)
        command: List[str] = data.get("command", "" if shell else [])

        if isinstance(command, str) and not shell:
            command = shlex.split(command)

        # Expand user directory
        for i, arg in enumerate(command):
            if arg.startswith("~/"):
                command[i] = os.path.expanduser(arg)

        try:
            if "google-chrome" in command and _get_machine_architecture() == "arm":
                index = command.index("google-chrome")
                command[index] = (
                    "chromium"  # arm64 chrome is not available yet, can only use chromium
                )
            subprocess.Popen(command, shell=shell)
            return "{:} launched successfully".format(
                command if shell else " ".join(command)
            )
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 500


    # Persistent mss instance — reused across all /screenshot?fast=1 calls.
    # Creating mss.mss() opens a new X11 connection and queries monitor info,
    # which blocks when the X server is under heavy load (e.g. Chrome rendering
    # a new settings page). Keeping a single live instance means sct.grab() can
    # use the already-established X11 SHM segment directly, skipping the
    # connection-setup round-trip on every call.
    _mss_sct = None
    _mss_monitor = None
