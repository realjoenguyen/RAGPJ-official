"""Monitor process, port, and environment helpers."""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import time
from collections.abc import Iterable
from typing import Optional


_MONITOR_PROCESS_PATTERN = "python monitor/main.py"
_SIGTERM_GRACE_S = 2.0
_PROCESS_EXIT_POLL_INTERVAL_S = 0.2
_PORT_RELEASE_POLL_INTERVAL_S = 0.1
_PORT_RELEASE_MAX_POLLS = 6
_PORT_FALLBACK_MAX_TRIES = 50

# Singularity VM hostfwd pool base ports (mirror of
# desktop_env/providers/singularity/constants.py). Local VMs allocate from these
# bases upward; their cleanup SIGTERMs any listener on the VM's reserved ports,
# so the monitor must bind outside these ranges to avoid collateral kills.
_VM_POOL_BASES = (2222, 3390, 5000, 5700, 7100, 8006, 8080, 9222)
_VM_POOL_SPAN = 128
_SAFE_DEFAULT_FLASK_PORT = 9090  # between VLC (<=8207) and Chromium (>=9222)


def _port_in_vm_pool(port: int) -> bool:
    return any(base <= port < base + _VM_POOL_SPAN for base in _VM_POOL_BASES)


def _port_is_bindable(host: str, port: int) -> bool:
    """Return True if a Flask-like IPv4 listener can bind host:port."""
    bind_host = host or "0.0.0.0"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind_host, port))
            return True
    except OSError:
        return False


def _next_bindable_monitor_port(
    host: str,
    requested_port: int,
    *,
    max_tries: int = _PORT_FALLBACK_MAX_TRIES,
) -> int | None:
    """Return the next bindable non-VM-pool port after requested_port."""
    for candidate in range(requested_port + 1, requested_port + max_tries + 1):
        if _port_in_vm_pool(candidate):
            continue
        if _port_is_bindable(host, candidate):
            return candidate
    return None


def _default_flask_port() -> int:
    env_val = os.getenv("FLASK_PORT")
    if env_val:
        try:
            return int(env_val)
        except ValueError:
            pass
    return _SAFE_DEFAULT_FLASK_PORT


def _port_fallback_enabled() -> bool:
    """Return whether monitor startup may use a nearby port if bind fails."""
    if os.getenv("MONITOR_PORT_FALLBACK") is not None:
        return _env_flag("MONITOR_PORT_FALLBACK", default=True)
    return _env_flag("FLASK_PORT_FALLBACK", default=True)


def _is_reloader_child_process() -> bool:
    """Return True when running inside the Werkzeug reloader child."""
    return os.environ.get("WERKZEUG_RUN_MAIN") == "true"


def _should_replace_existing_process_on_port(
    *,
    use_reloader: bool,
    replace_existing_on_port: bool,
    is_reloader_child: bool,
) -> bool:
    """Only replace an existing listener when the user explicitly opted in."""
    if not replace_existing_on_port:
        return False
    return not use_reloader or not is_reloader_child


def _pid_alive(pid: int) -> bool:
    """Return True iff `pid` is still a live process we can signal."""
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    except Exception:
        return False


def _env_flag(name: str, *, default: bool = False) -> bool:
    """Parse a boolean environment variable with an explicit default."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_pids_from_lines(lines: Iterable[str]) -> set[int]:
    """Parse integer PIDs from command output lines."""
    pids: set[int] = set()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            pids.add(int(line))
        except ValueError:
            continue
    return pids


def _lookup_pids(command: list[str]) -> set[int]:
    """Run a best-effort PID lookup command."""
    try:
        proc = subprocess.run(
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except Exception:
        return set()
    return _parse_pids_from_lines(proc.stdout.splitlines())


def _listener_pids_on_port(port: int) -> set[int]:
    """Return the set of listener PIDs currently bound to the given TCP port.

    Uses ``ss`` (kernel socket table query) instead of ``lsof`` because ``lsof``
    walks /proc/*/fd for every process, which can be very slow on shared nodes.
    """
    try:
        proc = subprocess.run(
            ["ss", "-tlnp", f"sport = :{port}"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except Exception:
        return set()

    pids: set[int] = set()
    for match in re.finditer(r"pid=(\d+)", proc.stdout):
        pids.add(int(match.group(1)))
    return pids


def _resolve_monitor_bind_port(host: str, requested_port: int) -> int:
    """Resolve the port to bind after best-effort old-listener cleanup."""
    if _port_is_bindable(host, requested_port):
        return requested_port

    if not _port_fallback_enabled():
        print(
            f"Port {requested_port} is still unavailable and port fallback is disabled.",
            flush=True,
        )
        return requested_port

    fallback_port = _next_bindable_monitor_port(host, requested_port)
    if fallback_port is None:
        print(
            f"Port {requested_port} is still unavailable and no fallback port was "
            f"found within {_PORT_FALLBACK_MAX_TRIES} attempts.",
            flush=True,
        )
        return requested_port

    remaining_pids = _listener_pids_on_port(requested_port)
    if remaining_pids:
        reason = (
            f"remaining listener PID(s): {', '.join(map(str, sorted(remaining_pids)))}"
        )
    else:
        reason = "no killable listener PID was visible"
    print(
        f"Port {requested_port} is still unavailable ({reason}); using port "
        f"{fallback_port} instead.",
        flush=True,
    )
    return fallback_port


def _monitor_process_pids() -> set[int]:
    """Return monitor process PIDs, including ones stuck before bind()."""
    return _lookup_pids(["pgrep", "-f", _MONITOR_PROCESS_PATTERN])


def _terminate_processes_on_port(port: int) -> list[int]:
    """Terminate existing monitor processes by port and command pattern."""
    current_pid = os.getpid()
    parent_pid = os.getppid()
    pids = _listener_pids_on_port(port) | _monitor_process_pids()

    # Never kill ourselves, our parent, or siblings in the same process group.
    safe_pids = {current_pid, parent_pid}
    try:
        our_pgid = os.getpgid(0)
        safe_pids |= {pid for pid in pids if os.getpgid(pid) == our_pgid}
    except OSError:
        pass
    pids -= safe_pids

    terminated = []
    for pid in sorted(pids):
        try:
            os.kill(pid, signal.SIGTERM)
            terminated.append(pid)
        except Exception:
            continue
    return terminated


def _wait_for_process_exit(
    pids: Iterable[int],
    *,
    grace_s: float,
    poll_interval_s: float = _PROCESS_EXIT_POLL_INTERVAL_S,
) -> list[int]:
    """Wait up to `grace_s` for processes to exit; return the remaining PIDs."""
    remaining = sorted({pid for pid in pids if pid != os.getpid()})
    deadline = time.time() + grace_s
    while remaining and time.time() < deadline:
        remaining = [pid for pid in remaining if _pid_alive(pid)]
        if remaining:
            time.sleep(poll_interval_s)
    return remaining


def _signal_processes(pids: Iterable[int], sig: int) -> list[int]:
    """Send a signal to the given processes, skipping dead/self PIDs."""
    signaled = []
    for pid in sorted({pid for pid in pids if pid != os.getpid()}):
        if not _pid_alive(pid):
            continue
        try:
            os.kill(pid, sig)
            signaled.append(pid)
        except Exception:
            continue
    return signaled


def _wait_for_port_release(
    port: int, *, ignored_pids: Optional[Iterable[int]] = None
) -> bool:
    """Poll briefly until no process other than ignored PIDs is listening on the port."""
    ignored = set(ignored_pids or ())
    ignored.add(os.getpid())
    for _ in range(_PORT_RELEASE_MAX_POLLS):
        remaining = _listener_pids_on_port(port) - ignored
        if not remaining:
            return True
        time.sleep(_PORT_RELEASE_POLL_INTERVAL_S)
    return False


def _replace_existing_listener_on_port(port: int) -> None:
    """Terminate any existing monitor listeners on the target port."""
    terminated_pids = _terminate_processes_on_port(port)
    for pid in terminated_pids:
        print(f"Terminating process {pid} on port {port}...", flush=True)
    if not terminated_pids:
        return

    stubborn_pids = _wait_for_process_exit(terminated_pids, grace_s=_SIGTERM_GRACE_S)
    for pid in _signal_processes(stubborn_pids, signal.SIGKILL):
        print(
            f"SIGKILL process {pid} on port {port} (did not exit on SIGTERM).",
            flush=True,
        )
    _wait_for_port_release(port)
