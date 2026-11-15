"""QEMU HMP/telnet snapshot manager."""

from __future__ import annotations

import os
import telnetlib
import threading
import time
from typing import Optional

from scripts.python.qemu.common import (
    QEMUMonitorError,
    SSHLocalForward,
    _acquire_snapshot_slot,
    logger,
)


class QEMUSnapshotManager:
    """Send savevm/loadvm commands to QEMU via its telnet monitor port.

    When the QEMU monitor is on a remote host (e.g. vmhost1), an SSH local
    port forward is opened automatically so telnetlib can connect via localhost.
    """

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float = 10.0,
        ssh_host: Optional[str] = None,
    ):
        """
        Args:
            host: The host where QEMU monitor listens (e.g. 'localhost' or 'vmhost1').
            port: The QEMU monitor telnet port.
            timeout: Telnet read/connect timeout.
            ssh_host: If set, open an SSH tunnel through this host to reach
                      localhost:<port> on the remote side.  When host != 'localhost'
                      and ssh_host is None, ssh_host defaults to host.
        """
        self.remote_host = host
        self.remote_port = port
        self.timeout = timeout
        self._tn: Optional[telnetlib.Telnet] = None
        self._ssh_tunnel: Optional[SSHLocalForward] = None
        self._local_port: Optional[int] = None
        # Serializes all HMP access on the single telnet socket.
        # gt_rollout runs savevm async in a background thread while the main
        # thread may call balloon/info — without this lock, bytes from
        # concurrent commands interleave on the telnet socket and
        # _read_until_prompt consumes the wrong response
        # (see garbled "iininfinfoinfo...balloon: actual=5120" output).
        self._monitor_lock = threading.RLock()

        # Decide whether we need an SSH tunnel
        is_local = host in ("localhost", "127.0.0.1", "")
        if ssh_host:
            self._ssh_host = ssh_host
        elif not is_local:
            self._ssh_host = host  # tunnel through the remote host itself
        else:
            self._ssh_host = None  # direct connection

    def _connect_via_telnet_with_retry(
        self,
        connect_host: str,
        connect_port: int,
        *,
        attempts: Optional[int] = None,
        retry_interval_s: float = 0.5,
    ) -> None:
        """Connect to the monitor and wait for the prompt, retrying briefly on startup races.

        Retry budget is env-tunable via `OSWORLD_QEMU_MONITOR_CONNECT_ATTEMPTS`
        (default 10). Each attempt uses `self.timeout` (default 10s) so the
        max wall time on a truly dead monitor is
        `attempts * (timeout + retry_interval_s) ≈ 10 * 10.5 = 105s`.
        That's short enough that a stuck task still fail-fasts into the
        container-restart fallback, but generous enough that a QEMU monitor
        thread briefly descheduled under load1≈40 doesn't escalate.
        """
        if attempts is None:
            try:
                attempts = int(
                    os.environ.get("OSWORLD_QEMU_MONITOR_CONNECT_ATTEMPTS", "10")
                )
            except (TypeError, ValueError):
                attempts = 10
            attempts = max(1, attempts)

        last_error: Optional[Exception] = None
        # Accumulate per-phase timing so the final error message distinguishes
        # "TCP connect could not reach QEMU monitor" (listener dead / backlog
        # full / main thread starved) from "connected but prompt never came"
        # (HMP queue held by another client mid-savevm). These have different
        # root causes so the log should tell them apart.
        total_connect_s = 0.0
        total_read_s = 0.0
        connect_fail_count = 0
        read_fail_count = 0
        _t_start = time.time()
        for attempt in range(1, attempts + 1):
            tn: Optional[telnetlib.Telnet] = None
            _t_conn = time.time()
            try:
                tn = telnetlib.Telnet(connect_host, connect_port, timeout=self.timeout)
                _conn_s = time.time() - _t_conn
                total_connect_s += _conn_s
                self._tn = tn
            except Exception as e:
                _conn_s = time.time() - _t_conn
                total_connect_s += _conn_s
                connect_fail_count += 1
                last_error = e
                if attempt >= attempts:
                    break
                if attempt == 1 or attempt % 5 == 0:
                    logger.info(
                        "QEMU monitor not ready yet at %s:%s (attempt %d/%d, "
                        "connect failed after %.1fs): %s",
                        connect_host,
                        connect_port,
                        attempt,
                        attempts,
                        _conn_s,
                        e,
                    )
                if self._ssh_tunnel and self._ssh_tunnel.has_exited():
                    detail = self._ssh_tunnel.failure_detail()
                    raise QEMUMonitorError(
                        "SSH tunnel died while waiting for QEMU monitor: " + detail
                    ) from e
                time.sleep(retry_interval_s)
                continue

            _t_read = time.time()
            try:
                self._read_until_prompt()
                _read_s = time.time() - _t_read
                total_read_s += _read_s
                elapsed = time.time() - _t_start
                if attempt > 1:
                    logger.info(
                        "QEMU monitor connect succeeded at %s:%s on attempt %d/%d "
                        "after %.1fs (connect=%.1fs, read_prompt=%.1fs)",
                        connect_host,
                        connect_port,
                        attempt,
                        attempts,
                        elapsed,
                        _conn_s,
                        _read_s,
                    )
                return
            except Exception as e:
                _read_s = time.time() - _t_read
                total_read_s += _read_s
                read_fail_count += 1
                last_error = e
                try:
                    tn.close()
                except Exception:
                    pass
                self._tn = None
                if attempt >= attempts:
                    break
                if attempt == 1 or attempt % 5 == 0:
                    logger.info(
                        "QEMU monitor prompt not received at %s:%s (attempt %d/%d, "
                        "connect=%.1fs, read_prompt=%.1fs): %s",
                        connect_host,
                        connect_port,
                        attempt,
                        attempts,
                        _conn_s,
                        _read_s,
                        e,
                    )
                if self._ssh_tunnel and self._ssh_tunnel.has_exited():
                    detail = self._ssh_tunnel.failure_detail()
                    raise QEMUMonitorError(
                        "SSH tunnel died while waiting for QEMU monitor: " + detail
                    ) from e
                time.sleep(retry_interval_s)
        elapsed = time.time() - _t_start
        phase = (
            "connect_phase"
            if connect_fail_count >= read_fail_count
            else "read_prompt_phase"
        )
        raise QEMUMonitorError(
            "Failed to connect to QEMU monitor at "
            f"{self.remote_host}:{self.remote_port} after {attempts} attempts "
            f"({elapsed:.1f}s): {last_error} "
            f"[dominant={phase} connect_fails={connect_fail_count} "
            f"read_fails={read_fail_count} "
            f"total_connect={total_connect_s:.1f}s total_read={total_read_s:.1f}s]"
        ) from last_error

    def connect(self) -> None:
        """Open (optionally tunnelled) telnet connection to the QEMU monitor."""
        try:
            if self._ssh_host:
                self._ssh_tunnel = SSHLocalForward(
                    self._ssh_host,
                    self.remote_port,
                    label="SSH tunnel",
                )
                connect_host, connect_port = self._ssh_tunnel.open()
                self._local_port = connect_port
            else:
                connect_host = self.remote_host or "localhost"
                connect_port = self.remote_port

            self._connect_via_telnet_with_retry(connect_host, connect_port)
            print(
                f"  Connected to QEMU monitor at {self.remote_host}:{self.remote_port}"
                + (
                    f" (via SSH tunnel on localhost:{self._local_port})"
                    if self._ssh_host
                    else ""
                )
            )
        except QEMUMonitorError:
            raise
        except Exception as e:
            raise QEMUMonitorError(
                f"Failed to connect to QEMU monitor at {self.remote_host}:{self.remote_port}: {e}"
            ) from e

    def close(self) -> None:
        if self._tn:
            try:
                self._tn.close()
            except Exception:
                pass
            self._tn = None
        if self._ssh_tunnel:
            self._ssh_tunnel.close()
            self._ssh_tunnel = None
            self._local_port = None

    @staticmethod
    def _strip_ansi(text: str) -> str:
        """Remove ANSI escape sequences and control chars from QEMU monitor output."""
        import re

        # Remove ANSI escape sequences (cursor movement, clear, etc.)
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
        # Remove backspace sequences and other control chars
        text = re.sub(r"[\x08\x7f]", "", text)
        # Remove [K (erase in line) and [D (cursor back) sequences
        text = re.sub(r"\[K|\[D", "", text)
        # Collapse multiple spaces/newlines
        text = re.sub(r" +", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _read_until_prompt(self, timeout: Optional[float] = None) -> str:
        """Read until we see the (qemu) prompt."""
        if self._tn is None:
            raise QEMUMonitorError("Not connected")
        t = timeout or self.timeout
        try:
            data = self._tn.read_until(b"(qemu) ", timeout=t)
        except Exception as e:
            raise QEMUMonitorError(f"Timeout reading QEMU monitor response: {e}") from e
        # telnetlib.read_until returns whatever it has on EOF or timeout
        # without raising. If the (qemu) prompt isn't present, the socket is
        # dead or the command didn't complete within `t` — either way the
        # caller must NOT treat this as success (would silently accept a
        # missing savevm and later loadvm a stale snapshot).
        if b"(qemu) " not in data:
            raise QEMUMonitorError(
                f"QEMU monitor response missing (qemu) prompt after {t}s "
                f"(socket dead or command still running). "
                f"Got {len(data)} bytes: {data[:200]!r}"
            )
        return self._strip_ansi(data.decode("utf-8", errors="replace"))

    def _reconnect(self) -> None:
        """Tear down and re-open the ssh tunnel + telnet connection.

        Called after a transient monitor failure (typically a dropped ssh
        tunnel under concurrent savevm load) so an idempotent HMP call can
        be retried without killing the whole task.
        """
        with self._monitor_lock:
            try:
                self.close()
            except Exception:
                pass
            self.connect()

    def _send_command(
        self,
        cmd: str,
        timeout: Optional[float] = None,
        idempotent: bool = False,
    ) -> str:
        """Send a command and read the response up to the next (qemu) prompt.

        Holds ``_monitor_lock`` for the full write+read cycle so concurrent
        callers (e.g. async savevm vs. balloon auto-detect) cannot interleave
        bytes on the telnet socket.

        If ``idempotent`` is True, a single reconnect-and-retry is attempted
        on ``QEMUMonitorError`` — use for read-only HMP queries (info balloon,
        info snapshots, info status) where re-issuing the command is safe.
        Mutating commands (savevm, loadvm, delvm, balloon, stop, cont) MUST
        leave idempotent=False: retrying them on a live VM after a partial
        write can double-apply the state change.
        """
        if self._tn is None:
            raise QEMUMonitorError("Not connected")
        with self._monitor_lock:
            try:
                self._tn.write((cmd + "\n").encode("utf-8"))
                return self._read_until_prompt(timeout=timeout)
            except QEMUMonitorError as first_err:
                if not idempotent:
                    raise
                logger.warning(
                    "QEMU monitor transient failure on idempotent '%s' (%s); "
                    "reconnecting and retrying once",
                    cmd,
                    first_err,
                )
                try:
                    self._reconnect()
                except Exception as reconn_err:
                    raise QEMUMonitorError(
                        f"Reconnect after transient failure on '{cmd}' also failed: "
                        f"{reconn_err} (original error: {first_err})"
                    ) from reconn_err
                self._tn.write((cmd + "\n").encode("utf-8"))
                return self._read_until_prompt(timeout=timeout)

    # ------------------------------------------------------------------
    # Balloon helpers — inflate before savevm to skip free guest pages
    # ------------------------------------------------------------------

    def balloon_get(self) -> int:
        """Return current balloon actual size in MB, or 0 on error."""
        resp = self._send_command("info balloon", timeout=5, idempotent=True)
        import re as _re

        m = _re.search(r"actual=(\d+)", resp)
        return int(m.group(1)) if m else 0

    def balloon_set(
        self, target_mb: int, wait: bool = True, max_wait: float = 5.0
    ) -> int:
        """Set balloon target in MB.  Returns actual size after waiting.

        Direction-aware: on inflation (shrinking guest RAM) we wait until
        actual <= target+tol; on deflation/restore (giving RAM back to the
        guest) we wait until actual >= target-tol. The old code only handled
        the inflation direction, which silently short-circuited restores and
        let the caller resume the guest while it was still memory-starved.
        """
        tol_mb = 256
        before = self.balloon_get()
        self._send_command(f"balloon {target_mb}", timeout=5)
        if not wait:
            return target_mb
        # Decide direction from the pre-command size so we don't flip mid-poll.
        deflating = before and before < target_mb  # restoring RAM to guest
        deadline = time.time() + max_wait
        while time.time() < deadline:
            actual = self.balloon_get()
            if actual:
                if deflating:
                    if actual >= target_mb - tol_mb:
                        return actual
                else:
                    if actual <= target_mb + tol_mb:
                        return actual
            time.sleep(0.5)
        return self.balloon_get()

    @staticmethod
    def _snapshot_record(info: str, name: str) -> Optional[str]:
        """Return the normalized HMP snapshot row for an exact tag."""
        for line in (info or "").splitlines():
            fields = line.split()
            if name in fields:
                return " ".join(fields)
        return None

    def savevm(
        self,
        name: str,
        timeout: float = 300.0,
        balloon_target_mb: int = 0,
        balloon_wait_s: float = 5.0,
    ) -> str:
        """Save VM state. Returns monitor response.

        savevm can take a while for large RAM VMs. Default timeout bumped to
        300s because under a savevm storm (e.g. ~30 guests savevm'ing on the
        same host disk simultaneously) a single savevm can stretch to several
        minutes due to disk contention. After the command returns, we also
        send 'info snapshots' to verify the snapshot was created, which also
        acts as a synchronization barrier.

        If balloon_target_mb > 0, inflates the balloon before savevm to
        reduce the amount of RAM that needs to be serialized, then deflates
        back to the original size after savevm completes.
        """
        original_balloon = 0
        deflated = False
        if balloon_target_mb > 0:
            original_balloon = self.balloon_get()
            if original_balloon and original_balloon > balloon_target_mb + 256:
                actual = self.balloon_set(balloon_target_mb, max_wait=balloon_wait_s)
                deflated = True
                logger.info(
                    "Balloon: %dMB -> %dMB before savevm (target=%dMB, max_wait=%.1fs)",
                    original_balloon,
                    actual,
                    balloon_target_mb,
                    balloon_wait_s,
                )

        try:
            t0 = time.time()
            before_info = self._send_command(
                "info snapshots",
                timeout=30,
                idempotent=True,
            )
            before_record = self._snapshot_record(before_info, name)
            # Pause guest first: avoids QEMU's iterative dirty-page copy loop
            # (savevm uses live-migration machinery by default). With the guest
            # stopped, savevm becomes a single linear RAM dump — typically
            # 15-25% faster, especially for busy guests like Chrome.
            #
            # Timeouts are deliberately generous (30s) instead of 5s: under a
            # savevm storm (e.g. ~30 guests on one host) the QEMU monitor thread
            # can't return its prompt within 5s even for trivial commands like
            # `stop`/`cont`, because disk and the ssh tunnel are saturated.
            _t_wait = time.time()
            with _acquire_snapshot_slot(self._ssh_host):
                _wait_s = time.time() - _t_wait
                _t_op = time.time()
                self._send_command("stop", timeout=30.0)
                save_error = None
                cont_error = None
                try:
                    resp = self._send_command(f"savevm {name}", timeout=timeout)
                except QEMUMonitorError as exc:
                    # Do not retry savevm: the command may have completed even
                    # when its trailing HMP prompt was lost.  Reissuing it could
                    # overwrite a valid snapshot while the first command is
                    # still settling.
                    save_error = exc
                    resp = ""
                finally:
                    if save_error is None:
                        try:
                            self._send_command("cont", timeout=30.0)
                        except QEMUMonitorError as exc:
                            cont_error = exc

                if save_error is not None or cont_error is not None:
                    # The monitor stream is no longer trustworthy after a lost
                    # prompt.  Reconnect, make sure the guest is running, then
                    # verify the snapshot by name.  Verification is the only
                    # safe way to distinguish "completed but prompt lost" from
                    # a genuinely failed save without replaying savevm.
                    self._reconnect()
                    self._send_command("cont", timeout=30.0)
                # Verify it was actually created
                verify = self._send_command(
                    "info snapshots",
                    timeout=30,
                    idempotent=True,
                )
                _op_s = time.time() - _t_op
            elapsed = time.time() - t0
            after_record = self._snapshot_record(verify, name)
            if after_record is None:
                logger.error(
                    "QEMU monitor: savevm %s FAILED to create snapshot "
                    "(elapsed=%.2fs, slot_wait=%.2fs, op=%.2fs); "
                    "monitor likely dead. info snapshots output: %r",
                    name,
                    elapsed,
                    _wait_s,
                    _op_s,
                    verify,
                )
                raise RuntimeError(
                    f"savevm {name!r} did not produce a snapshot "
                    f"(elapsed={elapsed:.2f}s, op={_op_s:.2f}s); "
                    f"QEMU monitor may be dead. info snapshots: {verify!r}"
                )
            if save_error is not None:
                if before_record == after_record:
                    raise QEMUMonitorError(
                        f"savevm {name!r} lost its prompt and the snapshot record "
                        "did not change; refusing to treat a pre-existing "
                        "same-name snapshot as success"
                    ) from save_error
                logger.warning(
                    "QEMU monitor: savevm %s completed but its prompt was lost; "
                    "reconnected and verified the snapshot (%s)",
                    name,
                    save_error,
                )
                return verify
            logger.info(
                "QEMU monitor: savevm %s completed in %.2fs "
                "(slot_wait=%.2fs, op=%.2fs)",
                name,
                elapsed,
                _wait_s,
                _op_s,
            )
            return resp
        finally:
            # Restore balloon to original size. Must block: otherwise the
            # caller resumes the guest before the balloon driver has handed
            # pages back, and chrome thrashes in the still-deflated guest
            # (~1.5GB instead of 5GB) -> controller port unreachable ->
            # screenshot retries fail -> InstanceFailedError.
            #
            # In a finally so that ANY failure in the savevm path (stop,
            # savevm, cont, info snapshots) still restores guest RAM. Before
            # this was outside the try, a mid-savevm EOF left the guest
            # deflated forever and every subsequent step thrashed.
            if deflated:
                try:
                    actual = self.balloon_set(
                        original_balloon,
                        wait=True,
                        max_wait=10.0,
                    )
                    logger.info(
                        "Balloon: restored to %dMB after savevm (actual=%dMB)",
                        original_balloon,
                        actual,
                    )
                except Exception as restore_err:
                    logger.warning(
                        "Balloon: failed to restore to %dMB after savevm: %s",
                        original_balloon,
                        restore_err,
                    )

    def loadvm(self, name: str, timeout: float = 60.0) -> str:
        """Load VM state. Returns monitor response.

        After loadvm, the guest OS resumes from the saved state. Network
        connections from before the save are restored (they may be stale
        on the host side but the guest thinks they're fine).

        Gated by the shared per-host snapshot slot: loadvm reads the whole
        saved RAM blob from the same qcow2 file that savevm writes, so
        running them concurrently saturates the host's storage + the
        monitor thread. Without this gate, N workers could all loadvm at
        once while savevm is also running under its own slot, starving
        the QEMU monitor and causing "telnet connection closed" EOFs.
        """
        t0 = time.time()
        _t_wait = time.time()
        with _acquire_snapshot_slot(self._ssh_host):
            _wait_s = time.time() - _t_wait
            _t_op = time.time()
            resp = self._send_command(f"loadvm {name}", timeout=timeout)
            _op_s = time.time() - _t_op
        elapsed = time.time() - t0
        logger.info(
            "QEMU monitor: loadvm %s completed in %.2fs (slot_wait=%.2fs, op=%.2fs)",
            name,
            elapsed,
            _wait_s,
            _op_s,
        )
        return resp

    def delvm(self, name: str, timeout: float = 15.0) -> str:
        """Delete a saved VM state.

        Gated by the same per-host snapshot slot as savevm/loadvm: delvm
        rewrites the qcow2 L1/L2 tables and can block the monitor thread
        under disk contention.
        """
        t0 = time.time()
        _t_wait = time.time()
        with _acquire_snapshot_slot(self._ssh_host):
            _wait_s = time.time() - _t_wait
            _t_op = time.time()
            resp = self._send_command(f"delvm {name}", timeout=timeout)
            _op_s = time.time() - _t_op
        elapsed = time.time() - t0
        logger.info(
            "QEMU monitor: delvm %s completed in %.2fs (slot_wait=%.2fs, op=%.2fs)",
            name,
            elapsed,
            _wait_s,
            _op_s,
        )
        return resp

    def stop_vm(self, timeout: float = 5.0) -> str:
        """Pause the VM (HMP 'stop')."""
        return self._send_command("stop", timeout=timeout)

    def cont_vm(self, timeout: float = 5.0) -> str:
        """Resume the VM (HMP 'cont')."""
        return self._send_command("cont", timeout=timeout)

    def info_status(self, timeout: float = 5.0) -> str:
        """Query VM run state (HMP 'info status'). Idempotent/safe to retry."""
        return self._send_command("info status", timeout=timeout, idempotent=True)

    def reset_guest_network(self, device: str = "net0", timeout: float = 5.0) -> None:
        """Toggle the guest NIC off then on via HMP ``set_link``.

        After ``loadvm``, the guest TCP stack may have stale connections that
        prevent the Flask HTTP server from accepting new ones (manifests as
        FIN-WAIT-2 buildup on the host and /screenshot timeouts). Cycling the
        link forces the guest kernel to re-initialise the NIC, clearing stale
        state so the HTTP server can serve again.
        """
        self._send_command(f"set_link {device} off", timeout=timeout)
        time.sleep(0.1)
        self._send_command(f"set_link {device} on", timeout=timeout)
        logger.info("QEMU monitor: reset guest network link (%s off/on)", device)

    def info_block(self, timeout: float = 10.0) -> str:
        """List all block devices (HMP 'info block')."""
        return self._send_command("info block", timeout=timeout)

    def drive_del(self, device_id: str, timeout: float = 10.0) -> str:
        """Remove a block device (HMP 'drive_del')."""
        return self._send_command(f"drive_del {device_id}", timeout=timeout)

    def drive_add(
        self, device_id: str, file_path: str, fmt: str = "qcow2", timeout: float = 10.0
    ) -> str:
        """Add a block device with a new file (HMP 'drive_add').

        Uses 'drive_add 0 id=<device_id>,file=<path>,format=<fmt>,file.locking=off'.
        """
        return self._send_command(
            f"drive_add 0 id={device_id},file={file_path},format={fmt},file.locking=off",
            timeout=timeout,
        )

    def change_medium(
        self, device_id: str, file_path: str, timeout: float = 10.0
    ) -> str:
        """Change the medium of a block device (HMP 'change').

        This swaps the backing file without removing the device.
        """
        return self._send_command(
            f"change {device_id} {file_path}",
            timeout=timeout,
        )

    def info_snapshots(self, timeout: float = 10.0) -> str:
        """List all snapshots."""
        return self._send_command("info snapshots", timeout=timeout, idempotent=True)
