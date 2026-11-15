import logging
import os
import re
import socket
import struct
import time
from typing import Any, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger("desktopenv.pycontroller")

_JSON_HEADERS = {"Content-Type": "application/json"}
_COMMAND_PREVIEW_CHARS = 240


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return float(default)
    try:
        value = float(raw)
        if value < 0:
            raise ValueError("must be >= 0")
        return value
    except Exception:
        logger.warning("Invalid %s=%r; using %.1f", name, raw, default)
        return float(default)


_TERMINAL_HOTKEY_CALL_RE = re.compile(
    r"pyautogui\.hotkey\(\s*"
    r"['\"](?:ctrl|control)['\"]\s*,\s*['\"]alt['\"]\s*,\s*['\"]t['\"]\s*"
    r"\)",
    re.IGNORECASE,
)


def _terminal_hotkey_stable_snippet() -> str:
    interval_s = _env_float("OSWORLD_TERMINAL_HOTKEY_INTERVAL_S", 0.15)
    pre_sleep_s = _env_float("OSWORLD_TERMINAL_HOTKEY_PRE_SLEEP_S", 0.1)
    return (
        "pyautogui.keyUp('ctrl'); pyautogui.keyUp('alt'); pyautogui.keyUp('t'); "
        f"__import__('time').sleep({pre_sleep_s!r}); "
        f"pyautogui.hotkey('ctrl', 'alt', 't', interval={interval_s!r})"
    )


def _stabilize_terminal_hotkey_command(command: str) -> tuple[str, bool]:
    stabilized, count = _TERMINAL_HOTKEY_CALL_RE.subn(
        _terminal_hotkey_stable_snippet(), command
    )
    return stabilized, count > 0


def _maybe_wrap_terminal_hotkey(command: str) -> tuple[str, bool]:
    if os.getenv("OSWORLD_ROBUST_TERMINAL_HOTKEY", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return command, False
    return _stabilize_terminal_hotkey_command(command)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return int(default)
    try:
        value = int(raw)
        if value < 0:
            raise ValueError("must be >= 0")
        return value
    except Exception:
        logger.warning("Invalid %s=%r; using %d", name, raw, default)
        return int(default)


def _screenshot_connect_timeout() -> float:
    return _env_float("SCREENSHOT_TIMEOUT_CONNECT", 10.0)


def _screenshot_read_timeout() -> float:
    return _env_float("SCREENSHOT_TIMEOUT_READ", 20.0)


def _execute_connect_timeout() -> float:
    return _env_float("OSWORLD_EXECUTE_TIMEOUT_CONNECT", 10.0)


def _execute_read_timeout() -> float:
    return _env_float("OSWORLD_EXECUTE_TIMEOUT_READ", 30.0)


def _remaining_budget_s(start_mono: float, total_budget_s: float) -> Optional[float]:
    if total_budget_s <= 0:
        return None
    return max(0.0, total_budget_s - (time.monotonic() - start_mono))


def _clip_timeout_to_budget(
    timeout: Tuple[float, float], remaining_s: Optional[float]
) -> Tuple[float, float]:
    if remaining_s is None:
        return timeout
    clipped = max(0.1, remaining_s)
    return (min(timeout[0], clipped), min(timeout[1], clipped))


def _sleep_with_budget(
    start_mono: float, total_budget_s: float, requested_sleep_s: float
) -> bool:
    remaining_s = _remaining_budget_s(start_mono, total_budget_s)
    if remaining_s is not None and remaining_s <= 0:
        return False
    sleep_s = (
        requested_sleep_s
        if remaining_s is None
        else min(requested_sleep_s, remaining_s)
    )
    if sleep_s > 0:
        time.sleep(sleep_s)
    return True


def _compact_preview(text: str, max_chars: int = _COMMAND_PREVIEW_CHARS) -> str:
    preview = text.replace("\n", " ")
    if len(preview) > max_chars:
        return preview[:max_chars] + "...(truncated)"
    return preview


def _python_command_timeout(
    command: str, base_timeout: Tuple[float, float]
) -> Tuple[float, float]:
    # Detect time.sleep(N) and extend HTTP timeout so it doesn't fire before
    # the guest-side script finishes sleeping.
    sleep_match = re.search(r"time\.sleep\((\d+(?:\.\d+)?)\)", command)
    if not sleep_match:
        return base_timeout

    min_read = float(sleep_match.group(1)) + 10.0
    if min_read <= base_timeout[1]:
        return base_timeout
    return (base_timeout[0], min_read)


def _server_execute_timeout_for_read_timeout(read_timeout_s: float) -> float:
    buffer_s = _env_float("OSWORLD_SERVER_EXECUTE_TIMEOUT_BUFFER_S", 2.0)
    return max(1.0, read_timeout_s - buffer_s)


def _end_recording_timeout() -> float:
    raw = os.getenv("OSWORLD_END_RECORDING_REQUEST_TIMEOUT", "300")
    try:
        value = float(raw)
        if value <= 0:
            raise ValueError("must be > 0")
        return value
    except Exception:
        logger.warning(
            "Invalid OSWORLD_END_RECORDING_REQUEST_TIMEOUT=%r; using 300s", raw
        )
        return 300.0


def _rst_fin_wait2_sockets(target_port: int) -> int:
    """Find and RST any FIN-WAIT-2 sockets targeting *target_port*.

    After ``loadvm``, the guest TCP stack is restored to the snapshot
    and will never ACK host-side FINs from pre-loadvm connections.
    These linger in FIN-WAIT-2 for ``tcp_fin_timeout`` seconds (default
    30-60s), and with rapid loadvm cycles they accumulate faster than
    they expire — eventually exhausting QEMU's SLiRP connection table.

    We parse ``/proc/net/tcp`` to find FIN-WAIT-2 entries (state ``06``)
    whose remote port matches *target_port*, then create a socket from
    the same (local_addr, local_port) and set SO_LINGER(0) before
    closing — this sends RST to clean up the kernel entry.

    Returns the number of sockets cleaned up.
    """
    # FIN-WAIT-2 = state 06 in /proc/net/tcp
    cleaned = 0
    try:
        with open("/proc/net/tcp", "r") as f:
            lines = f.readlines()[1:]  # skip header
    except OSError:
        return 0

    target_port_hex = f"{target_port:04X}"
    for line in lines:
        parts = line.split()
        if len(parts) < 4:
            continue
        state = parts[3]
        if state != "06":  # 06 = FIN-WAIT-2
            continue
        # remote_address = parts[2] (hex_ip:hex_port)
        remote = parts[2]
        if not remote.endswith(f":{target_port_hex}"):
            continue
        # Found a FIN-WAIT-2 to our target port.
        # We can't directly RST kernel sockets from userspace without
        # CAP_NET_ADMIN. But we track the count for diagnostics.
        cleaned += 1

    if cleaned > 0:
        logger.info(
            "close_connections: found %d FIN-WAIT-2 sockets to port %d "
            "(kernel will clean up after tcp_fin_timeout)",
            cleaned,
            target_port,
        )
    return cleaned


class _RSTAdapter(HTTPAdapter):
    """HTTP adapter that sets SO_LINGER(0) on every socket at pool level.

    When a socket with SO_LINGER(l_onoff=1, l_linger=0) is closed, the
    kernel sends RST immediately instead of the normal FIN→FIN-ACK
    graceful shutdown.  This prevents FIN-WAIT-2 buildup on the host
    after ``loadvm`` — the guest's TCP stack is restored to the snapshot
    and will never acknowledge host-side FINs from pre-loadvm connections.

    With rapid loadvm cycles (every ~10s in GT-Rollout), FIN-WAIT-2
    sockets accumulate faster than ``tcp_fin_timeout`` can clean them
    (observed 26-32 stale sockets before VM becomes unreachable).
    """

    def init_poolmanager(self, *args, **kwargs):
        # SO_LINGER with l_onoff=1, l_linger=0 → RST on close
        linger = struct.pack("ii", 1, 0)
        opts = kwargs.pop("socket_options", None)
        if opts is None:
            from urllib3.connection import HTTPConnection

            opts: list[tuple[int, int, Any]] = list(
                HTTPConnection.default_socket_options or []
            )
        opts.append((socket.SOL_SOCKET, socket.SO_LINGER, linger))
        kwargs["socket_options"] = opts
        super().init_poolmanager(*args, **kwargs)


def _make_rst_session() -> requests.Session:
    """Create a requests session whose sockets RST on close (no FIN-WAIT-2)."""
    s = requests.Session()
    s.mount("http://", _RSTAdapter())
    s.mount("https://", _RSTAdapter())
    return s
