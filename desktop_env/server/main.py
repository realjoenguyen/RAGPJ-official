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

app = Flask(__name__)

pyautogui.PAUSE = 0
pyautogui.DARWIN_CATCH_UP_TIME = 0

TIMEOUT = 1800  # seconds

logger = app.logger
recording_process = None  # fixme: this is a temporary solution for recording, need to be changed to support multiple-process
recording_path = (
    "/storage/recording.mp4" if os.path.isdir("/storage") else "/tmp/recording.mp4"
)
# VNC URL with password (autoconnect) for the current task; set by host at task start so it can be read per task
current_vnc_url = None
# Path to last saved setup-failure recording (so host can GET it after POST save_setup_failure_recording)
last_setup_failure_recording_path = None


# Route modules register endpoint handlers on the shared Flask app.
try:
    from desktop_env.server import command_routes as _command_routes
    from desktop_env.server import screen_routes as _screen_routes
    from desktop_env.server import accessibility_routes as _accessibility_routes
    from desktop_env.server import system_file_routes as _system_file_routes
    from desktop_env.server import window_routes as _window_routes
    from desktop_env.server import recording_script_routes as _recording_script_routes
except ModuleNotFoundError:
    import command_routes as _command_routes
    import screen_routes as _screen_routes
    import accessibility_routes as _accessibility_routes
    import system_file_routes as _system_file_routes
    import window_routes as _window_routes
    import recording_script_routes as _recording_script_routes

for _route_module in (
    _command_routes,
    _screen_routes,
    _accessibility_routes,
    _system_file_routes,
    _window_routes,
    _recording_script_routes,
):
    _route_module.register_routes(app)


if __name__ == "__main__":
    # Bind to 0.0.0.0:5000 so the host/runner can reach /screenshot, /terminal, etc.
    # Override with env OSWORLD_SERVER_PORT if needed (e.g. for multiple VMs on same host).
    _server_port = int(os.environ.get("OSWORLD_SERVER_PORT", "5000"))
    app.run(
        debug=True,
        host="0.0.0.0",
        port=_server_port,
        threaded=True,
        use_reloader=False,
    )
