"""QEMU Guest Agent client for OSWorld rollout control."""

from __future__ import annotations

import base64
import errno
import json
import os
import shlex
import socket
import time
from typing import Any, Dict, Optional

from scripts.python.qemu.common import QEMUMonitorError, SSHLocalForward, logger

_SEND_RECONNECT_ERRNOS = {
    errno.EPIPE,
    errno.ECONNRESET,
    errno.ECONNABORTED,
    errno.ENOTCONN,
}


class QGAGuestAgent:
    """Small JSON-line client for QEMU Guest Agent.

    The Singularity provider exposes QGA as a per-VM TCP chardev on the VM host.
    For remote VM hosts, this client owns an SSH local forward just like the QMP
    snapshot manager.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        ssh_host: Optional[str] = None,
        timeout: float = 5.0,
    ):
        self.remote_host = host
        self.remote_port = int(port)
        self.timeout = float(timeout)
        self._sock: Optional[socket.socket] = None
        self._recv_buffer = b""
        self._id = 0
        self._resetting = False
        self._ssh_tunnel: Optional[SSHLocalForward] = None
        self._local_port: Optional[int] = None
        is_local = host in ("localhost", "127.0.0.1", "")
        if ssh_host:
            self._ssh_host = ssh_host
        elif not is_local:
            self._ssh_host = host
        else:
            self._ssh_host = None

    def connect(self) -> None:
        if self._ssh_host:
            self._ssh_tunnel = SSHLocalForward(
                self._ssh_host,
                self.remote_port,
                label="QGA SSH tunnel",
            )
            connect_host, connect_port = self._ssh_tunnel.open()
            self._local_port = connect_port
        else:
            connect_host = self.remote_host or "localhost"
            connect_port = self.remote_port

        self._sock = socket.create_connection(
            (connect_host, connect_port),
            timeout=self.timeout,
        )
        self._sock.settimeout(self.timeout)
        # QGA accepts 0xff as a parser-flush marker; it helps after reconnects.
        try:
            self._sock.sendall(b"\xff")
        except Exception:
            pass
        self._sync()
        logger.info(
            "Connected to QGA at %s:%s%s",
            self.remote_host,
            self.remote_port,
            f" via localhost:{self._local_port}" if self._ssh_host else "",
        )

    def close(self) -> None:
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
        self._recv_buffer = b""

    def _read_message(self, timeout: float) -> Dict[str, Any]:
        if self._sock is None:
            raise QEMUMonitorError("QGA is not connected")
        self._sock.settimeout(timeout)
        try:
            while True:
                if b"\n" not in self._recv_buffer:
                    chunk = self._sock.recv(65536)
                    if not chunk:
                        raise QEMUMonitorError("QGA socket closed")
                    self._recv_buffer += chunk
                    continue
                raw_line, self._recv_buffer = self._recv_buffer.split(b"\n", 1)
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                return json.loads(line)
        except socket.timeout as e:
            raise QEMUMonitorError(
                f"Timed out reading QGA message after {timeout:.1f}s"
            ) from e

    def _execute(
        self,
        command: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
        ignore_flush_parse_error: bool = False,
        reset_on_error: bool = True,
    ) -> Any:
        if self._sock is None:
            try:
                self.connect()
            except Exception as e:
                raise QEMUMonitorError(f"QGA is not connected: {e}") from e
        self._id += 1
        request_id = self._id
        request: Dict[str, Any] = {"execute": command, "id": request_id}
        if arguments is not None:
            request["arguments"] = arguments
        payload = json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            self._sock.sendall(payload)
        except OSError as e:
            if not self._is_send_connection_error(e):
                raise
            logger.warning(
                "QGA send for %s failed on a stale socket (%s); reconnecting once",
                command,
                e,
            )
            self.close()
            self.connect()
            if self._sock is None:
                raise QEMUMonitorError("QGA reconnect did not create a socket") from e
            self._sock.sendall(payload)

        deadline = time.time() + (timeout or self.timeout)
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                self._reset_after_protocol_error(f"timeout on {command}")
                raise QEMUMonitorError(f"Timed out waiting for QGA {command!r}")
            response = self._read_message(timeout=max(remaining, 0.1))
            # Drop stale responses whose echoed id doesn't match this request.
            # The server echoes the request id back; a mismatch means the
            # response is left over from an earlier call (e.g. a previous
            # _execute timed out client-side after the server had already
            # started replying). Without this filter, a stale `{"return": {}}`
            # from guest-ping can be read as the response to guest-exec,
            # producing `started.get("pid") is None` and a cryptic TypeError.
            resp_id = response.get("id") if isinstance(response, dict) else None
            if resp_id is not None and resp_id != request_id:
                logger.warning(
                    "QGA discarding stale response for %s (response id=%r, expected=%r): %r",
                    command,
                    resp_id,
                    request_id,
                    response,
                )
                continue
            if "error" in response:
                err = response["error"]
                err_class = err.get("class", "GenericError")
                err_desc = err.get("desc", str(err))
                if (
                    ignore_flush_parse_error
                    and err_class == "GenericError"
                    and "JSON parse error" in str(err_desc)
                    and "stray" in str(err_desc)
                ):
                    continue
                if reset_on_error:
                    # Reset socket so a confused server parser or any pending
                    # stale bytes don't poison the next call.
                    self._reset_after_protocol_error(
                        f"{command} error {err_class}: {err_desc}"
                    )
                raise QEMUMonitorError(
                    f"QGA {command} failed [{err_class}]: {err_desc}"
                )
            if "return" in response:
                return response.get("return")

    @staticmethod
    def _is_send_connection_error(exc: OSError) -> bool:
        if isinstance(
            exc,
            (BrokenPipeError, ConnectionResetError, ConnectionAbortedError),
        ):
            return True
        return getattr(exc, "errno", None) in _SEND_RECONNECT_ERRNOS

    def _reset_after_protocol_error(self, reason: str) -> None:
        """Close the socket so the next _execute call reconnects.

        Used after error responses or read timeouts so any pending stale
        response in the socket buffer (or a confused server-side parser) is
        cleared before the next command is sent.
        """
        if self._resetting:
            return
        self._resetting = True
        try:
            logger.warning(
                "QGA closing socket to recover after protocol error: %s",
                reason,
            )
            try:
                if self._sock:
                    self._sock.close()
            except Exception:
                pass
            self._sock = None
            self._recv_buffer = b""
        finally:
            self._resetting = False

    def _sync(self) -> None:
        sync_id = int(time.time() * 1000) ^ os.getpid()
        result = self._execute(
            "guest-sync",
            {"id": sync_id},
            timeout=self.timeout,
            ignore_flush_parse_error=True,
        )
        if result != sync_id:
            raise QEMUMonitorError(f"QGA guest-sync mismatch: {result!r}")

    def ping(self, timeout: float = 2.0) -> bool:
        self._execute("guest-ping", timeout=timeout)
        return True

    def guest_exec(
        self,
        path: str,
        args: list[str],
        *,
        timeout: float = 120.0,
        capture_output: bool = True,
        poll_interval_s: float = 0.1,
    ) -> Dict[str, Any]:
        started = self._execute(
            "guest-exec",
            {
                "path": path,
                "arg": args,
                "capture-output": capture_output,
            },
            timeout=min(timeout, self.timeout),
        )
        if not isinstance(started, dict) or started.get("pid") is None:
            # A stale response (e.g. guest-ping's `{}` return) read in place
            # of the guest-exec reply leaves no pid. Convert the otherwise
            # cryptic TypeError into a clear protocol error and force a
            # reconnect so the next call starts clean.
            self._reset_after_protocol_error(
                f"guest-exec returned unexpected payload {started!r}"
            )
            raise QEMUMonitorError(
                f"QGA guest-exec returned unexpected response (no pid): {started!r}"
            )
        pid = int(started["pid"])
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(f"QGA guest-exec timed out after {timeout:.1f}s")
            status = self._execute(
                "guest-exec-status",
                {"pid": pid},
                timeout=min(max(remaining, 0.1), self.timeout),
            )
            if status.get("exited"):
                out_data = status.get("out-data") or ""
                err_data = status.get("err-data") or ""
                return {
                    "returncode": int(status.get("exitcode", 0)),
                    "output": base64.b64decode(out_data).decode(
                        "utf-8", errors="replace"
                    )
                    if out_data
                    else "",
                    "error": base64.b64decode(err_data).decode(
                        "utf-8", errors="replace"
                    )
                    if err_data
                    else "",
                }
            time.sleep(min(poll_interval_s, max(remaining, 0.01)))

    def read_file(
        self,
        path: str,
        *,
        chunk_size: int = 1024 * 1024,
        timeout: float = 120.0,
    ) -> bytes:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")

        deadline = time.time() + timeout
        handle: Optional[int] = None
        chunks: list[bytes] = []

        def remaining_timeout() -> float:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(f"QGA file read timed out after {timeout:.1f}s")
            return min(max(remaining, 0.1), self.timeout)

        def close_timeout() -> float:
            return min(max(deadline - time.time(), 0.1), self.timeout)

        try:
            handle = int(
                self._execute(
                    "guest-file-open",
                    {"path": path, "mode": "rb"},
                    timeout=remaining_timeout(),
                    reset_on_error=False,
                )
            )
            while True:
                result = self._execute(
                    "guest-file-read",
                    {"handle": handle, "count": chunk_size},
                    timeout=remaining_timeout(),
                )
                data_b64 = result.get("buf-b64") or ""
                if data_b64:
                    chunks.append(base64.b64decode(data_b64, validate=True))
                if result.get("eof"):
                    return b"".join(chunks)
        finally:
            if handle is not None:
                try:
                    self._execute(
                        "guest-file-close",
                        {"handle": handle},
                        timeout=close_timeout(),
                    )
                except Exception as e:
                    logger.warning("QGA guest-file-close failed for %s: %s", path, e)

    def execute_python(self, script: str, timeout: float = 120.0) -> Dict[str, Any]:
        quoted_script = shlex.quote(script)
        shell = (
            "if command -v runuser >/dev/null 2>&1 && id user >/dev/null 2>&1; then "
            "exec runuser -u user -- env DISPLAY=:0 XAUTHORITY=/home/user/.Xauthority "
            f"python3 -c {quoted_script}; "
            "else "
            "exec env DISPLAY=:0 XAUTHORITY=/home/user/.Xauthority "
            f"python3 -c {quoted_script}; "
            "fi"
        )
        return self.guest_exec("/bin/bash", ["-lc", shell], timeout=timeout)
