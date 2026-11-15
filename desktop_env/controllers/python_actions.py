import json
import os
import random
from typing import Any, Callable, Dict, Optional, Union

import requests

from desktop_env.actions import KEYBOARD_KEYS
from desktop_env.qga_policy import qga_allowed_for_current_mode
from desktop_env.controllers.python_utils import _JSON_HEADERS


class PythonActionMixin:
    _http: requests.Session
    http_server: str

    def execute_python_command(self, command: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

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
        raise NotImplementedError

    def execute_action(self, action: Union[Dict[str, Any], str]) -> None:
        """
        Executes an action on the server computer.
        """
        # Handle string actions
        if isinstance(action, str):
            if action in ["WAIT", "FAIL", "DONE"] or action.startswith("CALL_HUMAN:"):
                return
            raise Exception(f"Unknown action: {action}")

        # Handle dictionary actions
        if action.get("action_type") in [
            "WAIT",
            "FAIL",
            "DONE",
            "CALL_HUMAN",
        ]:
            return

        action_type = action["action_type"]
        parameters = (
            action["parameters"]
            if "parameters" in action
            else {param: action[param] for param in action if param != "action_type"}
        )
        move_mode = random.choice(
            [
                "pyautogui.easeInQuad",
                "pyautogui.easeOutQuad",
                "pyautogui.easeInOutQuad",
                "pyautogui.easeInBounce",
                "pyautogui.easeInElastic",
            ]
        )
        duration = random.uniform(0.5, 1)

        if action_type == "MOVE_TO":
            if not parameters:
                self.execute_python_command("pyautogui.moveTo()")
            elif "x" in parameters and "y" in parameters:
                x = parameters["x"]
                y = parameters["y"]
                self.execute_python_command(
                    f"pyautogui.moveTo({x}, {y}, {duration}, {move_mode})"
                )
            else:
                raise Exception(f"Unknown parameters: {parameters}")

        elif action_type == "CLICK":
            if not parameters:
                self.execute_python_command("pyautogui.click()")
            elif "button" in parameters and "x" in parameters and "y" in parameters:
                button = parameters["button"]
                x = parameters["x"]
                y = parameters["y"]
                if "num_clicks" in parameters:
                    num_clicks = parameters["num_clicks"]
                    self.execute_python_command(
                        f"pyautogui.click(button='{button}', x={x}, y={y}, clicks={num_clicks})"
                    )
                else:
                    self.execute_python_command(
                        f"pyautogui.click(button='{button}', x={x}, y={y})"
                    )
            elif (
                "button" in parameters
                and "x" not in parameters
                and "y" not in parameters
            ):
                button = parameters["button"]
                if "num_clicks" in parameters:
                    num_clicks = parameters["num_clicks"]
                    self.execute_python_command(
                        f"pyautogui.click(button='{button}', clicks={num_clicks})"
                    )
                else:
                    self.execute_python_command(f"pyautogui.click(button='{button}')")
            elif "button" not in parameters and "x" in parameters and "y" in parameters:
                x = parameters["x"]
                y = parameters["y"]
                if "num_clicks" in parameters:
                    num_clicks = parameters["num_clicks"]
                    self.execute_python_command(
                        f"pyautogui.click(x={x}, y={y}, clicks={num_clicks})"
                    )
                else:
                    self.execute_python_command(f"pyautogui.click(x={x}, y={y})")
            else:
                raise Exception(f"Unknown parameters: {parameters}")

        elif action_type == "MOUSE_DOWN":
            if not parameters:
                self.execute_python_command("pyautogui.mouseDown()")
            elif "button" in parameters:
                button = parameters["button"]
                self.execute_python_command(f"pyautogui.mouseDown(button='{button}')")
            else:
                raise Exception(f"Unknown parameters: {parameters}")

        elif action_type == "MOUSE_UP":
            if not parameters:
                self.execute_python_command("pyautogui.mouseUp()")
            elif "button" in parameters:
                button = parameters["button"]
                self.execute_python_command(f"pyautogui.mouseUp(button='{button}')")
            else:
                raise Exception(f"Unknown parameters: {parameters}")

        elif action_type == "RIGHT_CLICK":
            if not parameters:
                self.execute_python_command("pyautogui.rightClick()")
            elif "x" in parameters and "y" in parameters:
                x = parameters["x"]
                y = parameters["y"]
                self.execute_python_command(f"pyautogui.rightClick(x={x}, y={y})")
            else:
                raise Exception(f"Unknown parameters: {parameters}")

        elif action_type == "DOUBLE_CLICK":
            if not parameters:
                self.execute_python_command("pyautogui.doubleClick()")
            elif "x" in parameters and "y" in parameters:
                x = parameters["x"]
                y = parameters["y"]
                self.execute_python_command(f"pyautogui.doubleClick(x={x}, y={y})")
            else:
                raise Exception(f"Unknown parameters: {parameters}")

        elif action_type == "DRAG_TO":
            if "x" in parameters and "y" in parameters:
                x = parameters["x"]
                y = parameters["y"]
                self.execute_python_command(
                    f"pyautogui.dragTo({x}, {y}, duration=1.0, button='left', mouseDownUp=True)"
                )

        elif action_type == "SCROLL":
            # todo: check if it is related to the operating system, as https://github.com/TheDuckAI/DuckTrack/blob/main/ducktrack/playback.py pointed out
            if "dx" in parameters and "dy" in parameters:
                dx = parameters["dx"]
                dy = parameters["dy"]
                self.execute_python_command(f"pyautogui.hscroll({dx})")
                self.execute_python_command(f"pyautogui.vscroll({dy})")
            elif "dx" in parameters and "dy" not in parameters:
                dx = parameters["dx"]
                self.execute_python_command(f"pyautogui.hscroll({dx})")
            elif "dx" not in parameters and "dy" in parameters:
                dy = parameters["dy"]
                self.execute_python_command(f"pyautogui.vscroll({dy})")
            else:
                raise Exception(f"Unknown parameters: {parameters}")

        elif action_type == "TYPING":
            if "text" not in parameters:
                raise Exception(f"Unknown parameters: {parameters}")
            # deal with special ' and \ characters
            # text = parameters["text"].replace("\\", "\\\\").replace("'", "\\'")
            # self.execute_python_command(f"pyautogui.typewrite('{text}')")
            text = parameters["text"]
            self.execute_python_command("pyautogui.typewrite({:})".format(repr(text)))

        elif action_type == "PRESS":
            if "key" not in parameters:
                raise Exception(f"Unknown parameters: {parameters}")
            key = parameters["key"]
            if key.lower() not in KEYBOARD_KEYS:
                raise Exception(f"Key must be one of {KEYBOARD_KEYS}")
            self.execute_python_command(f"pyautogui.press('{key}')")

        elif action_type == "KEY_DOWN":
            if "key" not in parameters:
                raise Exception(f"Unknown parameters: {parameters}")
            key = parameters["key"]
            if key.lower() not in KEYBOARD_KEYS:
                raise Exception(f"Key must be one of {KEYBOARD_KEYS}")
            self.execute_python_command(f"pyautogui.keyDown('{key}')")

        elif action_type == "KEY_UP":
            if "key" not in parameters:
                raise Exception(f"Unknown parameters: {parameters}")
            key = parameters["key"]
            if key.lower() not in KEYBOARD_KEYS:
                raise Exception(f"Key must be one of {KEYBOARD_KEYS}")
            self.execute_python_command(f"pyautogui.keyUp('{key}')")

        elif action_type == "HOTKEY":
            if "keys" not in parameters:
                raise Exception(f"Unknown parameters: {parameters}")
            keys = parameters["keys"]
            if not isinstance(keys, list):
                raise Exception("Keys must be a list of keys")
            # Map Linux-standard 'super' to pyautogui's 'win' key name
            _super_to_win = {
                "super": "win",
                "superleft": "winleft",
                "superright": "winright",
            }
            normalized_keys = []
            for key in keys:
                if not isinstance(key, str):
                    raise Exception("Keys must be a list of keys")
                normalized_keys.append(_super_to_win.get(key.lower(), key))
            keys = normalized_keys
            for key in keys:
                if key.lower() not in KEYBOARD_KEYS:
                    raise Exception(f"Key must be one of {KEYBOARD_KEYS}")

            keys_para_rep = "', '".join(keys)
            self.execute_python_command(f"pyautogui.hotkey('{keys_para_rep}')")

        elif action_type in ["WAIT", "FAIL", "DONE"]:
            pass

        else:
            raise Exception(f"Unknown action type: {action_type}")

    # Additional info
    def get_vm_platform(self):
        """
        Gets the size of the vm screen.
        """
        result = self.execute_python_command(
            "import platform; print(platform.system())"
        )
        if result is None:
            return None
        return result["output"].strip()

    def get_active_window_name(self) -> Optional[str]:
        """Name of the currently focused window on the guest (via xdotool).

        Used by the browser-loading settle gate to decide whether the active
        window is a browser before querying CDP. Returns None if the command
        fails or produces no output — callers must treat None as "unknown".
        """
        snippet = (
            "import subprocess; "
            "print(subprocess.run("
            "['xdotool', 'getactivewindow', 'getwindowname'], "
            "capture_output=True, text=True, timeout=2).stdout.strip())"
        )
        result = self.execute_python_command(snippet)
        if not isinstance(result, dict):
            return None
        out = result.get("output") or result.get("stdout") or ""
        return out.strip() or None

    def get_vm_screen_size(self):
        """
        Gets the size of the vm screen.
        """
        return self._request_with_retries(
            "POST",
            "/screen_size",
            operation="get the screen size",
            success_message="Got screen size successfully",
            transform=lambda response: response.json(),
        )

    def get_vm_window_size(self, app_class_name: str):
        """
        Gets the size of the vm app window.
        """
        return self._request_with_retries(
            "POST",
            "/window_size",
            operation="get the window size",
            success_message="Got window size successfully",
            transform=lambda response: response.json(),
            data={"app_class_name": app_class_name},
        )

    def get_vlc_video_rect(self) -> Optional[Dict[str, Any]]:
        """Return VLC's video-surface rect {x,y,width,height,fullscreen} or None.

        Used by GT-Rollout STATE1 to mask video-frame drift from dhash
        comparison. Returns None if VLC isn't running or the endpoint
        is unavailable.
        """
        qga = getattr(self, "_qga_client", None)
        qga_first = os.environ.get("OSWORLD_QGA_EXECUTE_FIRST", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
            "y",
        }
        qga_strict = os.environ.get("OSWORLD_QGA_STRICT", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
            "y",
        }
        if qga_allowed_for_current_mode() and qga_first and qga is not None:
            script = r"""
import json
try:
    from Xlib import X, display
    import Xlib.error
    d = display.Display()
    try:
        root = d.screen().root
        client_list = root.get_full_property(
            d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType
        )
        out = None
        if client_list is not None:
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
                    out = {
                        "x": int(-abs_pos.x),
                        "y": int(-abs_pos.y),
                        "width": int(g.width),
                        "height": int(g.height),
                        "fullscreen": is_fs,
                    }
                    break
                except Xlib.error.XError:
                    continue
        print(json.dumps(out))
    finally:
        d.close()
except Exception:
    print("null")
"""
            try:
                result = qga.execute_python(script, timeout=5)
                if int(result.get("returncode", 0)) == 0:
                    data = json.loads((result.get("output") or "null").strip() or "null")
                    return data if isinstance(data, dict) else None
            except Exception:
                if qga_strict:
                    return None
            if qga_strict:
                return None

        try:
            r = self._http.post(self.http_server + "/vlc_video_rect", timeout=3)
            if r.status_code != 200:
                return None
            data = r.json()
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def get_vm_wallpaper(self):
        """
        Gets the wallpaper of the vm.
        """
        return self._request_with_retries(
            "POST",
            "/wallpaper",
            operation="get the wallpaper",
            success_message="Got wallpaper successfully",
            transform=lambda response: response.content,
        )

    def get_vm_desktop_path(self) -> Optional[str]:
        """
        Gets the desktop path of the vm.
        """
        return self._request_with_retries(
            "POST",
            "/desktop_path",
            operation="get the desktop path",
            success_message="Got desktop path successfully",
            transform=lambda response: response.json()["desktop_path"],
        )

    def get_vm_directory_tree(self, path) -> Optional[Dict[str, Any]]:
        """
        Gets the directory tree of the vm.
        """
        payload = json.dumps({"path": path})
        return self._request_with_retries(
            "POST",
            "/list_directory",
            operation="get directory tree",
            success_message="Got directory tree successfully",
            transform=lambda response: response.json()["directory_tree"],
            headers=_JSON_HEADERS,
            data=payload,
        )
