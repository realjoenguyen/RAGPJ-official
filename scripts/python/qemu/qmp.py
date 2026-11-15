"""QEMU QMP snapshot manager."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import threading
import time
import uuid
from itertools import count
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

from scripts.python.qemu.common import (
    QEMUIdentityError,
    QEMUMonitorError,
    SSHLocalForward,
    _acquire_snapshot_slot,
    _ssh_control_path,
    logger,
)

_QMP_JOB_ID_COUNTER = count(1)
_QMP_DIAG_MAX_CMD_CHARS = 220
_QMP_DIAG_MAX_KERNEL_LINES = 3


def _compact_diag_text(value: object, limit: int = _QMP_DIAG_MAX_CMD_CHARS) -> str:
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _read_int_file(path: str) -> Optional[int]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except Exception:
        return None
    if not raw or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _local_cgroup_memory_context() -> str:
    try:
        with open("/proc/self/cgroup", "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
    except Exception:
        return "local_cgroup_mem=unavailable"

    rel_path = ""
    for line in lines:
        if "::" in line:
            rel_path = line.split("::", 1)[1]
            break
    if not rel_path and lines:
        rel_path = lines[0].split(":", 2)[-1]

    node = os.path.join("/sys/fs/cgroup", rel_path.lstrip("/"))
    used_bytes: Optional[int] = None
    limit_bytes: Optional[int] = None
    limit_source = ""
    cur = node
    while cur and cur.startswith("/sys/fs/cgroup"):
        if used_bytes is None:
            used_bytes = _read_int_file(os.path.join(cur, "memory.current"))
        if limit_bytes is None:
            limit_bytes = _read_int_file(os.path.join(cur, "memory.max"))
            if limit_bytes is not None:
                limit_source = cur
                break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    if used_bytes is None or limit_bytes is None:
        return "local_cgroup_mem=unavailable"

    used_mb = used_bytes // (1024 * 1024)
    limit_mb = limit_bytes // (1024 * 1024)
    free_mb = max(0, limit_mb - used_mb)
    used_pct = (used_mb * 100.0 / limit_mb) if limit_mb else 0.0
    low = "; LOW_MEMORY" if free_mb < 4096 else ""
    return (
        f"local_cgroup_mem={used_mb}/{limit_mb}MB "
        f"({free_mb}MB free, {used_pct:.1f}% used, source={limit_source}){low}"
    )


def _snapshot_gate_context() -> str:
    try:
        from desktop_env.snapshot_gate import snapshot_gate_limit

        limit, env_var = snapshot_gate_limit()
    except Exception:
        return "snapshot_gate=unavailable"
    if limit == 0:
        return f"snapshot_gate={env_var}=0 disabled"
    return f"snapshot_gate={env_var}={limit} per-host"


class QMPQEMUSnapshotManager:
    """QEMU snapshot manager using QMP snapshot jobs.

    This is intentionally API-compatible with ``QEMUSnapshotManager`` for the
    methods GT-rollout uses. Snapshot-heavy ops still use the same per-host
    gate because QMP improves protocol reliability, not the underlying RAM/disk
    work done by QEMU.
    """

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float = 10.0,
        ssh_host: Optional[str] = None,
    ):
        self.remote_host = host
        self.remote_port = port
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._reader = None
        self._recv_buffer = b""
        self._ssh_tunnel: Optional[SSHLocalForward] = None
        self._local_port: Optional[int] = None
        self._monitor_lock = threading.RLock()
        self._qmp_id = 0
        self._events: List[Dict[str, Any]] = []
        self._snapshot_targets_cache: Optional[Tuple[str, List[str]]] = None
        self._screendump_direct_png_supported: Optional[bool] = None
        self._expected_overlay_path: Optional[str] = None
        self._expected_vmstate_path: Optional[str] = None

        is_local = host in ("localhost", "127.0.0.1", "")
        if ssh_host:
            self._ssh_host = ssh_host
        elif not is_local:
            self._ssh_host = host
        else:
            self._ssh_host = None

    def connect(self) -> None:
        """Open the QMP socket and negotiate capabilities."""
        try:
            if self._ssh_host:
                self._ssh_tunnel = SSHLocalForward(
                    self._ssh_host,
                    self.remote_port,
                    label="QMP SSH tunnel",
                )
                connect_host, connect_port = self._ssh_tunnel.open()
                self._local_port = connect_port
            else:
                connect_host = self.remote_host or "localhost"
                connect_port = self.remote_port

            self._sock = socket.create_connection(
                (connect_host, connect_port), timeout=self.timeout
            )
            self._sock.settimeout(self.timeout)
            greeting = self._read_qmp_message(timeout=self.timeout)
            if "QMP" not in greeting:
                raise QEMUMonitorError(f"Unexpected QMP greeting: {greeting!r}")
            self._qmp_execute("qmp_capabilities", timeout=self.timeout)
            self.assert_expected_block_identity(operation="QMP connect")
            print(
                f"  Connected to QMP monitor at {self.remote_host}:{self.remote_port}"
                + (
                    f" (via SSH tunnel on localhost:{self._local_port})"
                    if self._ssh_host
                    else ""
                )
            )
        except QEMUMonitorError:
            self.close()
            raise
        except Exception as e:
            self.close()
            raise QEMUMonitorError(
                f"Failed to connect to QMP monitor at {self.remote_host}:{self.remote_port}: {e}"
            ) from e

    def close(self) -> None:
        self._reader = None
        self._recv_buffer = b""
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._ssh_tunnel:
            self._ssh_tunnel.close()
            self._ssh_tunnel = None
            self._local_port = None

    def _reconnect(self) -> None:
        """Tear down and re-open the QMP socket + ssh tunnel.

        Called after a transient monitor failure (e.g. socket closed by a
        concurrent env.close() while a background rollout still holds a
        reference to this manager) so callers can retry without abandoning
        the task. The next operation re-enters _qmp_execute on a fresh
        connection.
        """
        with self._monitor_lock:
            try:
                self.close()
            except Exception:
                pass
            self.connect()

    def _ensure_connected(self) -> None:
        """Reconnect if the socket is missing. Race-safe across threads.

        Two callers seeing ``_sock is None`` will serialize on
        ``_monitor_lock``; the second one's re-check returns immediately
        so we don't churn through redundant reconnect cycles.
        """
        if self._sock is not None:
            return
        with self._monitor_lock:
            if self._sock is not None:
                return
            try:
                self.close()
            except Exception:
                pass
            self.connect()

    def _find_local_qemu_for_qmp_port(self) -> Tuple[Optional[int], Optional[str], str]:
        if self._ssh_host:
            return None, None, f"remote_qmp_host={self._ssh_host}"
        try:
            proc = subprocess.run(
                ["pgrep", "-u", str(os.getuid()), "-af", "qemu-system"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            )
        except Exception as e:
            return None, None, f"pgrep_error={_compact_diag_text(e, 80)}"

        qemu_lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
        port_token = f":{int(self.remote_port)}"
        for line in qemu_lines:
            try:
                pid_s, cmd = line.split(None, 1)
                pid = int(pid_s)
            except Exception:
                continue
            if "-qmp" in cmd and port_token in cmd:
                return pid, cmd, f"qemu_match_count={len(qemu_lines)}"
        return (
            None,
            None,
            (
                f"qemu_match_count={len(qemu_lines)}; "
                f"pgrep_note=no_qemu_match_for_qmp_port_{self.remote_port}"
            ),
        )

    def _proc_field_summary(self, pid: int) -> List[str]:
        parts: List[str] = []
        try:
            with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
                status = {}
                for line in f:
                    key, _, value = line.partition(":")
                    if key in {
                        "State",
                        "VmRSS",
                        "VmSwap",
                        "Threads",
                        "voluntary_ctxt_switches",
                        "nonvoluntary_ctxt_switches",
                    }:
                        status[key] = value.strip()
            if status.get("State"):
                parts.append(f"qemu_state={_compact_diag_text(status['State'], 40)}")
            if status.get("VmRSS"):
                parts.append(f"qemu_rss={_compact_diag_text(status['VmRSS'], 40)}")
            if status.get("VmSwap"):
                parts.append(f"qemu_swap={_compact_diag_text(status['VmSwap'], 40)}")
            if status.get("Threads"):
                parts.append(
                    f"qemu_threads={_compact_diag_text(status['Threads'], 20)}"
                )
            if status.get("voluntary_ctxt_switches"):
                parts.append(f"qemu_ctxt_vol={status['voluntary_ctxt_switches']}")
            if status.get("nonvoluntary_ctxt_switches"):
                parts.append(f"qemu_ctxt_invol={status['nonvoluntary_ctxt_switches']}")
        except Exception as e:
            parts.append(f"qemu_status_err={_compact_diag_text(e, 80)}")

        try:
            with open(f"/proc/{pid}/io", "r", encoding="utf-8") as f:
                io = {}
                for line in f:
                    key, _, value = line.partition(":")
                    if key.strip() in {
                        "read_bytes",
                        "write_bytes",
                        "cancelled_write_bytes",
                    }:
                        io[key.strip()] = value.strip()
            for key in ("read_bytes", "write_bytes", "cancelled_write_bytes"):
                if key in io:
                    parts.append(f"qemu_{key}={io[key]}")
        except Exception:
            pass

        try:
            with open(f"/proc/{pid}/wchan", "r", encoding="utf-8") as f:
                wchan = f.read().strip()
            if wchan:
                parts.append(f"qemu_wchan={_compact_diag_text(wchan, 60)}")
        except Exception:
            pass
        return parts

    def _recent_kernel_context(self, pid: Optional[int]) -> str:
        enabled = os.environ.get("OSWORLD_QMP_FAILURE_DMESG", "1").strip().lower()
        if enabled in {"0", "false", "no", "off"}:
            return ""
        try:
            proc = subprocess.run(
                ["dmesg", "-T"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            )
        except Exception:
            return ""
        terms = ("qemu", "oom", "killed", "out of memory", "segfault", "core_pipe")
        pid_s = str(pid) if pid is not None else ""
        matches: List[str] = []
        for line in (proc.stdout or "").splitlines()[-300:]:
            lower = line.lower()
            if (pid_s and pid_s in line) or any(term in lower for term in terms):
                matches.append(_compact_diag_text(line, 180))
        if not matches:
            return ""
        return "recent_kernel=" + " || ".join(matches[-_QMP_DIAG_MAX_KERNEL_LINES:])

    def _qemu_host_context(self, *, include_kernel: bool = True) -> str:
        parts = [f"qmp_port={self.remote_port}"]
        pid, cmd, note = self._find_local_qemu_for_qmp_port()
        if note:
            parts.append(note)
        if pid is None:
            if include_kernel:
                kernel = self._recent_kernel_context(None)
                if kernel:
                    parts.append(kernel)
            return "; ".join(parts)

        parts.append(f"qemu_pid={pid}")
        parts.extend(self._proc_field_summary(pid))
        if cmd:
            parts.append(f"qemu_cmd={_compact_diag_text(cmd)}")
        if include_kernel:
            kernel = self._recent_kernel_context(pid)
            if kernel:
                parts.append(kernel)
        return "; ".join(parts)

    def _failure_context(self) -> str:
        host = self._ssh_host or self.remote_host or "local"
        parts = [f"vm_host={host}"]
        if self._ssh_host:
            parts.append("local_cgroup_mem=not_vm_host_for_remote_qmp")
        else:
            parts.append(_local_cgroup_memory_context())
        parts.append(_snapshot_gate_context())
        qemu_context = self._qemu_host_context()
        if qemu_context:
            parts.append(qemu_context)
        parts.append(
            "hint=QMP socket reset/broken pipe during snapshot usually means "
            "QEMU exited, was OOM-killed, or the monitor/tunnel died; check "
            "host_pressure logs"
        )
        return "; ".join(parts)

    def _read_qmp_message(self, timeout: float) -> Dict[str, Any]:
        if self._sock is None:
            raise QEMUMonitorError("QMP monitor is not connected")
        self._sock.settimeout(timeout)
        try:
            while True:
                if b"\n" not in self._recv_buffer:
                    chunk = self._sock.recv(65536)
                    if not chunk:
                        raise QEMUMonitorError("QMP socket closed")
                    self._recv_buffer += chunk
                    continue
                raw_line, self._recv_buffer = self._recv_buffer.split(b"\n", 1)
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                return json.loads(line)
        except socket.timeout as e:
            raise QEMUMonitorError(
                f"Timed out reading QMP message after {timeout:.1f}s"
            ) from e
        except QEMUMonitorError:
            raise
        except Exception as e:
            raise QEMUMonitorError(f"Failed reading QMP response: {e}") from e

    def _qmp_send_retryable(
        self,
        command: str,
        arguments: Optional[Dict[str, Any]],
    ) -> bool:
        if command.startswith("query-") or command == "screendump":
            return True
        if command == "human-monitor-command":
            hmp_command = str((arguments or {}).get("command-line", "")).strip()
            return hmp_command == "screendump" or hmp_command.startswith("screendump ")
        return False

    def _qmp_execute(
        self,
        command: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Any:
        retried_send = False
        while True:
            if self._sock is None:
                # Socket can be torn down out-of-band by a concurrent env.close()
                # (e.g. task timeout watchdog closes the controller's mgr while
                # this thread still holds the same reference for a rollout
                # cleanup). Reconnect once before giving up so the caller gets
                # an actionable error only when QEMU itself is gone.
                try:
                    self._ensure_connected()
                except Exception as e:
                    raise QEMUMonitorError(
                        f"QMP monitor is not connected (reconnect failed: {e}); "
                        f"{self._failure_context()}"
                    ) from e
            with self._monitor_lock:
                self._qmp_id += 1
                msg_id = f"osworld-{os.getpid()}-{self._qmp_id}"
                request: Dict[str, Any] = {"execute": command, "id": msg_id}
                if arguments is not None:
                    request["arguments"] = arguments
                payload = (
                    json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n"
                )
                try:
                    self._sock.sendall(payload)
                except OSError as e:
                    if not retried_send and self._qmp_send_retryable(
                        command, arguments
                    ):
                        try:
                            self._reconnect()
                        except QEMUIdentityError:
                            raise
                        except Exception as reconnect_error:
                            raise QEMUMonitorError(
                                f"Failed sending QMP command {command!r}: {e}; "
                                f"reconnect failed: {reconnect_error}; "
                                f"{self._failure_context()}"
                            ) from reconnect_error
                        retried_send = True
                        continue
                    raise QEMUMonitorError(
                        f"Failed sending QMP command {command!r}: {e}; "
                        f"{self._failure_context()}"
                    ) from e

                deadline = time.time() + (timeout or self.timeout)
                while True:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise QEMUMonitorError(
                            f"Timed out waiting for QMP response to {command!r}"
                        )
                    # Some QEMU builds do not return from snapshot-save/load until
                    # the snapshot work has completed. Treat the caller's operation
                    # timeout as the real command deadline instead of failing after
                    # one quiet 5s socket-read interval.
                    try:
                        response = self._read_qmp_message(timeout=max(remaining, 0.1))
                    except QEMUMonitorError as e:
                        raise QEMUMonitorError(
                            f"QMP command {command!r} failed while waiting for "
                            f"response: {e}; {self._failure_context()}"
                        ) from e
                    if "event" in response:
                        self._events.append(response)
                        continue
                    if response.get("id") != msg_id:
                        logger.debug("Ignoring unmatched QMP response: %s", response)
                        continue
                    if "error" in response:
                        err = response["error"]
                        err_class = err.get("class", "GenericError")
                        err_desc = err.get("desc", str(err))
                        raise QEMUMonitorError(
                            f"QMP {command} failed [{err_class}]: {err_desc}"
                        )
                    return response.get("return")

    def _human_monitor(self, command: str, timeout: float = 10.0) -> str:
        result = self._qmp_execute(
            "human-monitor-command",
            {"command-line": command},
            timeout=timeout,
        )
        return str(result or "")

    def _screendump_dir(self) -> str:
        configured = os.environ.get("OSWORLD_QMP_SCREENSHOT_DIR", "/dev/shm").strip()
        return configured or "/dev/shm"

    def _screendump_mode(self) -> str:
        """Return the QMP screendump strategy.

        QEMU's own PNG encoder is convenient but slow on the local hot path.
        Locally, dumping PPM into /dev/shm and converting with a low PNG
        compression level avoids most of that cost. Over SSH, direct PNG stays
        preferable because transferring a multi-MB PPM frame costs more than
        the host-side compression.
        """
        mode = os.environ.get("OSWORLD_QMP_SCREENSHOT_MODE", "auto")
        normalized = mode.strip().lower().replace("_", "-")
        if normalized in {"", "auto"}:
            return "direct-png" if self._ssh_host else "ppm-fast-png"
        if normalized in {"png", "direct", "direct-png", "qemu-png"}:
            return "direct-png"
        if normalized in {"ppm", "fast", "fast-png", "ppm-fast-png"}:
            return "ppm-fast-png"
        logger.warning(
            "Unknown OSWORLD_QMP_SCREENSHOT_MODE=%r; using auto strategy", mode
        )
        return "direct-png" if self._ssh_host else "ppm-fast-png"

    def _ssh_base_command(self) -> List[str]:
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={_ssh_control_path()}",
            "-o",
            "ControlPersist=600",
            self._ssh_host or self.remote_host,
        ]

    def _read_host_file(self, path: str, timeout: float = 10.0) -> bytes:
        if self._ssh_host:
            quoted = shlex.quote(path)
            remote = f"trap 'rm -f {quoted}' EXIT; cat {quoted}"
            return subprocess.check_output(
                [*self._ssh_base_command(), remote],
                timeout=timeout,
            )
        with open(path, "rb") as f:
            return f.read()

    def _remove_host_file(self, path: str) -> None:
        try:
            if self._ssh_host:
                # Remote screenshot reads delete the file in the same SSH
                # command. Avoid paying for a second SSH round-trip here.
                return
            else:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
        except Exception:
            pass

    def _screendump_to_host_file(
        self,
        path: str,
        timeout: float = 10.0,
        image_format: Optional[str] = None,
    ) -> None:
        arguments: Dict[str, Any] = {"filename": path}
        if image_format:
            arguments["format"] = image_format
        try:
            self._qmp_execute("screendump", arguments, timeout=timeout)
        except QEMUIdentityError:
            raise
        except QEMUMonitorError as qmp_error:
            hmp_command = (
                f"screendump -f {image_format} {path}"
                if image_format
                else f"screendump {path}"
            )
            try:
                self._human_monitor(hmp_command, timeout=timeout)
            except QEMUMonitorError as hmp_error:
                if image_format:
                    raise QEMUMonitorError(
                        f"QMP/HMP screendump {image_format} failed: "
                        f"qmp={qmp_error}; hmp={hmp_error}"
                    ) from hmp_error
                raise

    def _ppm_to_png(self, ppm: bytes) -> bytes:
        try:
            from PIL import Image

            try:
                compress_level = int(
                    os.environ.get("OSWORLD_QMP_SCREENSHOT_PNG_COMPRESS_LEVEL", "1")
                )
            except (TypeError, ValueError):
                compress_level = 1
            compress_level = max(0, min(9, compress_level))
            out = BytesIO()
            Image.open(BytesIO(ppm)).save(
                out,
                format="PNG",
                compress_level=compress_level,
            )
            return out.getvalue()
        except Exception as e:
            raise QEMUMonitorError(
                f"Failed converting screendump PPM to PNG: {e}"
            ) from e

    def _screendump_ppm_fast_png(self, path_stem: str, timeout: float) -> bytes:
        ppm_path = f"{path_stem}.ppm"
        try:
            self._screendump_to_host_file(ppm_path, timeout=timeout)
            ppm = self._read_host_file(ppm_path, timeout=timeout)
            return self._ppm_to_png(ppm)
        finally:
            self._remove_host_file(ppm_path)

    def _screendump_direct_png(self, path_stem: str, timeout: float) -> bytes:
        png_path = f"{path_stem}.png"
        if self._screendump_direct_png_supported is not False:
            try:
                self._screendump_to_host_file(
                    png_path,
                    timeout=timeout,
                    image_format="png",
                )
                png = self._read_host_file(png_path, timeout=timeout)
                if len(png) >= 8 and png[:8] == b"\x89PNG\r\n\x1a\n":
                    self._screendump_direct_png_supported = True
                    return png
                self._screendump_direct_png_supported = False
                logger.warning(
                    "QMP direct PNG screendump returned non-PNG bytes; falling back to PPM"
                )
            except QEMUIdentityError:
                raise
            except Exception as e:
                self._screendump_direct_png_supported = False
                logger.debug(
                    "QMP direct PNG screendump unavailable; falling back to PPM: %s",
                    e,
                )
            finally:
                self._remove_host_file(png_path)

        return self._screendump_ppm_fast_png(path_stem, timeout)

    def screendump_png(self, timeout: float = 10.0) -> bytes:
        """Capture a QEMU display screenshot without using guest HTTP."""
        self.assert_expected_block_identity(operation="QMP screendump")
        self._qmp_id += 1
        path_stem = os.path.join(
            self._screendump_dir(),
            f"osworld-screendump-{os.getpid()}-{self._qmp_id}-{uuid.uuid4().hex}",
        )

        if self._screendump_mode() == "ppm-fast-png":
            try:
                return self._screendump_ppm_fast_png(path_stem, timeout)
            except QEMUIdentityError:
                raise
            except Exception as e:
                logger.debug(
                    "QMP fast PPM screendump unavailable; falling back to direct PNG: %s",
                    e,
                )
        return self._screendump_direct_png(path_stem, timeout)

    def _send_command(
        self,
        cmd: str,
        timeout: Optional[float] = None,
        idempotent: bool = False,
    ) -> str:
        """Compatibility shim for helper code that still calls HMP internals."""
        del idempotent
        clean = cmd.strip()
        t = timeout or self.timeout
        if clean == "stop":
            return self.stop_vm(timeout=t)
        if clean == "cont":
            return self.cont_vm(timeout=t)
        if clean == "info status":
            return self.info_status(timeout=t)
        if clean == "info snapshots":
            return self.info_snapshots(timeout=t)
        if clean == "info block":
            return self.info_block(timeout=t)
        if clean.startswith("loadvm "):
            return self.loadvm(clean.split(maxsplit=1)[1], timeout=t)
        if clean.startswith("savevm "):
            return self.savevm(clean.split(maxsplit=1)[1], timeout=t)
        if clean.startswith("delvm "):
            return self.delvm(clean.split(maxsplit=1)[1], timeout=t)
        if clean.startswith("set_link "):
            parts = clean.split()
            if len(parts) == 3 and parts[2] in {"on", "off"}:
                self._qmp_execute(
                    "set_link",
                    {"name": parts[1], "up": parts[2] == "on"},
                    timeout=t,
                )
                return "OK"
        return self._human_monitor(clean, timeout=t)

    @staticmethod
    def _collect_filenames(value: Any) -> List[str]:
        filenames: List[str] = []
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"filename", "backing-filename"} and isinstance(item, str):
                    filenames.append(item)
                else:
                    filenames.extend(QMPQEMUSnapshotManager._collect_filenames(item))
        elif isinstance(value, list):
            for item in value:
                filenames.extend(QMPQEMUSnapshotManager._collect_filenames(item))
        return filenames

    @staticmethod
    def _normalize_identity_path(path: Optional[str]) -> Optional[str]:
        raw = str(path or "").strip()
        if not raw:
            return None
        return os.path.normcase(os.path.abspath(os.path.expanduser(raw)))

    @classmethod
    def _active_block_filenames(cls, blocks: Any) -> List[str]:
        """Return top-level media filenames, excluding backing-chain files."""
        filenames: List[str] = []
        for block in blocks or []:
            if not isinstance(block, dict):
                continue
            inserted = block.get("inserted") or {}
            if not isinstance(inserted, dict):
                continue
            for value in (inserted.get("file"), inserted.get("filename")):
                if isinstance(value, str):
                    filenames.append(value)
            image = inserted.get("image") or {}
            if isinstance(image, dict) and isinstance(image.get("filename"), str):
                filenames.append(image["filename"])
        return filenames

    def expect_block_identity(
        self,
        *,
        expected_overlay_path: Optional[str],
        expected_vmstate_path: Optional[str] = None,
    ) -> None:
        """Require subsequent guarded operations to target these exact files."""
        self._expected_overlay_path = self._normalize_identity_path(
            expected_overlay_path
        )
        self._expected_vmstate_path = self._normalize_identity_path(
            expected_vmstate_path
        )

    def assert_expected_block_identity(self, *, operation: str) -> None:
        """Fail closed when this QMP socket points at another candidate QEMU."""
        expected_overlay = self._normalize_identity_path(self._expected_overlay_path)
        expected_vmstate = self._normalize_identity_path(self._expected_vmstate_path)
        if expected_overlay is None and expected_vmstate is None:
            return

        blocks = self._qmp_execute("query-block", timeout=10.0) or []
        active_files = {
            normalized
            for filename in self._active_block_filenames(blocks)
            if (normalized := self._normalize_identity_path(filename)) is not None
        }
        if expected_overlay is not None and expected_overlay not in active_files:
            raise QEMUIdentityError(
                f"{operation}: refusing QMP operation on foreign QEMU at "
                f"{self.remote_host}:{self.remote_port}; expected active overlay "
                f"{expected_overlay!r}, found {sorted(active_files)!r}"
            )

        if expected_vmstate is None:
            return
        try:
            named_nodes = (
                self._qmp_execute("query-named-block-nodes", timeout=10.0) or []
            )
        except Exception as exc:
            raise QEMUIdentityError(
                f"{operation}: cannot verify expected vmstate "
                f"{expected_vmstate!r} on QEMU at "
                f"{self.remote_host}:{self.remote_port}: {exc}"
            ) from exc
        graph_files = {
            normalized
            for filename in self._collect_filenames([blocks, named_nodes])
            if (normalized := self._normalize_identity_path(filename)) is not None
        }
        if expected_vmstate not in graph_files:
            raise QEMUIdentityError(
                f"{operation}: refusing QMP operation on foreign or stale QEMU at "
                f"{self.remote_host}:{self.remote_port}; expected vmstate "
                f"{expected_vmstate!r}, found {sorted(graph_files)!r}"
            )

    @staticmethod
    def _qmp_node_name(block: Dict[str, Any]) -> Optional[str]:
        inserted = block.get("inserted") or {}
        node_name = inserted.get("node-name") or block.get("node-name")
        return str(node_name) if node_name else None

    def _node_name_for_block(
        self,
        block: Dict[str, Any],
        named_nodes: List[Dict[str, Any]],
    ) -> Optional[str]:
        direct = self._qmp_node_name(block)
        if direct:
            return direct

        inserted = block.get("inserted") or {}
        block_drv = inserted.get("drv")
        block_filenames = set(
            self._collect_filenames(inserted.get("image") or inserted)
        )
        candidates: List[Dict[str, Any]] = []
        for node in named_nodes:
            node_name = node.get("node-name")
            if not node_name:
                continue
            if block_drv and node.get("drv") != block_drv:
                continue
            if node.get("ro"):
                continue
            node_filenames = set(self._collect_filenames(node))
            if block_filenames and block_filenames.isdisjoint(node_filenames):
                continue
            candidates.append(node)

        if not candidates:
            return None
        if len(candidates) > 1:
            preferred = [node for node in candidates if node.get("drv") == "qcow2"]
            if len(preferred) == 1:
                candidates = preferred
        return str(candidates[0].get("node-name"))

    def _snapshot_targets(
        self,
        *,
        include_vmstate_device: bool = True,
    ) -> Tuple[str, List[str]]:
        vmstate_env = os.environ.get("OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE", "").strip()
        devices_env = os.environ.get("OSWORLD_QMP_SNAPSHOT_DEVICES", "").strip()
        if vmstate_env and devices_env:
            devices = [d.strip() for d in devices_env.split(",") if d.strip()]
            if not include_vmstate_device:
                devices = [device for device in devices if device != vmstate_env]
            return vmstate_env, devices
        # Auto-generated QEMU node names (for example "#block189") are not
        # stable across all snapshot/hotplug operations. Re-query the block
        # graph instead of reusing a cached target list that may now point at
        # deleted nodes.

        blocks = self._qmp_execute("query-block", timeout=10.0)
        try:
            named_nodes = (
                self._qmp_execute("query-named-block-nodes", timeout=10.0) or []
            )
        except QEMUMonitorError as e:
            named_nodes = []
            logger.warning("QMP query-named-block-nodes failed: %s", e)

        devices: List[str] = []
        resolved_vmstate: Optional[str] = None
        resolved_vmstate_devices: set[str] = set()
        skipped: List[Tuple[str, str]] = []
        for block in blocks or []:
            dev = block.get("device")
            inserted = block.get("inserted") or {}
            if not dev or not inserted:
                continue
            drv = inserted.get("drv")
            node_name = self._node_name_for_block(block, named_nodes)
            if (
                vmstate_env
                and node_name
                and (str(dev) == vmstate_env or node_name == vmstate_env)
            ):
                if drv and drv != "qcow2":
                    skipped.append((dev, f"vmstate-non-qcow2:{drv}"))
                    continue
                resolved_vmstate = str(dev)
                resolved_vmstate_devices.add(str(dev))
                resolved_vmstate_devices.add(str(node_name))
                devices.append(node_name)
                continue
            if inserted.get("ro"):
                skipped.append((dev, "readonly"))
                continue
            if drv and drv != "qcow2":
                skipped.append((dev, f"non-qcow2:{drv}"))
                continue
            if not node_name:
                skipped.append((dev, "missing-node-name"))
                continue
            devices.append(node_name)
        if not devices and named_nodes:
            for node in named_nodes:
                node_name = node.get("node-name")
                if not node_name:
                    continue
                if node.get("ro"):
                    skipped.append((str(node_name), "readonly-node"))
                    continue
                drv = node.get("drv")
                if drv and drv != "qcow2":
                    skipped.append((str(node_name), f"non-qcow2-node:{drv}"))
                    continue
                devices.append(str(node_name))
            if devices:
                logger.warning(
                    "QMP snapshot targets fell back to query-named-block-nodes: %s",
                    devices,
                )
        if vmstate_env and vmstate_env not in devices:
            for node in named_nodes:
                if node.get("node-name") != vmstate_env:
                    continue
                drv = node.get("drv")
                if drv and drv != "qcow2":
                    skipped.append((vmstate_env, f"vmstate-non-qcow2-node:{drv}"))
                    continue
                resolved_vmstate_devices.add(vmstate_env)
                devices.append(vmstate_env)
                break
        if not devices:
            raise QEMUMonitorError(
                f"No writable qcow2 block devices available for QMP snapshot-save; "
                f"query-block skipped={skipped!r}; named_nodes={named_nodes!r}"
            )
        if include_vmstate_device:
            vmstate = vmstate_env or devices[0]
        else:
            vmstate = vmstate_env or resolved_vmstate or devices[0]
        if devices_env:
            devices = [d.strip() for d in devices_env.split(",") if d.strip()]
        if not include_vmstate_device:
            excluded_devices = {vmstate}
            if vmstate_env:
                excluded_devices.add(vmstate_env)
            if resolved_vmstate:
                excluded_devices.add(resolved_vmstate)
            excluded_devices.update(resolved_vmstate_devices)
            devices = [device for device in devices if device not in excluded_devices]
        if not devices:
            raise QEMUMonitorError(
                f"No snapshot devices available after filtering vmstate "
                f"device {vmstate!r}; query-block skipped={skipped!r}"
            )
        logger.info(
            "QMP snapshot targets: vmstate=%s devices=%s skipped=%s",
            vmstate,
            devices,
            skipped,
        )
        return vmstate, devices

    def _job_id(self, prefix: str, name: str) -> str:
        seq = next(_QMP_JOB_ID_COUNTER)
        safe = "".join(c if c.isalnum() or c in "_.-" else "_" for c in name)[:40]
        return f"{prefix}-{os.getpid()}-{time.monotonic_ns():x}-{seq}-{safe}"

    def _wait_job(self, job_id: str, timeout: float) -> Optional[Dict[str, Any]]:
        deadline = time.time() + timeout
        last: Optional[Dict[str, Any]] = None
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise QEMUMonitorError(f"Timed out waiting for QMP job {job_id}")
            jobs = self._qmp_execute(
                "query-jobs", timeout=min(max(remaining, 0.5), 5.0)
            )
            job = next((j for j in jobs or [] if j.get("id") == job_id), None)
            if job is None:
                phase = (
                    "before it was observed"
                    if last is None
                    else (f"after status {last.get('status')!r}")
                )
                raise QEMUMonitorError(
                    f"QMP job {job_id} disappeared {phase} without a "
                    "verified concluded status"
                )
            last = job
            if job.get("error"):
                try:
                    self._qmp_execute("job-dismiss", {"id": job_id}, timeout=5.0)
                except Exception:
                    pass
                raise QEMUMonitorError(f"QMP job {job_id} failed: {job.get('error')}")
            status = job.get("status")
            if status == "concluded":
                try:
                    self._qmp_execute("job-dismiss", {"id": job_id}, timeout=5.0)
                except Exception:
                    pass
                return job
            if status in {"aborting", "undefined", "null"}:
                raise QEMUMonitorError(f"QMP job {job_id} entered status {status}")
            time.sleep(0.2)

    def _snapshot_exists(self, name: str) -> bool:
        try:
            return name in self.info_snapshots(timeout=10.0)
        except Exception:
            return False

    def _snapshot_delete(self, name: str, timeout: float) -> None:
        _vmstate, devices = self._snapshot_targets()
        job_id = self._job_id("snapshot-delete", name)
        self._qmp_execute(
            "snapshot-delete",
            {"job-id": job_id, "tag": name, "devices": devices},
            timeout=timeout,
        )
        self._wait_job(job_id, timeout=timeout)

    def _resume_after_snapshot_op(
        self,
        op_label: str,
        name: str,
        op_error: Optional[BaseException],
    ) -> None:
        try:
            self.cont_vm(timeout=30.0)
        except Exception as resume_err:
            if op_error is not None:
                raise QEMUMonitorError(
                    f"QMP {op_label} {name!r} failed; "
                    f"failed to resume VM after failed {op_label}: {resume_err}; "
                    f"original {op_label} failure: {op_error}; "
                    f"{self._failure_context()}"
                ) from op_error
            raise QEMUMonitorError(
                f"QMP {op_label} {name!r} completed but failed to resume VM: "
                f"{resume_err}; {self._failure_context()}"
            ) from resume_err

    def savevm(
        self,
        name: str,
        timeout: float = 300.0,
        balloon_target_mb: int = 0,
        balloon_wait_s: float = 5.0,
    ) -> str:
        original_balloon = 0
        deflated = False
        if balloon_target_mb > 0:
            original_balloon = self.balloon_get()
            if original_balloon and original_balloon > balloon_target_mb + 256:
                actual = self.balloon_set(balloon_target_mb, max_wait=balloon_wait_s)
                deflated = True
                logger.info(
                    "QMP balloon: %dMB -> %dMB before snapshot-save (target=%dMB, max_wait=%.1fs)",
                    original_balloon,
                    actual,
                    balloon_target_mb,
                    balloon_wait_s,
                )

        try:
            t0 = time.time()
            _t_wait = time.time()
            with self._monitor_lock:
                with _acquire_snapshot_slot(self._ssh_host):
                    _wait_s = time.time() - _t_wait
                    _t_op = time.time()
                    logger.info(
                        "QMP snapshot: savevm %s starting (slot_wait=%.2fs, %s)",
                        name,
                        _wait_s,
                        self._qemu_host_context(include_kernel=False),
                    )
                    self.stop_vm(timeout=30.0)
                    op_error: Optional[BaseException] = None
                    try:
                        if self._snapshot_exists(name):
                            self._snapshot_delete(name, timeout=60.0)
                        # Snapshot delete may invalidate auto-generated QEMU
                        # block node names. Resolve targets only after deletion
                        # so snapshot-save cannot submit stale node identifiers.
                        vmstate, devices = self._snapshot_targets()
                        job_id = self._job_id("snapshot-save", name)
                        self._qmp_execute(
                            "snapshot-save",
                            {
                                "job-id": job_id,
                                "tag": name,
                                "vmstate": vmstate,
                                "devices": devices,
                            },
                            timeout=timeout,
                        )
                        self._wait_job(job_id, timeout=timeout)
                    except Exception as e:
                        op_error = e
                        raise
                    finally:
                        self._resume_after_snapshot_op(
                            "snapshot-save",
                            name,
                            op_error,
                        )
                    verify = self.info_snapshots(timeout=30.0)
                    _op_s = time.time() - _t_op
            elapsed = time.time() - t0
            if name not in verify:
                raise QEMUMonitorError(
                    f"QMP snapshot-save {name!r} did not appear in info snapshots: {verify!r}"
                )
            logger.info(
                "QMP snapshot: savevm %s completed in %.2fs (slot_wait=%.2fs, op=%.2fs)",
                name,
                elapsed,
                _wait_s,
                _op_s,
            )
            return verify
        finally:
            if deflated:
                try:
                    actual = self.balloon_set(
                        original_balloon,
                        wait=True,
                        max_wait=10.0,
                    )
                    logger.info(
                        "QMP balloon: restored to %dMB after snapshot-save (actual=%dMB)",
                        original_balloon,
                        actual,
                    )
                except Exception as restore_err:
                    logger.warning(
                        "QMP balloon: failed to restore to %dMB after snapshot-save: %s",
                        original_balloon,
                        restore_err,
                    )

    def loadvm(
        self,
        name: str,
        # 60s was too tight: loads from a busy vmstate loop device take 40-60s
        timeout: float = 180.0,
        *,
        include_vmstate_device: bool = True,
    ) -> str:
        t0 = time.time()
        _t_wait = time.time()
        with self._monitor_lock:
            with _acquire_snapshot_slot(self._ssh_host):
                _wait_s = time.time() - _t_wait
                _t_op = time.time()
                logger.info(
                    "QMP snapshot: loadvm %s starting (slot_wait=%.2fs, %s)",
                    name,
                    _wait_s,
                    self._qemu_host_context(include_kernel=False),
                )
                if not include_vmstate_device:
                    logger.debug(
                        "QMP snapshot-load requires the vmstate node in the "
                        "device list for lookup; keeping it included"
                    )
                vmstate, devices = self._snapshot_targets(include_vmstate_device=True)
                self.stop_vm(timeout=30.0)
                op_error: Optional[BaseException] = None
                try:
                    job_id = self._job_id("snapshot-load", name)
                    self._qmp_execute(
                        "snapshot-load",
                        {
                            "job-id": job_id,
                            "tag": name,
                            "vmstate": vmstate,
                            "devices": devices,
                        },
                        timeout=timeout,
                    )
                    self._wait_job(job_id, timeout=timeout)
                except Exception as e:
                    op_error = e
                    raise
                finally:
                    self._resume_after_snapshot_op(
                        "snapshot-load",
                        name,
                        op_error,
                    )
                _op_s = time.time() - _t_op
        elapsed = time.time() - t0
        logger.info(
            "QMP snapshot: loadvm %s completed in %.2fs (slot_wait=%.2fs, op=%.2fs)",
            name,
            elapsed,
            _wait_s,
            _op_s,
        )
        return f"QMP snapshot-load {name} completed"

    def delvm(self, name: str, timeout: float = 15.0) -> str:
        t0 = time.time()
        _t_wait = time.time()
        with self._monitor_lock:
            with _acquire_snapshot_slot(self._ssh_host):
                _wait_s = time.time() - _t_wait
                _t_op = time.time()
                if self._snapshot_exists(name):
                    self._snapshot_delete(name, timeout=timeout)
                _op_s = time.time() - _t_op
        elapsed = time.time() - t0
        logger.info(
            "QMP snapshot: delvm %s completed in %.2fs (slot_wait=%.2fs, op=%.2fs)",
            name,
            elapsed,
            _wait_s,
            _op_s,
        )
        return f"QMP snapshot-delete {name} completed"

    def _transition_vm(self, command: str, target_state: str, timeout: float) -> str:
        with self._monitor_lock:
            try:
                status = self._qmp_execute("query-status", timeout=timeout) or {}
            except QEMUIdentityError:
                raise
            except QEMUMonitorError as query_error:
                try:
                    self._reconnect()
                    status = self._qmp_execute("query-status", timeout=timeout) or {}
                except QEMUIdentityError:
                    raise
                except Exception as recovery_error:
                    raise QEMUMonitorError(
                        f"QMP {command!r} initial query-status failed: {query_error}; "
                        f"recovery failed: {recovery_error}; {self._failure_context()}"
                    ) from query_error

            if status.get("status") == target_state:
                return f"VM status: {target_state}"

            try:
                self._qmp_execute(command, timeout=timeout)
            except QEMUIdentityError:
                raise
            except QEMUMonitorError as transition_error:
                try:
                    self._reconnect()
                    status = self._qmp_execute("query-status", timeout=timeout) or {}
                    if status.get("status") != target_state:
                        # stop/cont are state-setting QMP commands, so one replay
                        # is safe after the poisoned stream has been replaced.
                        self._qmp_execute(command, timeout=timeout)
                except QEMUIdentityError:
                    raise
                except Exception as recovery_error:
                    raise QEMUMonitorError(
                        f"QMP command {command!r} failed; recovery failed: "
                        f"{recovery_error}; original error: {transition_error}; "
                        f"{self._failure_context()}"
                    ) from transition_error
            return f"VM status: {target_state}"

    def stop_vm(self, timeout: float = 5.0) -> str:
        return self._transition_vm("stop", "paused", timeout)

    def cont_vm(self, timeout: float = 5.0) -> str:
        return self._transition_vm("cont", "running", timeout)

    def info_status(self, timeout: float = 5.0) -> str:
        status = self._qmp_execute("query-status", timeout=timeout) or {}
        state = status.get("status", "unknown")
        return f"VM status: {state}"

    def reset_guest_network(self, device: str = "net0", timeout: float = 5.0) -> None:
        self._qmp_execute("set_link", {"name": device, "up": False}, timeout=timeout)
        time.sleep(0.1)
        self._qmp_execute("set_link", {"name": device, "up": True}, timeout=timeout)
        logger.info("QMP monitor: reset guest network link (%s off/on)", device)

    def info_block(self, timeout: float = 10.0) -> str:
        return json.dumps(
            self._qmp_execute("query-block", timeout=timeout), sort_keys=True
        )

    def drive_del(self, device_id: str, timeout: float = 10.0) -> str:
        self._snapshot_targets_cache = None
        return self._human_monitor(f"drive_del {device_id}", timeout=timeout)

    def drive_add(
        self, device_id: str, file_path: str, fmt: str = "qcow2", timeout: float = 10.0
    ) -> str:
        self._snapshot_targets_cache = None
        return self._human_monitor(
            f"drive_add 0 id={device_id},file={file_path},format={fmt},file.locking=off",
            timeout=timeout,
        )

    def change_medium(
        self, device_id: str, file_path: str, timeout: float = 10.0
    ) -> str:
        self._snapshot_targets_cache = None
        return self._human_monitor(f"change {device_id} {file_path}", timeout=timeout)

    def info_snapshots(self, timeout: float = 10.0) -> str:
        return self._human_monitor("info snapshots", timeout=timeout)

    def balloon_get(self) -> int:
        try:
            resp = self._qmp_execute("query-balloon", timeout=5.0) or {}
            actual_mb = int(resp.get("actual", 0)) // (1024 * 1024)
            return actual_mb
        except Exception:
            return 0

    def balloon_set(
        self, target_mb: int, wait: bool = True, max_wait: float = 5.0
    ) -> int:
        tol_mb = 256
        before = self.balloon_get()
        self._qmp_execute(
            "balloon", {"value": int(target_mb) * 1024 * 1024}, timeout=5.0
        )
        if not wait:
            return target_mb
        deflating = before and before < target_mb
        deadline = time.time() + max_wait
        while time.time() < deadline:
            actual = self.balloon_get()
            if actual:
                if deflating:
                    if actual >= target_mb - tol_mb:
                        return actual
                elif actual <= target_mb + tol_mb:
                    return actual
            time.sleep(0.5)
        return self.balloon_get() or target_mb
