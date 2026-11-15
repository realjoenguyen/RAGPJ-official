"""Host-side QEMU VNC screen recorder using GStreamer rfbsrc.

Replaces the in-guest ffmpeg recorder so we don't burn ~700MB of guest RAM.
The recorder spawns `gst-launch-1.0` either locally on this machine, or via
SSH on the VM host (when DesktopEnv talks to a remote QEMU host).

QEMU exposes the raw RFB stream on IPv6 loopback (`[::]:vnc_port`) because
nginx grabs IPv4 on the same port for noVNC. We therefore connect to `::1`
on the host where QEMU runs.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
import uuid
from typing import Dict, List, Optional, Tuple

from desktop_env.controllers.python_utils import _make_rst_session

logger = logging.getLogger("desktopenv.hostrecorder")


_REMOTE_TMP_DIR = "/tmp/osworld-host-recordings"
_SSH_CMD_TIMEOUT = 30.0


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
        if value < 0:
            raise ValueError("must be non-negative")
        return value
    except Exception:
        logger.warning("Invalid %s=%r; using %.1f", name, raw, default)
        return default


_STOP_GRACE_SECONDS = _env_float("RECORDING_STOP_GRACE_SECONDS", 5.0)
_DISCARD_STOP_GRACE_SECONDS = _env_float(
    "RECORDING_DISCARD_GRACE_SECONDS",
    1.0,
)
# Use the conda env's gst-launch (has x264enc + rfbsrc + matroskamux). The conda
# env lives on shared NFS so it's reachable from any compute host. Override with
# OSWORLD_GST_LAUNCH_BIN if needed.
_GST_LAUNCH_BIN = os.getenv(
    "OSWORLD_GST_LAUNCH_BIN",
    "/path/to/workspace/anaconda3/envs/osworld/bin/gst-launch-1.0",
)
_FFMPEG_BIN = os.getenv(
    "OSWORLD_FFMPEG_BIN",
    "/path/to/workspace/anaconda3/envs/osworld/bin/ffmpeg",
)
_CURSOR_POLL_INTERVAL = (
    0.5  # 2 Hz: low enough to avoid X11/HTTP contention with the agent
)
_CURSOR_SPRITE_PATH = "/tmp/osworld-host-recordings/.cursor.png"
_CURSOR_SPRITE_W = 24
_CURSOR_SPRITE_H = 24


def _cursor_overlay_enabled() -> bool:
    return _env_flag("RECORDING_CURSOR_OVERLAY", True)


def _final_encode_preset() -> str:
    return os.getenv(
        "RECORDING_FINAL_PRESET",
        os.getenv("RECORDING_OVERLAY_PRESET", "medium"),
    )


def _final_encode_crf() -> str:
    return os.getenv(
        "RECORDING_FINAL_CRF",
        os.getenv("RECORDING_OVERLAY_CRF", "28"),
    )


def _ensure_cursor_sprite() -> Optional[str]:
    """Generate a 24x24 white-arrow-with-black-outline cursor PNG once."""
    if os.path.exists(_CURSOR_SPRITE_PATH):
        return _CURSOR_SPRITE_PATH
    try:
        from PIL import Image, ImageDraw

        os.makedirs(os.path.dirname(_CURSOR_SPRITE_PATH), exist_ok=True)
        img = Image.new("RGBA", (_CURSOR_SPRITE_W, _CURSOR_SPRITE_H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        # Classic arrow polygon. Tip at (0,0). Outline black, fill white.
        arrow = [(0, 0), (0, 18), (5, 14), (8, 21), (11, 20), (8, 13), (14, 13)]
        d.polygon(arrow, fill=(255, 255, 255, 255), outline=(0, 0, 0, 255))
        img.save(_CURSOR_SPRITE_PATH, "PNG")
        return _CURSOR_SPRITE_PATH
    except Exception as e:
        logger.warning("Could not generate cursor sprite: %s", e)
        return None


def _write_sendcmd_file(track: List[Tuple[float, int, int]], path: str) -> None:
    """Write an ffmpeg sendcmd script that drives the overlay filter's x/y.

    Polled samples are sparse (~2 Hz) to avoid X11 contention with the agent,
    so we linearly interpolate between consecutive samples at ~20 Hz so the
    cursor appears to glide smoothly in the final video instead of teleporting.
    """
    if not track:
        return
    step = 0.05  # 20 Hz overlay updates
    with open(path, "w") as f:
        for i in range(len(track)):
            t0, x0, y0 = track[i]
            if i == len(track) - 1:
                f.write(f"{t0:.3f} overlay x {int(x0)}, overlay y {int(y0)};\n")
                break
            t1, x1, y1 = track[i + 1]
            # Always emit the start sample.
            f.write(f"{t0:.3f} overlay x {int(x0)}, overlay y {int(y0)};\n")
            dt = t1 - t0
            if dt <= step:
                continue
            # Emit interpolated points strictly between t0 and t1.
            n = int(dt / step)
            for k in range(1, n):
                a = k / n
                ti = t0 + a * dt
                xi = int(round(x0 + a * (x1 - x0)))
                yi = int(round(y0 + a * (y1 - y0)))
                f.write(f"{ti:.3f} overlay x {xi}, overlay y {yi};\n")


def _remux_with_cursor(
    src_mkv: str,
    dest_mp4: str,
    cursor_track: List[Tuple[float, int, int]],
) -> bool:
    """Re-encode MKV->MP4 and overlay a synthetic cursor sprite from the polled track.

    If the cursor track is empty or the sprite cannot be generated, still encode
    the final MP4 with the same archival compression defaults.
    """
    if cursor_track and not _cursor_overlay_enabled():
        cursor_track = []
    sprite = _ensure_cursor_sprite() if cursor_track else None
    cmd: list
    cmds_file: Optional[str] = None
    if sprite and cursor_track:
        cmds_file = dest_mp4 + ".sendcmd.txt"
        try:
            _write_sendcmd_file(cursor_track, cmds_file)
        except Exception as e:
            logger.warning("Failed to write sendcmd file: %s", e)
            cmds_file = None

    if sprite and cmds_file:
        # Initial cursor coords come from the first sample so it doesn't flash at (0,0).
        x0, y0 = cursor_track[0][1], cursor_track[0][2]
        filter_complex = (
            f"[0:v]sendcmd=f={cmds_file}[v0];"
            f"[v0][1:v]overlay=eval=frame:x={x0}:y={y0}[outv]"
        )
        final_preset = _final_encode_preset()
        final_crf = _final_encode_crf()
        cmd = [
            _FFMPEG_BIN,
            "-y",
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            src_mkv,
            "-i",
            sprite,
            "-filter_complex",
            filter_complex,
            "-map",
            "[outv]",
            "-c:v",
            "libx264",
            "-preset",
            final_preset,
            "-crf",
            final_crf,
            "-pix_fmt",
            "yuv420p",
            "-map",
            "0:a?",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            dest_mp4,
        ]
    else:
        # No cursor track / no sprite: still produce the default compressed MP4.
        final_preset = _final_encode_preset()
        final_crf = _final_encode_crf()
        cmd = [
            _FFMPEG_BIN,
            "-y",
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            src_mkv,
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-preset",
            final_preset,
            "-crf",
            final_crf,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            dest_mp4,
        ]

    mode = "cursor-overlay encode" if sprite and cmds_file else "final encode"
    t0 = time.perf_counter()
    try:
        r = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=300,
        )
        if r.returncode != 0:
            logger.warning(
                "ffmpeg remux+overlay failed (rc=%d): %s",
                r.returncode,
                r.stderr.decode("utf-8", "replace")[:400],
            )
            return False
        ok = os.path.exists(dest_mp4) and os.path.getsize(dest_mp4) > 0
        if ok:
            logger.info(
                "HostRecorder ffmpeg %s completed in %.1fs",
                mode,
                time.perf_counter() - t0,
            )
        return ok
    except Exception as e:
        logger.warning("ffmpeg remux+overlay raised: %s", e)
        return False
    finally:
        if cmds_file and os.path.exists(cmds_file):
            try:
                os.remove(cmds_file)
            except OSError:
                pass


# Backwards-compat alias for any callers expecting the old name.
def _remux_mkv_to_mp4(src_mkv: str, dest_mp4: str) -> bool:
    return _remux_with_cursor(src_mkv, dest_mp4, [])


# Module-level registry so SetupController and PythonController share a single
# recorder per (vm_host, vnc_port). The first start() spawns the pipeline; the
# second start() is a no-op. stop() removes the entry from the registry.
_recorders: "Dict[Tuple[Optional[str], int], HostRecorder]" = {}


def supports_raw_vnc_provider(provider_name: Optional[str]) -> bool:
    """Return whether HostRecorder can attach to this provider's raw RFB port."""
    return (provider_name or "").strip().lower() != "docker"


def get_or_create(
    vm_host: Optional[str],
    vnc_port: int,
    vm_ip: Optional[str] = None,
    server_port: Optional[int] = None,
) -> "HostRecorder":
    key = (vm_host, vnc_port)
    rec = _recorders.get(key)
    if rec is None:
        rec = HostRecorder(vm_host, vnc_port, vm_ip=vm_ip, server_port=server_port)
        _recorders[key] = rec
    elif vm_ip is not None and rec.vm_ip is None:
        # Late-binding: SetupController may construct without ip, then PythonController
        # adds it. Update so the cursor poller has somewhere to call.
        rec.vm_ip = vm_ip
        rec.server_port = server_port
    return rec


def _drop_from_registry(rec: "HostRecorder") -> None:
    key = (rec.vm_host, rec.vnc_port)
    existing = _recorders.get(key)
    if existing is rec:
        _recorders.pop(key, None)


class HostRecorder:
    """Spawns gst-launch-1.0 either locally or over SSH to record the VNC stream."""

    def __init__(
        self,
        vm_host: Optional[str],
        vnc_port: int,
        vm_ip: Optional[str] = None,
        server_port: Optional[int] = None,
    ):
        self.vm_host: Optional[str] = (
            vm_host if vm_host and vm_host != "local" else None
        )
        self.vnc_port: int = int(vnc_port)
        self.vm_ip: Optional[str] = vm_ip
        self.server_port: Optional[int] = server_port
        self._temp_path: Optional[str] = None
        self._local_proc: Optional[subprocess.Popen] = None
        self._remote_pid: Optional[int] = None
        self._started: bool = False
        # Cursor poll state
        self._cursor_track: List[Tuple[float, int, int]] = []
        self._cursor_thread: Optional[threading.Thread] = None
        self._cursor_stop: Optional[threading.Event] = None
        self._record_start_ts: Optional[float] = None

    def __repr__(self) -> str:
        return (
            f"HostRecorder(vm_host={self.vm_host!r}, vnc_port={self.vnc_port}, "
            f"started={self._started}, temp={self._temp_path!r}, "
            f"local_pid={self._local_proc.pid if self._local_proc else None}, "
            f"remote_pid={self._remote_pid})"
        )

    # ---- public API -------------------------------------------------------
    def is_running(self) -> bool:
        if not self._started:
            return False
        if self._local_proc is not None:
            return self._local_proc.poll() is None
        # Remote: trust _started; we can't cheaply re-check across SSH every call.
        return self._remote_pid is not None

    def start(self) -> bool:
        if self._started and self.is_running():
            logger.info("HostRecorder already running: %s", self)
            return True
        try:
            self._temp_path = (
                f"{_REMOTE_TMP_DIR}/{self.vnc_port}-{uuid.uuid4().hex}.mkv"
            )
            if self.vm_host is None:
                ok = self._start_local()
            else:
                ok = self._start_remote()
            if ok:
                self._record_start_ts = time.monotonic()
                self._start_cursor_poller()
            return ok
        except Exception as e:
            logger.warning("HostRecorder.start() failed for %s: %s", self, e)
            return False

    # ---- cursor poller ----------------------------------------------------
    def _start_cursor_poller(self) -> None:
        if not _cursor_overlay_enabled():
            self._cursor_track = []
            logger.info(
                "HostRecorder: cursor overlay disabled via RECORDING_CURSOR_OVERLAY."
            )
            return
        if self.vm_ip is None or self.server_port is None:
            logger.info("HostRecorder: no vm_ip/server_port; cursor overlay disabled.")
            return
        self._cursor_track = []
        self._cursor_stop = threading.Event()
        self._cursor_thread = threading.Thread(
            target=self._cursor_poll_loop,
            name=f"hostrec-cursor-{self.vnc_port}",
            daemon=True,
        )
        self._cursor_thread.start()

    def _cursor_poll_loop(self) -> None:
        url = f"http://{self.vm_ip}:{self.server_port}/cursor_position"
        sess = _make_rst_session()
        start = self._record_start_ts or time.monotonic()
        # Short request timeout: if the guest is busy, drop the sample rather
        # than block. The agent's commands take priority on the in-guest server.
        try:
            while self._cursor_stop is not None and not self._cursor_stop.is_set():
                t = time.monotonic() - start
                try:
                    r = sess.get(
                        url,
                        timeout=(0.5, 0.5),
                        headers={"Connection": "close"},
                    )
                    if r.status_code == 200:
                        data = r.json()
                        if isinstance(data, (list, tuple)) and len(data) >= 2:
                            x, y = int(data[0]), int(data[1])
                            self._cursor_track.append((t, x, y))
                except Exception:
                    # Best-effort: missed samples just leave gaps in the cursor track.
                    pass
                # Sleep with cancellation support
                if self._cursor_stop.wait(_CURSOR_POLL_INTERVAL):
                    break
        finally:
            try:
                sess.close()
            except Exception:
                pass

    def _stop_cursor_poller(self) -> None:
        if self._cursor_stop is not None:
            self._cursor_stop.set()
        if self._cursor_thread is not None:
            self._cursor_thread.join(timeout=2.0)
        self._cursor_thread = None
        self._cursor_stop = None

    def stop(self, dest: str, save: bool) -> bool:
        if not self._started:
            logger.debug("HostRecorder.stop() called but not started: %s", self)
            return False
        try:
            self._stop_cursor_poller()
            if self.vm_host is None:
                ok = self._stop_local(dest, save)
            else:
                ok = self._stop_remote(dest, save)
        except Exception as e:
            logger.warning("HostRecorder.stop() failed for %s: %s", self, e)
            ok = False
        finally:
            self._started = False
            self._local_proc = None
            self._remote_pid = None
            self._cursor_track = []
            _drop_from_registry(self)
        return ok

    # ---- pipeline construction -------------------------------------------
    def _gst_pipeline(self) -> str:
        # NOTE: -e is set as a top-level flag, not inside the pipeline string.
        # x264enc settings:
        #   speed-preset=faster     — preset=ultrafast drops quality hard and
        #                             defaults to Constrained Baseline (~800 kbps
        #                             for 1080p, blurry text). `faster` is still
        #                             real-time at 5 fps on any modern CPU and
        #                             enables proper rate control.
        #   pass=qual / quantizer=20 — constant CRF ≈ 20 (near-lossless for
        #                             screen content with sharp text/UI edges).
        return (
            # videorate is load-bearing: rfbsrc only emits on VNC framebuffer
            # updates, so idle screens starve the muxer and leave the .mkv
            # header-less/unplayable. videorate duplicates the last buffer to
            # keep a steady stream regardless of source activity.
            # matroskamux streamable=true is load-bearing: rfbsrc errors on EOS
            # shutdown, so we need a muxer that doesn't require clean EOS.
            # format=I420 (= yuv420p) capsfilter is load-bearing: rfbsrc
            # emits RGB and x264enc would otherwise default to High 4:4:4
            # Predictive profile, which Safari refuses to play.
            f"rfbsrc host=::1 port={self.vnc_port} ! videoconvert ! "
            "video/x-raw,format=I420 ! "
            "videorate ! video/x-raw,framerate=5/1 ! "
            "x264enc speed-preset=faster pass=qual quantizer=20 ! "
            f"matroskamux streamable=true ! filesink location={self._temp_path}"
        )

    # ---- local mode -------------------------------------------------------
    def _start_local(self) -> bool:
        os.makedirs(_REMOTE_TMP_DIR, exist_ok=True)
        cmd = [_GST_LAUNCH_BIN, "-e"] + shlex.split(self._gst_pipeline())
        logger.info(
            "HostRecorder starting local recording: vnc_port=%d temp=%s",
            self.vnc_port,
            self._temp_path,
        )
        try:
            self._local_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except FileNotFoundError as e:
            logger.warning("gst-launch-1.0 not found locally: %s", e)
            return False
        # Quick liveness check.
        time.sleep(0.3)
        if self._local_proc.poll() is not None:
            err = b""
            try:
                if self._local_proc.stderr is not None:
                    err = self._local_proc.stderr.read() or b""
            except Exception:
                pass
            logger.warning(
                "Local gst-launch exited immediately (rc=%s): %s",
                self._local_proc.returncode,
                err.decode("utf-8", "replace")[:400],
            )
            return False
        self._started = True
        return True

    def _stop_local(self, dest: str, save: bool) -> bool:
        proc = self._local_proc
        if proc is None:
            return False
        if not save:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=_DISCARD_STOP_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    logger.warning("gst-launch did not exit on discard; killing")
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=5)
            if self._temp_path and os.path.exists(self._temp_path):
                try:
                    os.remove(self._temp_path)
                except OSError:
                    pass
            return True
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=_STOP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                logger.warning("gst-launch did not exit on SIGINT; killing")
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)
        if save:
            if self._temp_path and os.path.exists(self._temp_path):
                os.makedirs(
                    os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True
                )
                # gst writes .mkv (matroskamux survives non-clean EOS); remux to
                # .mp4 in place so the monitor + browser playback work unchanged.
                ok = _remux_with_cursor(self._temp_path, dest, self._cursor_track)
                try:
                    os.remove(self._temp_path)
                except OSError:
                    pass
                if ok:
                    logger.info("HostRecorder saved local recording to %s", dest)
                return ok
            logger.warning(
                "HostRecorder local stop: temp file missing (%s)", self._temp_path
            )
            return False
        return True

    # ---- remote mode ------------------------------------------------------
    def _ssh_base(self) -> list:
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "ConnectTimeout=10",
            self.vm_host,
        ]

    def _start_remote(self) -> bool:
        log_path = f"{self._temp_path}.log"
        # gst-launch -e ... in background, print PID
        remote_cmd = (
            f"mkdir -p {shlex.quote(_REMOTE_TMP_DIR)} && "
            f"nohup {_GST_LAUNCH_BIN} -e {self._gst_pipeline()} "
            f"> {shlex.quote(log_path)} 2>&1 & echo $!"
        )
        logger.info(
            "HostRecorder starting remote recording on %s: vnc_port=%d temp=%s",
            self.vm_host,
            self.vnc_port,
            self._temp_path,
        )
        try:
            result = subprocess.run(
                self._ssh_base() + [remote_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=_SSH_CMD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "SSH timeout while starting remote recorder on %s", self.vm_host
            )
            return False
        if result.returncode != 0:
            logger.warning(
                "SSH start failed on %s (rc=%d): %s",
                self.vm_host,
                result.returncode,
                result.stderr.decode("utf-8", "replace")[:400],
            )
            return False
        out = result.stdout.decode("utf-8", "replace").strip()
        try:
            self._remote_pid = int(out.splitlines()[-1].strip())
        except (ValueError, IndexError):
            logger.warning("Could not parse remote PID from output: %r", out)
            return False
        self._started = True
        return True

    def _stop_remote(self, dest: str, save: bool) -> bool:
        if self._remote_pid is None or self._temp_path is None:
            return False
        pid = self._remote_pid
        if not save:
            discard_checks = max(1, int(_DISCARD_STOP_GRACE_SECONDS / 0.2))
            discard_cmd = (
                f"kill -TERM {pid} 2>/dev/null || true; "
                f"for i in $(seq 1 {discard_checks}); do "
                f"  kill -0 {pid} 2>/dev/null || break; "
                f"  sleep 0.2; "
                f"done; "
                f"kill -KILL {pid} 2>/dev/null || true; "
                f"rm -f {shlex.quote(self._temp_path)} "
                f"{shlex.quote(self._temp_path + '.log')}"
            )
            try:
                result = subprocess.run(
                    self._ssh_base() + [discard_cmd],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=max(5.0, _DISCARD_STOP_GRACE_SECONDS + 5.0),
                )
                if result.returncode != 0:
                    logger.warning(
                        "SSH discard stop failed on %s (rc=%d): %s",
                        self.vm_host,
                        result.returncode,
                        result.stderr.decode("utf-8", "replace")[:400],
                    )
                    return False
                return True
            except subprocess.TimeoutExpired:
                logger.warning(
                    "SSH timeout while discarding remote recorder on %s",
                    self.vm_host,
                )
                return False

        # Send SIGINT and wait briefly for graceful exit so the muxer can flush.
        stop_checks = max(1, int(_STOP_GRACE_SECONDS / 0.5))
        wait_loop = (
            f"kill -INT {pid} 2>/dev/null || true; "
            f"for i in $(seq 1 {stop_checks}); do "
            f"  kill -0 {pid} 2>/dev/null || break; "
            f"  sleep 0.5; "
            f"done"
        )
        try:
            subprocess.run(
                self._ssh_base() + [wait_loop],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=_SSH_CMD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "SSH timeout while stopping remote recorder on %s", self.vm_host
            )

        ok = True
        if save:
            os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
            # Stage scp to a local .mkv tempfile, then ffmpeg-remux to dest .mp4.
            local_mkv = f"/tmp/osworld-host-recordings-staging/{self.vnc_port}-{uuid.uuid4().hex}.mkv"
            os.makedirs(os.path.dirname(local_mkv), exist_ok=True)
            scp_cmd = [
                "scp",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "ConnectTimeout=10",
                f"{self.vm_host}:{self._temp_path}",
                local_mkv,
            ]
            try:
                r = subprocess.run(
                    scp_cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=_SSH_CMD_TIMEOUT * 4,
                )
                if r.returncode != 0:
                    logger.warning(
                        "scp of recording from %s failed: %s",
                        self.vm_host,
                        r.stderr.decode("utf-8", "replace")[:400],
                    )
                    ok = False
                else:
                    ok = _remux_with_cursor(local_mkv, dest, self._cursor_track)
                    if ok:
                        logger.info("HostRecorder saved remote recording to %s", dest)
            except subprocess.TimeoutExpired:
                logger.warning("scp timed out fetching recording from %s", self.vm_host)
                ok = False
            finally:
                try:
                    if os.path.exists(local_mkv):
                        os.remove(local_mkv)
                except OSError:
                    pass

        # Always best-effort clean up the remote temp file + log.
        try:
            subprocess.run(
                self._ssh_base()
                + [
                    f"rm -f {shlex.quote(self._temp_path)} {shlex.quote(self._temp_path + '.log')}"
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=_SSH_CMD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            pass
        return ok
