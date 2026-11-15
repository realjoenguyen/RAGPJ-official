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


def register_routes(app):
    global logger
    logger = app.logger

    @app.route("/screen_size", methods=["POST"])
    def get_screen_size():
        if platform_name == "Linux":
            d = display.Display()
            try:
                screen_width = d.screen().width_in_pixels
                screen_height = d.screen().height_in_pixels
            finally:
                d.close()
        elif platform_name == "Windows":
            user32 = ctypes.windll.user32
            screen_width: int = user32.GetSystemMetrics(0)
            screen_height: int = user32.GetSystemMetrics(1)
        return jsonify({"width": screen_width, "height": screen_height})


    @app.route("/window_size", methods=["POST"])
    def get_window_size():
        if "app_class_name" in request.form:
            app_class_name = request.form["app_class_name"]
        else:
            return jsonify({"error": "app_class_name is required"}), 400

        d = display.Display()
        try:
            root = d.screen().root
            window_ids = root.get_full_property(
                d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType
            ).value

            for window_id in window_ids:
                try:
                    window = d.create_resource_object("window", window_id)
                    wm_class = window.get_wm_class()

                    if wm_class is None:
                        continue

                    if app_class_name.lower() in [name.lower() for name in wm_class]:
                        geom = window.get_geometry()
                        return jsonify({"width": geom.width, "height": geom.height})
                except Xlib.error.XError:  # Ignore windows that give an error
                    continue
            return None
        finally:
            d.close()


    @app.route("/vlc_video_rect", methods=["POST"])
    def get_vlc_video_rect():
        """Return the video-surface rect of the running VLC window, if any.

        Used by GT-Rollout STATE1 mask logic to drop video-frame drift from
        dhash comparison. Returns the embedded video widget's absolute
        screen rect — NOT the outer VLC window — so menu bar / controls /
        playlist sidebar are preserved in the comparison.
        """
        try:
            d = display.Display()
            root = d.screen().root
            client_list = root.get_full_property(
                d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType
            )
            if client_list is None:
                return jsonify(None)
            for wid in client_list.value:
                try:
                    w = d.create_resource_object("window", int(wid))
                    wm_class = w.get_wm_class() or ()
                    if not any(str(n).lower() == "vlc" for n in wm_class):
                        continue
                    state = w.get_full_property(
                        d.intern_atom("_NET_WM_STATE"), X.AnyPropertyType
                    )
                    fs_atom = d.intern_atom("_NET_WM_STATE_FULLSCREEN")
                    is_fs = bool(state and fs_atom in list(state.value))
                    tree = w.query_tree()
                    best = None
                    best_area = 0
                    for child in tree.children:
                        try:
                            g = child.get_geometry()
                        except Xlib.error.XError:
                            continue
                        area = g.width * g.height
                        if area > best_area:
                            best = child
                            best_area = area
                    if best is None:
                        continue
                    g = best.get_geometry()
                    abs_pos = best.translate_coords(root, 0, 0)
                    return jsonify(
                        {
                            "x": int(-abs_pos.x),
                            "y": int(-abs_pos.y),
                            "width": int(g.width),
                            "height": int(g.height),
                            "fullscreen": is_fs,
                        }
                    )
                except Xlib.error.XError:
                    continue
            return jsonify(None)
        except Exception as e:
            logger.exception("vlc_video_rect failed: %s", e)
            return jsonify(None)


    @app.route("/desktop_path", methods=["POST"])
    def get_desktop_path():
        # Get the home directory in a platform-independent manner using pathlib
        home_directory = str(Path.home())

        # Determine the desktop path based on the operating system
        desktop_path = {
            "Windows": os.path.join(home_directory, "Desktop"),
            "Darwin": os.path.join(home_directory, "Desktop"),  # macOS
            "Linux": os.path.join(home_directory, "Desktop"),
        }.get(platform.system(), None)

        # Check if the operating system is supported and the desktop path exists
        if desktop_path and os.path.exists(desktop_path):
            return jsonify(desktop_path=desktop_path)
        else:
            return jsonify(
                error="Unsupported operating system or desktop path not found"
            ), 404


    @app.route("/wallpaper", methods=["POST"])
    def get_wallpaper():
        def get_wallpaper_windows():
            SPI_GETDESKWALLPAPER = 0x73
            MAX_PATH = 260
            buffer = ctypes.create_unicode_buffer(MAX_PATH)
            ctypes.windll.user32.SystemParametersInfoW(
                SPI_GETDESKWALLPAPER, MAX_PATH, buffer, 0
            )
            return buffer.value

        def get_wallpaper_macos():
            script = """
            tell application "System Events" to tell every desktop to get picture
            """
            process = subprocess.Popen(
                ["osascript", "-e", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            output, error = process.communicate()
            if error:
                app.logger.error("Error: %s", error.decode("utf-8"))
                return None
            return output.strip().decode("utf-8")

        def get_wallpaper_linux():
            try:
                output = subprocess.check_output(
                    ["gsettings", "get", "org.gnome.desktop.background", "picture-uri"],
                    stderr=subprocess.PIPE,
                )
                return (
                    output.decode("utf-8").strip().replace("file://", "").replace("'", "")
                )
            except subprocess.CalledProcessError as e:
                app.logger.error("Error: %s", e)
                return None

        os_name = platform.system()
        wallpaper_path = None
        if os_name == "Windows":
            wallpaper_path = get_wallpaper_windows()
        elif os_name == "Darwin":
            wallpaper_path = get_wallpaper_macos()
        elif os_name == "Linux":
            wallpaper_path = get_wallpaper_linux()
        else:
            app.logger.error(f"Unsupported OS: {os_name}")
            abort(400, description="Unsupported OS")

        if wallpaper_path:
            try:
                # Ensure the filename is secure
                return send_file(wallpaper_path, mimetype="image/png")
            except Exception as e:
                app.logger.error(f"An error occurred while serving the wallpaper file: {e}")
                abort(500, description="Unable to serve the wallpaper file")
        else:
            abort(404, description="Wallpaper file not found")


    @app.route("/list_directory", methods=["POST"])
    def get_directory_tree():
        def _list_dir_contents(directory):
            """
            List the contents of a directory recursively, building a tree structure.

            :param directory: The path of the directory to inspect.
            :return: A nested dictionary with the contents of the directory.
            """
            tree = {
                "type": "directory",
                "name": os.path.basename(directory),
                "children": [],
            }
            try:
                # List all files and directories in the current directory
                for entry in os.listdir(directory):
                    full_path = os.path.join(directory, entry)
                    # If entry is a directory, recurse into it
                    if os.path.isdir(full_path):
                        tree["children"].append(_list_dir_contents(full_path))
                    else:
                        tree["children"].append({"type": "file", "name": entry})
            except OSError as e:
                # If the directory cannot be accessed, return the exception message
                tree = {"error": str(e)}
            return tree

        # Extract the 'path' parameter from the JSON request
        data = request.get_json()
        if "path" not in data:
            return jsonify(error="Missing 'path' parameter"), 400

        start_path = data["path"]
        # Ensure the provided path is a directory
        if not os.path.isdir(start_path):
            return jsonify(error="The provided path is not a directory"), 400

        # Generate the directory tree starting from the provided path
        directory_tree = _list_dir_contents(start_path)
        return jsonify(directory_tree=directory_tree)


    @app.route("/file", methods=["POST"])
    def get_file():
        # Retrieve filename from the POST request
        if "file_path" in request.form:
            file_path = os.path.expandvars(os.path.expanduser(request.form["file_path"]))
        else:
            return jsonify({"error": "file_path is required"}), 400

        try:
            # Check if the file exists and get its size
            if not os.path.exists(file_path):
                return jsonify({"error": "File not found"}), 404

            file_size = os.path.getsize(file_path)
            logger.info(f"Serving file: {file_path} ({file_size} bytes)")

            # Check if the file exists and send it to the user
            return send_file(file_path, as_attachment=True)
        except FileNotFoundError:
            # If the file is not found, return a 404 error
            return jsonify({"error": "File not found"}), 404
        except Exception as e:
            logger.error(f"Error serving file {file_path}: {e}")
            return jsonify({"error": f"Failed to serve file: {str(e)}"}), 500


    @app.route("/setup/upload", methods=["POST"])
    def upload_file():
        # Retrieve filename from the POST request
        if "file_path" in request.form and "file_data" in request.files:
            file_path = os.path.expandvars(os.path.expanduser(request.form["file_path"]))
            file = request.files["file_data"]

            try:
                # Ensure target directory exists
                target_dir = os.path.dirname(file_path)
                if target_dir:  # Only create directory if it's not empty
                    os.makedirs(target_dir, exist_ok=True)

                # Save file and get size for verification
                file.save(file_path)
                uploaded_size = os.path.getsize(file_path)

                logger.info(
                    f"File uploaded successfully: {file_path} ({uploaded_size} bytes)"
                )
                return f"File Uploaded: {uploaded_size} bytes"

            except Exception as e:
                logger.error(f"Error uploading file to {file_path}: {e}")
                # Clean up partial file if it exists
                if os.path.exists(file_path):
                    try:
                        os.remove(file_path)
                    except:
                        pass
                return jsonify({"error": f"Failed to upload file: {str(e)}"}), 500
        else:
            return jsonify({"error": "file_path and file_data are required"}), 400


    @app.route("/platform", methods=["GET"])
    def get_platform():
        return platform.system()


    @app.route("/cursor_position", methods=["GET"])
    def get_cursor_position():
        pos = pyautogui.position()
        return jsonify(pos.x, pos.y)


    @app.route("/setup/change_wallpaper", methods=["POST"])
    def change_wallpaper():
        data = request.json
        path = data.get("path", None)

        if not path:
            return "Path not supplied!", 400

        path = Path(os.path.expandvars(os.path.expanduser(path)))

        if not path.exists():
            return f"File not found: {path}", 404

        try:
            user_platform = platform.system()
            if user_platform == "Windows":
                import ctypes

                ctypes.windll.user32.SystemParametersInfoW(20, 0, str(path), 3)
            elif user_platform == "Linux":
                import subprocess

                subprocess.run(
                    [
                        "gsettings",
                        "set",
                        "org.gnome.desktop.background",
                        "picture-uri",
                        f"file://{path}",
                    ]
                )
            elif user_platform == "Darwin":  # (Mac OS)
                import subprocess

                subprocess.run(
                    [
                        "osascript",
                        "-e",
                        f'tell application "Finder" to set desktop picture to POSIX file "{path}"',
                    ]
                )
            return "Wallpaper changed successfully"
        except Exception as e:
            return f"Failed to change wallpaper. Error: {e}", 500


    @app.route("/setup/download_file", methods=["POST"])
    def download_file():
        data = request.json
        url = data.get("url", None)
        path = data.get("path", None)

        if not url or not path:
            return "Path or URL not supplied!", 400

        path = Path(os.path.expandvars(os.path.expanduser(path)))
        path.parent.mkdir(parents=True, exist_ok=True)

        max_retries = 3
        error: Optional[Exception] = None

        for i in range(max_retries):
            try:
                logger.info(f"Download attempt {i + 1}/{max_retries} for {url}")
                response = requests.get(url, stream=True, timeout=300)
                response.raise_for_status()

                # Get expected file size if available
                total_size = int(response.headers.get("content-length", 0))
                if total_size > 0:
                    logger.info(f"Expected file size: {total_size / (1024 * 1024):.2f} MB")

                downloaded_size = 0
                with open(path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                            downloaded_size += len(chunk)
                            if (
                                total_size > 0 and downloaded_size % (1024 * 1024) == 0
                            ):  # Log every MB
                                progress = (downloaded_size / total_size) * 100
                                logger.info(f"Download progress: {progress:.1f}%")

                # Verify download completeness
                actual_size = os.path.getsize(path)
                if total_size > 0 and actual_size != total_size:
                    raise Exception(
                        f"Download incomplete. Expected {total_size} bytes, got {actual_size} bytes"
                    )

                logger.info(f"File downloaded successfully: {path} ({actual_size} bytes)")
                return f"File downloaded successfully: {actual_size} bytes"

            except (requests.RequestException, Exception) as e:
                error = e
                logger.error(
                    f"Failed to download {url}: {e}. Retrying... ({max_retries - i - 1} attempts left)"
                )
                # Clean up partial download
                if path.exists():
                    try:
                        path.unlink()
                    except:
                        pass

        return f"Failed to download {url}. No retries left. Error: {error}", 500


    @app.route("/setup/file_exists", methods=["POST"])
    def setup_file_exists():
        """Check whether a file path exists on the VM. Used by setup controller before open_file."""
        data = request.json or {}
        path = data.get("path", None)
        if not path:
            return jsonify({"exists": False, "error": "Path not supplied"}), 400
        path_obj = Path(os.path.expandvars(os.path.expanduser(path)))
        exists = path_obj.exists()
        return jsonify({"exists": exists, "path": str(path_obj)})
