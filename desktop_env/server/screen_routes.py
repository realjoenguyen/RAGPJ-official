import ctypes
import os
import platform
import shlex
import json
import subprocess, signal
import shutil
import time
import tempfile
from datetime import datetime
from io import BytesIO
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
from flask import Flask, Response, request, jsonify, abort  # , send_from_directory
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
_mss_sct = None
_mss_monitor = None

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_END_MARKER = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"


def _validate_png_bytes(data: bytes) -> bytes:
    """Reject incomplete captures before they leave the guest server."""
    if not data.startswith(_PNG_SIGNATURE) or not data.endswith(_PNG_END_MARKER):
        raise ValueError("screenshot encoder returned an incomplete PNG")
    return data


def _encode_png_bytes(image: Image.Image) -> bytes:
    """Encode an image without a shared on-disk response file."""
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return _validate_png_bytes(buffer.getvalue())


def register_routes(app):
    global logger
    logger = app.logger

    def _get_mss_sct():
        """Return (sct, monitor), initialising the persistent mss instance on first call."""
        global _mss_sct, _mss_monitor
        if _mss_sct is None:
            try:
                import mss as _mss_mod

                _mss_sct = _mss_mod.mss()
                _mss_monitor = _mss_sct.monitors[1]
            except Exception:
                pass
        return _mss_sct, _mss_monitor

    def _capture_fast_jpeg(
        quality: int = 70,
    ) -> Tuple[Optional[bytes], Dict[str, float]]:
        """Fast path: mss (direct X11 SHM) capture + JPEG encode. No cursor, no disk I/O.

        Returns (bytes, timing_dict). `bytes` is None on failure; caller should fall
        back to the normal /screenshot path.  Timings in seconds: capture_s, encode_s.
        """
        timing = {"capture_s": 0.0, "encode_s": 0.0}
        try:
            sct, monitor = _get_mss_sct()
            if sct is None or monitor is None:
                return None, timing
            t0 = time.monotonic()
            raw = sct.grab(monitor)
            timing["capture_s"] = time.monotonic() - t0
            t1 = time.monotonic()
            img = Image.frombytes("RGB", raw.size, raw.rgb)
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=int(quality))
            timing["encode_s"] = time.monotonic() - t1
            return buf.getvalue(), timing
        except Exception:
            # mss instance may be stale (display reconnected etc.) — reset so next
            # call re-initialises it rather than repeatedly failing.
            global _mss_sct, _mss_monitor
            _mss_sct = None
            _mss_monitor = None
            return None, timing

    @app.route("/screenshot", methods=["GET"])
    def capture_screen_with_cursor():
        # Fast path: ?fast=1 skips cursor overlay + disk write; uses mss + JPEG.
        # Intended for rollout judge / adaptive settle polling where lossless
        # quality is unnecessary. Falls back to the normal path on any failure.
        if request.args.get("fast") == "1":
            try:
                quality = int(request.args.get("quality", "70"))
            except (TypeError, ValueError):
                quality = 70
            data, timing = _capture_fast_jpeg(quality=quality)
            if data is not None:
                return Response(
                    data,
                    mimetype="image/jpeg",
                    headers={
                        "X-Capture-Ms": f"{timing['capture_s'] * 1000:.1f}",
                        "X-Encode-Ms": f"{timing['encode_s'] * 1000:.1f}",
                        "X-Capture-Method": "mss+jpeg",
                    },
                )
            # fall through to normal path on failure

        # fixme: when running on virtual machines, the cursor is not captured, don't know why

        user_platform = platform.system()

        try:
            # fixme: This is a temporary fix for the cursor not being captured on Windows and Linux
            if user_platform == "Windows":

                def get_cursor():
                    hcursor = win32gui.GetCursorInfo()[1]
                    hdc = win32ui.CreateDCFromHandle(win32gui.GetDC(0))
                    hbmp = win32ui.CreateBitmap()
                    hbmp.CreateCompatibleBitmap(hdc, 36, 36)
                    hdc = hdc.CreateCompatibleDC()
                    hdc.SelectObject(hbmp)
                    hdc.DrawIcon((0, 0), hcursor)

                    bmpinfo = hbmp.GetInfo()
                    bmpstr = hbmp.GetBitmapBits(True)
                    cursor = Image.frombuffer(
                        "RGB",
                        (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                        bmpstr,
                        "raw",
                        "BGRX",
                        0,
                        1,
                    ).convert("RGBA")

                    win32gui.DestroyIcon(hcursor)
                    win32gui.DeleteObject(hbmp.GetHandle())
                    hdc.DeleteDC()

                    pixdata = cursor.load()

                    width, height = cursor.size
                    for y in range(height):
                        for x in range(width):
                            if pixdata[x, y] == (0, 0, 0, 255):
                                pixdata[x, y] = (0, 0, 0, 0)

                    hotspot = win32gui.GetIconInfo(hcursor)[1:3]

                    return (cursor, hotspot)

                ratio = ctypes.windll.shcore.GetScaleFactorForDevice(0) / 100

                img = ImageGrab.grab(bbox=None, include_layered_windows=True)

                try:
                    cursor, (hotspotx, hotspoty) = get_cursor()

                    pos_win = win32gui.GetCursorPos()
                    pos = (
                        round(pos_win[0] * ratio - hotspotx),
                        round(pos_win[1] * ratio - hotspoty),
                    )

                    img.paste(cursor, pos, cursor)
                except Exception as e:
                    logger.warning(
                        f"Failed to capture cursor on Windows, screenshot will not have a cursor. Error: {e}"
                    )

                png_data = _encode_png_bytes(img)

            elif user_platform == "Linux":
                with Xcursor() as cursor_obj:
                    imgarray = cursor_obj.getCursorImageArrayFast()
                    cursor_img = Image.fromarray(imgarray)
                    screenshot = pyautogui.screenshot()
                    cursor_x, cursor_y = pyautogui.position()
                    screenshot.paste(cursor_img, (cursor_x, cursor_y), cursor_img)
                    png_data = _encode_png_bytes(screenshot)

            elif user_platform == "Darwin":  # (Mac OS)
                # screencapture needs a path. Give every request a unique file,
                # read it fully, then respond from immutable bytes.
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as temp:
                    temp_path = Path(temp.name)
                try:
                    subprocess.run(
                        ["screencapture", "-C", str(temp_path)],
                        check=True,
                        timeout=TIMEOUT,
                    )
                    png_data = _validate_png_bytes(temp_path.read_bytes())
                finally:
                    temp_path.unlink(missing_ok=True)
            else:
                raise RuntimeError(
                    f"The platform you're using ({user_platform}) is not currently supported"
                )

            # Returning bytes prevents Flask from streaming a path while another
            # threaded request rewrites that same file.
            return Response(png_data, mimetype="image/png")
        except Exception as e:
            logger.exception("Screenshot capture failed: %s", e)
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": str(e),
                        "hint": "Check DISPLAY/X is set and pyautogui can capture (Linux); VM may be under load or display not ready.",
                    }
                ),
                500,
            )
