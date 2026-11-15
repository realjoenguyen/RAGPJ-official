"""Screenshot and recovery probes for the warm VM pool."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from typing import Optional

import requests

from .candidate_execution import qmp_screenshot_bytes_for_owner
from .shared import (
    execute_action_via_qga,
    is_valid_screenshot_bytes,
    pyautogui_command,
    screenshot_health_reason,
)
from .warm_clock import time


logger = logging.getLogger("desktopenv.agent")
_QMP_SCREENSHOT_LOG_CONTEXT = "Warm VM QMP screendump"
_X_READINESS_ACTION = (
    "_display_size = pyautogui.size(); "
    "assert _display_size.width > 0 and _display_size.height > 0"
)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _remember_screenshot_rejection(self, idx: int, reason: str) -> None:
    rejections = getattr(self, "_warm_screenshot_rejections", None)
    if not isinstance(rejections, dict):
        rejections = {}
        self._warm_screenshot_rejections = rejections
    rejections[idx] = reason


def _clear_screenshot_rejection(self, idx: int) -> None:
    rejections = getattr(self, "_warm_screenshot_rejections", None)
    if isinstance(rejections, dict):
        rejections.pop(idx, None)


def _screenshot_size(content: bytes) -> tuple[int, int]:
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(content)) as image:
        return image.size


def _recovery_frames_near_match(previous: bytes, current: bytes) -> bool:
    """Ignore tiny dynamic pixels while rejecting real display transitions."""
    try:
        from io import BytesIO

        from PIL import Image, ImageChops, ImageStat

        size = (320, 180)
        with Image.open(BytesIO(previous)) as image:
            before = image.convert("RGB").resize(size, Image.Resampling.BILINEAR)
        with Image.open(BytesIO(current)) as image:
            after = image.convert("RGB").resize(size, Image.Resampling.BILINEAR)
        diff = ImageChops.difference(before, after)
        mean_diff = sum(ImageStat.Stat(diff).mean) / 3.0
        red, green, blue = diff.split()
        peak_diff = ImageChops.lighter(ImageChops.lighter(red, green), blue)
        histogram = peak_diff.histogram()
        changed_ratio = sum(histogram[13:]) / float(sum(histogram))
        return mean_diff <= _env_float(
            "GT_ROLLOUT_RECOVERY_MEAN_DIFF_TOLERANCE", 2.0
        ) and changed_ratio <= _env_float(
            "GT_ROLLOUT_RECOVERY_CHANGED_PIXEL_RATIO_TOLERANCE", 0.001
        )
    except Exception:
        return False


def _warm_qemu_screenshot_enabled(self) -> bool:
    return self._env_flag("GT_ROLLOUT_WARM_QEMU_SCREENSHOT", True)


def _qmp_port_for_idx(self, idx: int) -> Optional[int]:
    qmp_ports = getattr(self, "_qmp_ports", [])
    if idx < len(qmp_ports):
        return qmp_ports[idx]
    return None


def _http_screenshot_bytes(
    self,
    server_port: int,
    timeout: float = 5.0,
) -> Optional[bytes]:
    http_host = self.ssh_host or "localhost"
    try:
        r = requests.get(
            f"http://{http_host}:{server_port}/screenshot", timeout=(2, timeout)
        )
        if r.status_code == 200 and is_valid_screenshot_bytes(r.content):
            return r.content
        if r.status_code == 200 and r.content:
            logger.warning(
                "Warm VM HTTP screenshot returned invalid image bytes "
                "(server_port=%s, bytes=%d)",
                server_port,
                len(r.content),
            )
    except Exception:
        pass
    return None


def _qmp_snapshot_manager_cls():
    from . import warm_vm_pool

    return warm_vm_pool.QMPQEMUSnapshotManager


def _qmp_screenshot_bytes(
    self, qmp_port: int, timeout: float = 10.0
) -> Optional[bytes]:
    return qmp_screenshot_bytes_for_owner(
        self,
        _qmp_snapshot_manager_cls(),
        qmp_port,
        timeout,
        _QMP_SCREENSHOT_LOG_CONTEXT,
    )


def _warm_screenshot_bytes(
    self,
    idx: int,
    server_port: int,
    timeout: float = 5.0,
    *,
    require_usable: bool = False,
) -> Optional[bytes]:
    qmp_port = self._qmp_port_for_idx(idx)
    if qmp_port and self._warm_qemu_screenshot_enabled():
        content = self._qmp_screenshot_bytes(qmp_port, timeout=max(timeout, 10.0))
        reason = (
            screenshot_health_reason(content)
            if require_usable
            else (None if is_valid_screenshot_bytes(content) else "invalid image bytes")
        )
        if reason is None:
            _clear_screenshot_rejection(self, idx)
            return content
        if content:
            _remember_screenshot_rejection(self, idx, f"QMP: {reason}")
            logger.debug(
                "Warm VM QMP screenshot is unusable "
                "(idx=%s, qmp_port=%s, bytes=%d, reason=%s)",
                idx,
                qmp_port,
                len(content),
                reason,
            )
            # A decoded QMP screendump is the authoritative display surface.
            # Do not let a stale guest-HTTP capture hide a collapsed display.
            return None

    content = self._http_screenshot_bytes(server_port, timeout=timeout)
    reason = (
        screenshot_health_reason(content)
        if require_usable
        else (None if is_valid_screenshot_bytes(content) else "invalid image bytes")
    )
    if reason is None:
        _clear_screenshot_rejection(self, idx)
        return content
    _remember_screenshot_rejection(self, idx, f"HTTP: {reason}")
    if content:
        logger.debug(
            "Warm VM HTTP screenshot is unusable "
            "(idx=%s, server_port=%s, bytes=%d, reason=%s)",
            idx,
            server_port,
            len(content),
            reason,
        )
    return None


def _screenshot_hash(self, server_port: int, timeout: float = 5.0) -> Optional[str]:
    """GET /screenshot and return md5[:8] of the PNG bytes, or None on failure."""
    content = self._http_screenshot_bytes(server_port, timeout=timeout)
    if content:
        return hashlib.md5(content).hexdigest()[:8]
    return None


def _warm_screenshot_hash(
    self,
    idx: int,
    server_port: int,
    timeout: float = 5.0,
) -> Optional[str]:
    """Return md5[:8] for a warm VM screenshot, preferring QMP screendump."""
    content = self._warm_screenshot_bytes(idx, server_port, timeout=timeout)
    if content:
        return hashlib.md5(content).hexdigest()[:8]
    return None


def _strip_hmp_ansi(text: str) -> str:
    # Strip ANSI CSI escapes + backspace/DEL; collapse whitespace.
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    text = re.sub(r"[\x08\x7f\r]", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _hmp_info_status(self, monitor_port: int) -> str:
    """Return compact HMP `info status` string, or 'ERR:<reason>' on failure."""
    try:
        resp = self._hmp_commands(monitor_port, ["info status"], timeout=5.0)
        raw = resp[0] if resp else ""
        clean = self._strip_hmp_ansi(raw)
        m = re.search(r"VM status:\s*([^\r\n(]+(?:\([^)]*\))?)", clean)
        if m:
            return m.group(1).strip()
        return clean[:120] if clean else "EMPTY"
    except Exception as e:
        return f"ERR:{e}"


def _guest_x_ready(self, idx: int, server_port: int) -> tuple[bool, str]:
    """Verify that pyautogui can connect to the restored guest X display."""
    probe_timeout = max(
        0.25,
        _env_float("GT_ROLLOUT_RECOVERY_X_PROBE_TIMEOUT_S", 3.0),
    )
    errors: list[str] = []
    qga_ports = getattr(self, "_qga_ports", [])
    if idx < len(qga_ports) and qga_ports[idx]:
        try:
            from scripts.python.qemu import QGAGuestAgent

            execute_action_via_qga(
                QGAGuestAgent,
                getattr(self, "ssh_host", None),
                int(qga_ports[idx]),
                _X_READINESS_ACTION,
                timeout=probe_timeout,
            )
            return True, "qga"
        except Exception as exc:
            errors.append(f"qga={str(exc)[-300:]}")

    http_host = getattr(self, "ssh_host", None) or "localhost"
    try:
        response = requests.post(
            f"http://{http_host}:{server_port}/execute",
            headers={"Content-Type": "application/json"},
            data=json.dumps(
                {
                    "command": pyautogui_command(_X_READINESS_ACTION),
                    "shell": False,
                }
            ),
            timeout=(min(2.0, probe_timeout), probe_timeout),
        )
        if response.status_code != 200:
            errors.append(f"http=status-{response.status_code}")
        else:
            result = response.json()
            returncode = int(result.get("returncode", 1))
            if returncode == 0:
                return True, "http"
            errors.append(
                f"http=rc-{returncode}:{str(result.get('error') or '')[-300:]}"
            )
    except Exception as exc:
        errors.append(f"http={str(exc)[-300:]}")

    detail = "; ".join(errors) if errors else "no X readiness transport"
    return False, detail


def _wait_for_guest_recovery(
    self,
    idx: int,
    server_port: int,
    monitor_port: int,
    baseline_hash: Optional[str],
    timeout: float = 30.0,
) -> bool:
    """Wait for a stable usable display and working guest X after loadvm."""
    t0 = time.time()
    require_divergence = self._env_flag(
        "GT_ROLLOUT_REQUIRE_SCREENSHOT_DIVERGENCE",
        False,
    )
    required_frames = max(
        2,
        _env_int("GT_ROLLOUT_RECOVERY_STABLE_SCREENSHOTS", 3),
    )
    required_stable_s = max(
        0.0,
        _env_float("GT_ROLLOUT_RECOVERY_STABLE_SECONDS", 1.0),
    )
    poll_interval_s = max(
        0.05,
        _env_float("GT_ROLLOUT_RECOVERY_SCREENSHOT_INTERVAL_S", 0.25),
    )
    # A playing video or animated page never yields near-identical frames.
    # Accept a display that stays usable this long without settling, as the
    # cold-launch path does; per-candidate adaptive settle still runs after.
    dynamic_accept_s = max(
        1.0,
        _env_float("GT_ROLLOUT_RECOVERY_DYNAMIC_ACCEPT_S", 5.0),
    )
    running = False
    while time.time() - t0 < timeout:
        st = self._hmp_info_status(monitor_port)
        if "running" in st.lower():
            running = True
            break
        time.sleep(0.2)
    if not running:
        logger.warning(
            "Warm VM %d: HMP never reached 'running' within %.1fs (last=%s)",
            idx,
            timeout,
            self._hmp_info_status(monitor_port),
        )
        return False

    last_hash = None
    stable_anchor: Optional[bytes] = None
    last_size: Optional[tuple[int, int]] = None
    last_x_status = "not probed"
    stable_count = 0
    stable_since = 0.0
    usable_since: Optional[float] = None
    while time.time() - t0 < timeout:
        content = self._warm_screenshot_bytes(
            idx,
            server_port,
            require_usable=True,
        )
        now = time.time()
        if content is None:
            stable_count = 0
            stable_since = 0.0
            usable_since = None
            last_hash = None
            stable_anchor = None
            last_size = None
        else:
            if usable_since is None:
                usable_since = now
            h = hashlib.md5(content).hexdigest()[:8]
            size = _screenshot_size(content)
            if (
                size != last_size
                or stable_anchor is None
                or not _recovery_frames_near_match(stable_anchor, content)
            ):
                stable_count = 1
                stable_since = now
                last_size = size
                stable_anchor = content
            else:
                stable_count += 1
            last_hash = h

            stable_for_s = max(0.0, now - stable_since)
            stable_enough = (
                stable_count >= required_frames and stable_for_s >= required_stable_s
            )
            divergence_ok = not require_divergence or (
                baseline_hash is not None and h != baseline_hash
            )
            dynamic_enough = (
                not stable_enough and now - usable_since >= dynamic_accept_s
            )
            if (stable_enough or dynamic_enough) and divergence_ok:
                x_ready, last_x_status = _guest_x_ready(self, idx, server_port)
                if x_ready:
                    logger.info(
                        "Warm VM %d: guest recovered in %.1fs "
                        "(display=%s usable_frames=%d stable_for=%.2fs size=%sx%s "
                        "hash=%s baseline=%s x_probe=%s)",
                        idx,
                        now - t0,
                        "stable" if stable_enough else "dynamic",
                        stable_count,
                        stable_for_s,
                        size[0],
                        size[1],
                        h,
                        baseline_hash,
                        last_x_status,
                    )
                    return True
                logger.debug(
                    "Warm VM %d: display frames usable but X probe failed: %s",
                    idx,
                    last_x_status,
                )
                stable_count = 0
                stable_since = 0.0
                usable_since = now
                last_hash = None
                stable_anchor = None
                last_size = None
        time.sleep(poll_interval_s)
    rejection = getattr(self, "_warm_screenshot_rejections", {}).get(idx)
    logger.warning(
        "Warm VM %d: guest display did not become stable and usable "
        "(baseline=%s last_hash=%s last_size=%s usable_frames=%d "
        "last_rejection=%s x_probe=%s) in %.1fs",
        idx,
        baseline_hash,
        last_hash,
        last_size,
        stable_count,
        rejection,
        last_x_status,
        timeout,
    )
    return False
