"""Semantic readiness for commands submitted in GNOME Terminal."""

from __future__ import annotations

import os
import re
from typing import Any, Optional


_FALSE_VALUES = {"0", "false", "no", "off"}
_DEFAULT_PROCESS_ALLOWLIST = frozenset({"find"})
_PYAUTOGUI_ENTER_RE = re.compile(
    r"pyautogui\.(?:hotkey|press)\(\s*['\"](?:enter|return)['\"]",
    re.IGNORECASE,
)
_XDOTOOL_ENTER_RE = re.compile(
    r"['\"]xdotool['\"].{0,240}['\"]key['\"].{0,240}"
    r"['\"](?:Return|KP_Enter)['\"]",
    re.IGNORECASE | re.DOTALL,
)

_TERMINAL_FOREGROUND_PROBE = r"""
import os
import subprocess

def run(argv, timeout=0.4):
    try:
        return subprocess.check_output(
            argv,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env={**os.environ, "DISPLAY": ":0"},
        ).strip()
    except Exception:
        return ""

wid = run(["xdotool", "getactivewindow"])
wm_class = run(["xprop", "-id", wid, "WM_CLASS"]).lower() if wid else ""
if not wid or "terminal" not in wm_class:
    print("OUTSIDE")
    raise SystemExit

try:
    window_pid = int(run(["xdotool", "getwindowpid", wid]))
except Exception:
    print("UNKNOWN:no_window_pid")
    raise SystemExit

processes = {}
for name in os.listdir("/proc"):
    if not name.isdigit():
        continue
    try:
        raw = open(f"/proc/{name}/stat", encoding="utf-8").read()
        close = raw.rfind(")")
        comm = raw[raw.find("(") + 1 : close]
        fields = raw[close + 2 :].split()
        processes[int(name)] = {
            "ppid": int(fields[1]),
            "pgrp": int(fields[2]),
            "tty": int(fields[4]),
            "tpgid": int(fields[5]),
            "comm": comm,
        }
    except Exception:
        pass

descendants = {window_pid}
changed = True
while changed:
    changed = False
    for pid, info in processes.items():
        if pid not in descendants and info["ppid"] in descendants:
            descendants.add(pid)
            changed = True

shells = {"bash", "dash", "fish", "sh", "zsh"}
foreground = [
    (pid, info)
    for pid, info in processes.items()
    if pid in descendants
    and info["tty"] != 0
    and info["tpgid"] > 0
    and info["pgrp"] == info["tpgid"]
]
busy = sorted({info["comm"] for _pid, info in foreground if info["comm"] not in shells})
if busy:
    print("BUSY:" + ",".join(busy))
elif any(info["comm"] in shells for _pid, info in foreground):
    print("READY")
else:
    print("UNKNOWN:no_foreground")
"""


def _action_code(action: Any) -> str:
    if isinstance(action, str):
        return action
    if isinstance(action, dict):
        return str(action.get("command") or action.get("action") or "")
    return ""


def looks_like_terminal_submit_action(action: Any) -> bool:
    """Return whether grounded code submits the current terminal input."""
    code = _action_code(action)
    return bool(
        code and (_PYAUTOGUI_ENTER_RE.search(code) or _XDOTOOL_ENTER_RE.search(code))
    )


class TerminalCommandLoadingTracker:
    """Block visual settle while a tracked terminal foreground job runs."""

    extend_while_target_active = False

    def __init__(
        self,
        controller: Any,
        *,
        ready_polls: Optional[int] = None,
        process_allowlist: Optional[set[str]] = None,
    ) -> None:
        self._http = getattr(controller, "_http", None)
        self._base_url = str(getattr(controller, "http_server", "") or "").rstrip("/")
        configured_polls = int(os.environ.get("GT_TERMINAL_COMMAND_READY_POLLS", "2"))
        self._ready_polls_required = max(
            1, int(ready_polls if ready_polls is not None else configured_polls)
        )
        self.extended_max_s = max(
            5.0, float(os.environ.get("GT_TERMINAL_COMMAND_SETTLE_MAX_S", "120"))
        )
        configured_processes = {
            name.strip().lower()
            for name in os.environ.get(
                "GT_TERMINAL_COMMAND_PROCESS_ALLOWLIST",
                ",".join(sorted(_DEFAULT_PROCESS_ALLOWLIST)),
            ).split(",")
            if name.strip()
        }
        self._process_allowlist = (
            {name.strip().lower() for name in process_allowlist if name.strip()}
            if process_allowlist is not None
            else configured_processes
        )
        self._ready_polls = 0
        self._probe_failures = 0
        self.target_active = False

    def __call__(self) -> bool:
        return self.is_loading()

    def _probe(self) -> Optional[str]:
        if self._http is None or not self._base_url:
            return None
        try:
            response = self._http.post(
                f"{self._base_url}/execute",
                json={
                    "command": ["python", "-c", _TERMINAL_FOREGROUND_PROBE],
                    "shell": False,
                    "timeout": 1.2,
                },
                timeout=(0.2, 1.5),
                headers={"Connection": "close"},
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("returncode") not in (None, 0):
                return None
            output = str(payload.get("output") or "").strip()
            return output.splitlines()[-1] if output else None
        except Exception:
            return None

    def is_loading(self) -> bool:
        verdict = self._probe()
        if verdict is None or verdict.startswith("UNKNOWN"):
            self._ready_polls = 0
            self._probe_failures += 1
            return self._probe_failures == 1

        self._probe_failures = 0
        if verdict == "OUTSIDE":
            self.target_active = False
            self._ready_polls = 0
            return False

        if verdict.startswith("BUSY:"):
            foreground_processes = {
                name.strip().lower()
                for name in verdict.partition(":")[2].split(",")
                if name.strip()
            }
            tracked_processes = foreground_processes & self._process_allowlist
            if not tracked_processes:
                # Interactive foreground programs (sudo/password prompts,
                # editors, pagers, REPLs) may intentionally remain open. Do
                # not turn every Enter press into a 120-second settle wait.
                self.target_active = False
                self._ready_polls = 0
                return False
            self.target_active = True
            self._ready_polls = 0
            return True
        if verdict == "READY":
            self.target_active = True
            self._ready_polls += 1
            return self._ready_polls < self._ready_polls_required

        self._ready_polls = 0
        return True

    def close(self) -> None:
        """Compatibility with adaptive_settle's loading-check lifecycle."""


def build_terminal_command_loading_check(
    controller: Any,
    action: Any,
) -> Optional[TerminalCommandLoadingTracker]:
    if (
        os.environ.get("GT_TERMINAL_COMMAND_LOADING_CHECK", "1").strip().lower()
        in _FALSE_VALUES
        or not looks_like_terminal_submit_action(action)
        or not getattr(controller, "_http", None)
        or not getattr(controller, "http_server", None)
    ):
        return None
    return TerminalCommandLoadingTracker(controller)
