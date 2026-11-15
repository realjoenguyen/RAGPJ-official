import ctypes
import os
import platform
import shlex
import json
import subprocess, signal
import shutil
import time
import traceback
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

try:
    from desktop_env.server.command_routes import _read_positive_float_env
except ModuleNotFoundError:
    from command_routes import _read_positive_float_env

# todo: need to reformat and organize this whole file


TIMEOUT = 1800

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

    @app.route("/start_recording", methods=["POST"])
    def start_recording():
        global recording_process
        # Stop any existing recording first so we always capture from this point (avoids
        # recording shorter than task when VM is reused or a previous run left one in progress).
        if recording_process and recording_process.poll() is None:
            try:
                recording_process.send_signal(signal.SIGINT)
                recording_process.communicate(timeout=15)
            except (subprocess.TimeoutExpired, Exception):
                try:
                    recording_process.kill()
                    recording_process.communicate(timeout=5)
                except Exception:
                    pass
            recording_process = None

        # Clean up previous recording if it exists
        if os.path.exists(recording_path):
            try:
                os.remove(recording_path)
            except OSError as e:
                logger.error(f"Error removing old recording file: {e}")
                return jsonify(
                    {
                        "status": "error",
                        "message": f"Failed to remove old recording file: {e}",
                    }
                ), 500

        d = display.Display()
        try:
            screen_width = d.screen().width_in_pixels
            screen_height = d.screen().height_in_pixels
        finally:
            d.close()

        # FFmpeg command with mouse cursor enabled.
        # -draw_mouse 1     : shows mouse cursor
        # -r 5              : low framerate to minimise CPU/RAM inside VM
        # -preset ultrafast : fastest H.264 encoding
        # -crf 30           : lower bitrate -> smaller frames -> less RAM held in encoder buffers
        # -tune zerolatency : disables encoder lookahead/B-frames so the encoder
        #                     drains immediately on SIGINT instead of holding ~1s of frames
        #                     in flight. This is the main fix for /end_recording hanging
        #                     under GT-Rollout's parallel-VM memory pressure, where the
        #                     guest server was forced to SIGKILL ffmpeg and lose the moov
        #                     atom, producing zero-byte recordings.
        # -pix_fmt yuv420p  : ensures the output plays back in QuickTime/most players
        start_command = (
            f"ffmpeg -y -f x11grab -draw_mouse 1 "
            f"-s {screen_width}x{screen_height} -i :0.0 "
            f"-c:v libx264 -preset ultrafast -tune zerolatency -crf 30 -r 5 "
            f"-pix_fmt yuv420p "
            f"{recording_path}"
        )

        # Use stderr=PIPE to capture potential errors from ffmpeg
        recording_process = subprocess.Popen(
            shlex.split(start_command),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,  # To get stderr as string
        )

        # Wait a couple of seconds to see if ffmpeg starts successfully
        try:
            # Wait for 2 seconds. If ffmpeg exits within this time, it's an error.
            recording_process.wait(timeout=2)
            # If wait() returns, it means the process has terminated.
            error_output = recording_process.stderr.read()
            return jsonify(
                {
                    "status": "error",
                    "message": f"Failed to start recording. ffmpeg terminated unexpectedly. Error: {error_output}",
                }
            ), 500
        except subprocess.TimeoutExpired:
            # This is the expected outcome: the process is still running after 2 seconds.
            return jsonify(
                {"status": "success", "message": "Started recording successfully."}
            )


    @app.route("/end_recording", methods=["POST"])
    def end_recording():
        global recording_process

        payload = request.get_json(silent=True) or {}
        skip_save = bool(payload.get("skip_save", False))
        had_active_recording = bool(recording_process and recording_process.poll() is None)
        error_output = ""
        if had_active_recording:
            stop_timeout_s = _read_positive_float_env(
                "OSWORLD_END_RECORDING_STOP_TIMEOUT", 90.0
            )
            term_timeout_s = _read_positive_float_env(
                "OSWORLD_END_RECORDING_TERM_TIMEOUT", 30.0
            )
            try:
                # Send SIGINT for graceful ffmpeg finalization.
                recording_process.send_signal(signal.SIGINT)
                _, error_output = recording_process.communicate(timeout=stop_timeout_s)
            except subprocess.TimeoutExpired:
                # Under load, ffmpeg can take longer than 15s to flush/finalize.
                logger.error(
                    "ffmpeg did not respond to SIGINT within %.1fs; sending SIGTERM.",
                    stop_timeout_s,
                )
                try:
                    recording_process.terminate()
                    _, error_output = recording_process.communicate(timeout=term_timeout_s)
                except subprocess.TimeoutExpired:
                    logger.error(
                        "ffmpeg did not respond to SIGTERM within %.1fs; killing process.",
                        term_timeout_s,
                    )
                    recording_process.kill()
                    _, error_output = recording_process.communicate()
                except Exception as e:
                    logger.error("Failed while terminating ffmpeg: %s", e)
            except ProcessLookupError:
                # Process exited between poll() and signal; continue to file checks below.
                pass
            except Exception as e:
                logger.error("Unexpected error while stopping recording: %s", e)
            finally:
                recording_process = None
        else:
            recording_process = None

        # skip_save=True (e.g., no need to transfer video): consider stop successful even
        # when recorder has already exited.
        if skip_save:
            if os.path.exists(recording_path):
                try:
                    os.remove(recording_path)
                except OSError:
                    pass
            return jsonify(
                {"status": "success", "message": "Recording stopped (not saved)."}
            )

        # If a previous call already stopped ffmpeg, be idempotent: still return the file.
        if os.path.exists(recording_path) and os.path.getsize(recording_path) > 0:
            if not had_active_recording:
                logger.warning(
                    "Serving recording file from already-exited ffmpeg process; video may be truncated."
                )
            response = send_file(recording_path, as_attachment=True)
            if not had_active_recording:
                response.headers["X-Recording-Stale"] = "true"
            return response

        if had_active_recording:
            logger.error(
                f"Recording failed. The output file is missing or empty. ffmpeg stderr: {error_output}"
            )
            return abort(
                500,
                description=f"Recording failed. The output file is missing or empty. ffmpeg stderr: {error_output}",
            )

        return jsonify(
            {
                "status": "error",
                "message": "No recording in progress to stop, and no saved recording file found.",
            }
        ), 400


    @app.route("/setup/save_setup_failure_recording", methods=["POST"])
    def save_setup_failure_recording():
        """Stop current recording (if any) and save it to a timestamped file for debugging setup failures."""
        global recording_process, last_setup_failure_recording_path

        # Stop recording if in progress (same logic as end_recording)
        if recording_process and recording_process.poll() is None:
            try:
                recording_process.send_signal(signal.SIGINT)
                recording_process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    recording_process.kill()
                    recording_process.communicate(timeout=5)
                except Exception:
                    pass
            recording_process = None

        saved_path = None
        if os.path.exists(recording_path) and os.path.getsize(recording_path) > 0:
            timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            saved_path = f"/tmp/setup_failure_{timestamp}.mp4"
            try:
                shutil.copy2(recording_path, saved_path)
                last_setup_failure_recording_path = saved_path
                logger.info("Saved setup failure recording to %s", saved_path)
            except OSError as e:
                logger.error("Failed to copy recording to %s: %s", saved_path, e)
                return jsonify({"status": "error", "message": str(e), "path": None}), 500
        else:
            logger.warning(
                "No recording file to save (missing or empty). Recording may not have been started before setup."
            )

        return jsonify(
            {
                "status": "success",
                "path": saved_path,
                "message": "Setup failure recording saved."
                if saved_path
                else "No recording was available to save.",
            }
        )


    @app.route("/setup/setup_failure_recording", methods=["GET"])
    def get_setup_failure_recording():
        """Return the last saved setup-failure recording file so the host can download it."""
        global last_setup_failure_recording_path
        if last_setup_failure_recording_path and os.path.exists(
            last_setup_failure_recording_path
        ):
            return send_file(
                last_setup_failure_recording_path,
                mimetype="video/mp4",
                as_attachment=True,
                download_name=os.path.basename(last_setup_failure_recording_path),
            )
        return "Setup failure recording not available", 404


    @app.route("/run_python", methods=["POST"])
    def run_python():
        data = request.json
        code = data.get("code", None)

        if not code:
            return jsonify({"status": "error", "message": "Code not supplied!"}), 400

        # Create a temporary file to save the Python code
        import tempfile
        import uuid

        # Generate unique filename
        temp_filename = f"/tmp/python_exec_{uuid.uuid4().hex}.py"

        try:
            # Write code to temporary file
            with open(temp_filename, "w") as f:
                f.write(code)

            # Execute the file using subprocess to capture all output
            result = subprocess.run(
                ["/usr/bin/python3", temp_filename],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,  # 30 second timeout
            )

            # Clean up the temporary file
            try:
                os.remove(temp_filename)
            except:
                pass  # Ignore cleanup errors

            # Prepare response
            output = result.stdout
            error_output = result.stderr

            # Combine output and errors if both exist
            combined_message = output
            if error_output:
                combined_message += ("\n" + error_output) if output else error_output

            # Determine status based on return code and errors
            if result.returncode != 0:
                status = "error"
                if not error_output:
                    # If no stderr but non-zero return code, add a generic error message
                    error_output = f"Process exited with code {result.returncode}"
                    combined_message = (
                        combined_message + "\n" + error_output
                        if combined_message
                        else error_output
                    )
            else:
                status = "success"

            return jsonify(
                {
                    "status": status,
                    "message": combined_message,
                    "need_more": False,  # Not applicable for file execution
                    "output": output,  # stdout only
                    "error": error_output,  # stderr only
                    "return_code": result.returncode,
                }
            )

        except subprocess.TimeoutExpired:
            # Clean up the temporary file on timeout
            try:
                os.remove(temp_filename)
            except:
                pass

            return jsonify(
                {
                    "status": "error",
                    "message": "Execution timeout: Code took too long to execute",
                    "error": "TimeoutExpired",
                    "need_more": False,
                    "output": None,
                }
            ), 500

        except Exception as e:
            # Clean up the temporary file on error
            try:
                os.remove(temp_filename)
            except:
                pass

            # Capture the exception details
            return jsonify(
                {
                    "status": "error",
                    "message": f"Execution error: {str(e)}",
                    "error": traceback.format_exc(),
                    "need_more": False,
                    "output": None,
                }
            ), 500


    @app.route("/run_bash_script", methods=["POST"])
    def run_bash_script():
        data = request.json
        script = data.get("script", None)
        timeout = data.get("timeout", 100)  # Default timeout of 30 seconds
        working_dir = data.get("working_dir", None)

        if not script:
            return jsonify(
                {
                    "status": "error",
                    "output": "Script not supplied!",
                    "error": "",  # Always empty as requested
                    "returncode": -1,
                }
            ), 400

        # Expand user directory if provided
        if working_dir:
            working_dir = os.path.expanduser(working_dir)
            if not os.path.exists(working_dir):
                return jsonify(
                    {
                        "status": "error",
                        "output": f"Working directory does not exist: {working_dir}",
                        "error": "",  # Always empty as requested
                        "returncode": -1,
                    }
                ), 400

        # Create a temporary script file
        import tempfile

        with tempfile.NamedTemporaryFile(mode="w", suffix=".sh", delete=False) as tmp_file:
            if "#!/bin/bash" not in script:
                script = "#!/bin/bash\n\n" + script
            tmp_file.write(script)
            tmp_file_path = tmp_file.name

        try:
            # Make the script executable
            os.chmod(tmp_file_path, 0o755)

            # Execute the script
            if platform_name == "Windows":
                # On Windows, use Git Bash or WSL if available, otherwise cmd
                flags = subprocess.CREATE_NO_WINDOW
                # Try to use bash if available (Git Bash, WSL, etc.)
                result = subprocess.run(
                    ["bash", tmp_file_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,  # Merge stderr into stdout
                    text=True,
                    timeout=timeout,
                    cwd=working_dir,
                    creationflags=flags,
                    shell=False,
                )
            else:
                # On Unix-like systems, use bash directly
                flags = 0
                result = subprocess.run(
                    ["/bin/bash", tmp_file_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,  # Merge stderr into stdout
                    text=True,
                    timeout=timeout,
                    cwd=working_dir,
                    creationflags=flags,
                    shell=False,
                )

            return jsonify(
                {
                    "status": "success" if result.returncode == 0 else "error",
                    "output": result.stdout,  # Contains both stdout and stderr merged
                    "error": "",  # Always empty as requested
                    "returncode": result.returncode,
                }
            )

        except subprocess.TimeoutExpired:
            return jsonify(
                {
                    "status": "error",
                    "output": f"Script execution timed out after {timeout} seconds",
                    "error": "",  # Always empty as requested
                    "returncode": -1,
                }
            ), 500
        except FileNotFoundError:
            # Bash not found, try with sh
            try:
                result = subprocess.run(
                    ["sh", tmp_file_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,  # Merge stderr into stdout
                    text=True,
                    timeout=timeout,
                    cwd=working_dir,
                    shell=False,
                )

                return jsonify(
                    {
                        "status": "success" if result.returncode == 0 else "error",
                        "output": result.stdout,  # Contains both stdout and stderr merged
                        "error": "",  # Always empty as requested
                        "returncode": result.returncode,
                    }
                )
            except Exception as e:
                return jsonify(
                    {
                        "status": "error",
                        "output": f"Failed to execute script: {str(e)}",
                        "error": "",  # Always empty as requested
                        "returncode": -1,
                    }
                ), 500
        except Exception as e:
            return jsonify(
                {
                    "status": "error",
                    "output": f"Failed to execute script: {str(e)}",
                    "error": "",  # Always empty as requested
                    "returncode": -1,
                }
            ), 500
        finally:
            # Clean up the temporary file
            try:
                os.unlink(tmp_file_path)
            except:
                pass
