import logging
import os
import time
from typing import Any, Dict, Optional, Tuple, Union

import requests

from desktop_env.qga_policy import qga_allowed_for_current_mode
from desktop_env.controllers.python_utils import (
    _clip_timeout_to_budget,
    _remaining_budget_s,
    _sleep_with_budget,
)

logger = logging.getLogger("desktopenv.pycontroller")

# IEND chunk: length(4)=0, type='IEND', CRC=0xAE426082 — last 12 bytes of any valid PNG.
_PNG_END_MARKER = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
_JPEG_EOI = b"\xff\xd9"


class PythonScreenshotMixin:
    _http: requests.Session
    http_server: str
    last_screenshot_timing: Optional[Dict[str, Any]]
    retry_interval: float
    retry_times: int
    rollout_screenshot_pre_sleep: float
    rollout_screenshot_retries: int
    rollout_screenshot_retry_interval: float
    rollout_screenshot_timeout: Tuple[float, float]
    screenshot_recovery_attempts: int
    screenshot_recovery_interval: float
    screenshot_recovery_timeout: Tuple[float, float]
    screenshot_timeout: Union[Tuple[float, float], float]
    screenshot_total_budget_s: float
    _qemu_snapshot_mgr: Any
    _qemu_monitor_port: Optional[int]
    _qemu_qmp_port: Optional[int]
    _qemu_monitor_ssh_host: Optional[str]

    def _host_side_diag(self) -> Dict[str, Any]:
        raise NotImplementedError

    def log_last_guest_memory_snapshot(self, reason: str) -> None:
        raise NotImplementedError

    def _restart_guest_http_for_screenshot(self) -> bool:
        ssh_ep = getattr(self, "_vm_ssh_endpoint", None)
        if not ssh_ep:
            return False
        try:
            vm_ip, ssh_port = ssh_ep
            wait_s = float(os.getenv("OSWORLD_GUEST_SERVER_RESTART_WAIT_S", "5"))
            close_connections = getattr(self, "close_connections", None)
            if callable(close_connections):
                close_connections()
            from desktop_env.controllers.host_control import restart_guest_http_server

            return restart_guest_http_server(
                vm_ip,
                int(ssh_port),
                context="screenshot-failure",
                wait_s=wait_s,
            )
        except Exception as e:
            logger.debug("Guest HTTP restart for screenshot failed: %s", e)
            return False

    @staticmethod
    def _env_flag(name: str, default: bool = False) -> bool:
        raw = os.getenv(name)
        if raw is None:
            return default
        return raw.strip().lower() in {"1", "true", "yes", "on", "y"}

    def _get_qemu_screenshot_once(self) -> Optional[bytes]:
        mgr = getattr(self, "_qemu_snapshot_mgr", None)
        capture = getattr(mgr, "screendump_png", None)
        if not callable(capture):
            return None
        t0 = time.monotonic()
        try:
            content = capture()
            total_s = time.monotonic() - t0
            if not self._is_valid_image_response("image/png", content):
                logger.warning("QEMU screendump returned invalid image bytes")
                return None
            if self._is_blank_screenshot(content):
                logger.warning("QEMU screendump returned blank image")
                return None
            self.last_screenshot_timing = {
                "capture_s": round(total_s, 3),
                "encode_s": 0.0,
                "net_s": 0.0,
                "total_s": round(total_s, 3),
                "size_bytes": len(content),
                "method": "qemu-screendump",
            }
            logger.info(
                "QEMU screendump screenshot succeeded in %.2fs (%d bytes)",
                total_s,
                len(content),
            )
            return content
        except Exception as e:
            logger.warning("QEMU screendump screenshot failed: %s", e)
            return None

    def _ensure_qemu_screenshot_manager(self) -> bool:
        """Connect the QEMU monitor lazily for screenshot capture.

        GT-Rollout enables QEMU screenshots before its agent-specific setup
        runs.  The first env.reset() observation therefore needs to use the
        monitor ports already stored on the controller instead of waiting for
        the agent to wire a snapshot manager.
        """
        if getattr(self, "_qemu_snapshot_mgr", None) is not None:
            return True

        monitor_port = getattr(self, "_qemu_monitor_port", None)
        qmp_port = getattr(self, "_qemu_qmp_port", None)
        if monitor_port is None and qmp_port is None:
            return False

        ssh_host = getattr(self, "_qemu_monitor_ssh_host", None)
        if ssh_host == "local":
            ssh_host = None

        mgr = None
        try:
            from scripts.python import qemu as qemu_pkg

            mgr = qemu_pkg.make_qemu_snapshot_manager(
                host="localhost",
                monitor_port=int(
                    monitor_port if monitor_port is not None else qmp_port
                ),
                qmp_port=int(qmp_port) if qmp_port is not None else None,
                ssh_host=ssh_host,
            )
            mgr.connect()
            self._qemu_snapshot_mgr = mgr
            logger.info(
                "QEMU screenshot manager connected lazily "
                "(monitor_port=%s, qmp_port=%s, ssh_host=%s)",
                monitor_port,
                qmp_port,
                ssh_host,
            )
            return True
        except Exception as e:
            if mgr is not None:
                try:
                    mgr.close()
                except Exception:
                    pass
            logger.warning(
                "QEMU screenshot manager setup failed "
                "(monitor_port=%s, qmp_port=%s, ssh_host=%s): %s",
                monitor_port,
                qmp_port,
                ssh_host,
                e,
            )
            return False

    def _qemu_screenshot_requested(self) -> bool:
        if not qga_allowed_for_current_mode():
            return False
        return (
            self._env_flag("OSWORLD_QEMU_SCREENSHOT", False)
            or self._env_flag("OSWORLD_QEMU_SCREENSHOT_ROLLOUT", False)
            or self._env_flag("OSWORLD_QGA_HOT_PATH", False)
        )

    def _qemu_screenshot_strict_active(self) -> bool:
        if not qga_allowed_for_current_mode():
            return False
        return (
            self._env_flag("OSWORLD_QEMU_SCREENSHOT_STRICT", False)
            and getattr(self, "_qemu_snapshot_mgr", None) is not None
        )

    def _qemu_screenshot_http_fallback_enabled(self) -> bool:
        return self._env_flag("OSWORLD_QEMU_SCREENSHOT_HTTP_FALLBACK", True)

    def _try_qemu_screenshot_if_requested(self) -> Optional[bytes]:
        if not self._qemu_screenshot_requested():
            return None
        if not self._ensure_qemu_screenshot_manager():
            if (
                self._env_flag("OSWORLD_QEMU_SCREENSHOT_STRICT", False)
                and not self._qemu_screenshot_http_fallback_enabled()
            ):
                logger.error(
                    "QEMU screenshot strict mode is enabled but no monitor "
                    "manager could be connected; not falling back to Flask /screenshot"
                )
                return b""
            return None
        content = self._get_qemu_screenshot_once()
        if content is not None:
            return content
        if self._qemu_screenshot_strict_active():
            if self._qemu_screenshot_http_fallback_enabled():
                logger.warning(
                    "QEMU screenshot strict mode is enabled and screendump failed; "
                    "falling back to Flask /screenshot because runtime HTTP fallback is enabled"
                )
                return None
            logger.error(
                "QEMU screenshot strict mode is enabled and screendump failed; "
                "not falling back to Flask /screenshot"
            )
            return b""
        return None

    def _consume_recent_qemu_settle_screenshot(self) -> Optional[bytes]:
        if not self._env_flag("OSWORLD_QEMU_REUSE_SETTLE_SCREENSHOT", True):
            return None
        content = getattr(self, "_last_qemu_settle_screenshot", None)
        captured_at = getattr(self, "_last_qemu_settle_screenshot_monotonic", None)
        for attr in (
            "_last_qemu_settle_screenshot",
            "_last_qemu_settle_screenshot_monotonic",
        ):
            try:
                delattr(self, attr)
            except AttributeError:
                pass
        if not isinstance(content, (bytes, bytearray)) or not content:
            return None
        try:
            age_s = time.monotonic() - float(captured_at)
        except (TypeError, ValueError):
            return None
        try:
            max_age_s = float(os.getenv("OSWORLD_QEMU_SETTLE_CACHE_MAX_AGE_S", "1.0"))
        except (TypeError, ValueError):
            max_age_s = 1.0
        if max_age_s <= 0 or age_s > max_age_s:
            return None
        self.last_screenshot_timing = {
            "capture_s": 0.0,
            "encode_s": 0.0,
            "net_s": 0.0,
            "total_s": 0.0,
            "size_bytes": len(content),
            "method": "qemu-settle-cache",
            "cache_age_s": round(age_s, 3),
        }
        return bytes(content)

    def get_screenshot_rollout(self) -> Optional[bytes]:
        """Screenshot optimised for the GT-Rollout hot path.

        Uses tighter timeouts (3s connect, 5s read) with more retries (4×)
        since the server was just confirmed responsive by wait_for_vm_recovery.
        No recovery phase — if 4 fast retries fail, returns None quickly
        (~22s worst case vs ~75s with the normal path).
        """
        self.last_screenshot_timing = None
        cached_qemu_content = self._consume_recent_qemu_settle_screenshot()
        if cached_qemu_content is not None:
            return cached_qemu_content
        qemu_content = self._try_qemu_screenshot_if_requested()
        if qemu_content:
            return qemu_content
        if qemu_content == b"":
            return None

        timeout = self.rollout_screenshot_timeout
        retries = self.rollout_screenshot_retries
        interval = self.rollout_screenshot_retry_interval

        call_t0 = time.monotonic()
        pre_sleep_s = 0.0
        retry_sleep_s = 0.0
        failed_http_s = 0.0
        attempts_done = 0

        if self.rollout_screenshot_pre_sleep > 0:
            _ps0 = time.monotonic()
            time.sleep(self.rollout_screenshot_pre_sleep)
            pre_sleep_s = time.monotonic() - _ps0

        for attempt in range(retries):
            attempts_done += 1
            attempt_http_s = 0.0
            attempt_succeeded = False
            _t0 = time.monotonic()
            try:
                response = self._http.get(
                    self.http_server + "/screenshot",
                    timeout=timeout,
                    headers={"Connection": "close"},
                )
                if response.status_code == 200:
                    content_type = response.headers.get("Content-Type", "")
                    content = response.content
                    if self._is_valid_image_response(content_type, content):
                        if self._is_blank_screenshot(content):
                            attempt_http_s = time.monotonic() - _t0
                            logger.warning(
                                "Rollout screenshot blank (attempt %d/%d), retrying...",
                                attempt + 1,
                                retries,
                            )
                            failed_http_s += attempt_http_s
                            _rs0 = time.monotonic()
                            time.sleep(interval)
                            retry_sleep_s += time.monotonic() - _rs0
                            continue
                        _elapsed = time.monotonic() - _t0
                        attempt_http_s = _elapsed
                        capture_ms = float(response.headers.get("X-Capture-Ms", 0))
                        encode_ms = float(response.headers.get("X-Encode-Ms", 0))
                        guest_s = (capture_ms + encode_ms) / 1000.0
                        attempt_succeeded = True
                        self.last_screenshot_timing = {
                            "capture_s": round(capture_ms / 1000.0, 3),
                            "encode_s": round(encode_ms / 1000.0, 3),
                            "net_s": round(max(0, _elapsed - guest_s), 3),
                            "total_s": round(time.monotonic() - call_t0, 3),
                            "size_bytes": len(content),
                            "method": response.headers.get(
                                "X-Capture-Method", "legacy"
                            ),
                            "pre_sleep_s": round(pre_sleep_s, 3),
                            "retry_sleep_s": round(retry_sleep_s, 3),
                            "failed_http_s": round(failed_http_s, 3),
                            "attempts": attempts_done,
                            "fallback_used": False,
                        }
                        return content
                attempt_http_s = time.monotonic() - _t0
                logger.warning(
                    "Rollout screenshot attempt %d/%d failed (status=%d) for %s",
                    attempt + 1,
                    retries,
                    response.status_code,
                    self.http_server,
                )
            except Exception as e:
                attempt_http_s = time.monotonic() - _t0
                logger.warning(
                    "Rollout screenshot attempt %d/%d error for %s: %s",
                    attempt + 1,
                    retries,
                    self.http_server,
                    e,
                )
            if not attempt_succeeded:
                failed_http_s += attempt_http_s
            _rs0 = time.monotonic()
            time.sleep(interval)
            retry_sleep_s += time.monotonic() - _rs0

        logger.error(
            "Rollout screenshot failed after %d attempts for %s; falling back to normal get_screenshot()",
            retries,
            self.http_server,
        )
        fallback_t0 = time.monotonic()
        result = self.get_screenshot()
        fallback_s = time.monotonic() - fallback_t0
        # get_screenshot() overwrites last_screenshot_timing on success; merge
        # rollout-layer bookkeeping so the breakdown reconciles with wall time.
        base = self.last_screenshot_timing or {
            "capture_s": 0.0,
            "encode_s": 0.0,
            "net_s": 0.0,
            "total_s": 0.0,
            "size_bytes": 0,
            "method": "fallback_failed",
        }
        base.update(
            {
                "total_s": round(time.monotonic() - call_t0, 3),
                "pre_sleep_s": round(pre_sleep_s, 3),
                "retry_sleep_s": round(retry_sleep_s, 3),
                "failed_http_s": round(failed_http_s, 3),
                "attempts": attempts_done,
                "fallback_used": True,
                "fallback_s": round(fallback_s, 3),
            }
        )
        self.last_screenshot_timing = base
        return result

    @staticmethod
    def _is_valid_image_response(content_type: str, data: Optional[bytes]) -> bool:
        """Validate PNG/JPEG payload by magic AND end marker.

        Magic-only checks accept truncated PNGs that later raise
        ``broken PNG file (chunk b'\\x00\\x00\\x00\\x00')`` at consumers
        (e.g. the grounding model decoder). Verifying the IEND/EOI
        sentinel lets the retry loop re-fetch instead of returning
        corrupt bytes downstream.
        """
        del content_type
        if not isinstance(data, (bytes, bytearray)) or not data:
            return False
        buf = bytes(data) if isinstance(data, bytearray) else data
        if len(buf) >= 8 and buf[:8] == b"\x89PNG\r\n\x1a\n":
            return len(buf) >= 12 and buf[-12:] == _PNG_END_MARKER
        if len(buf) >= 3 and buf[:3] == b"\xff\xd8\xff":
            return len(buf) >= 4 and buf[-2:] == _JPEG_EOI
        return False

    @staticmethod
    def _is_blank_screenshot(data: bytes, std_threshold: float = 2.0) -> bool:
        """Return True if the image is nearly uniform (e.g. all-black VNC glitch).
        A real dark screen (terminal, GNOME desktop) still has UI elements that
        push std deviation well above the threshold."""
        try:
            from PIL import Image
            import numpy as np
            from io import BytesIO

            img = np.array(Image.open(BytesIO(data)))
            return float(img.std()) < std_threshold
        except Exception:
            return False

    @staticmethod
    def _response_diagnostics(
        response: requests.Response, max_preview_chars: int = 500
    ) -> str:
        """Compact response summary for logs when screenshot fetch fails."""
        content_type = response.headers.get("Content-Type", "")
        body = response.content or b""
        body_len = len(body)

        if body_len == 0:
            preview = "<empty>"
        elif (
            "application/json" in content_type
            or "text/" in content_type
            or "html" in content_type
            or "xml" in content_type
        ):
            try:
                text = response.text
            except Exception:
                text = body.decode("utf-8", errors="replace")
            # Flatten newlines so the log stays readable in one entry.
            preview = " ".join(text.split())
            if len(preview) > max_preview_chars:
                preview = preview[:max_preview_chars] + "...[truncated]"
        else:
            max_binary_bytes = max(32, min(128, max_preview_chars // 4))
            preview = body[:max_binary_bytes].hex()
            if body_len > max_binary_bytes:
                preview += "...[truncated]"

        return (
            f"Content-Type={content_type!r}, Content-Length={body_len}, "
            f"Body Preview={preview!r}"
        )

    def _get_fast_screenshot_once(
        self,
        quality: int = 70,
        timeout: Optional[Union[Tuple[float, float], float]] = None,
    ) -> Optional[bytes]:
        """Try the server's no-cursor fast screenshot endpoint once."""
        request_timeout = self.screenshot_timeout if timeout is None else timeout
        if isinstance(request_timeout, (int, float)):
            request_timeout = (request_timeout, request_timeout)
        url = f"{self.http_server}/screenshot?fast=1&quality={quality}"
        try:
            t0 = time.monotonic()
            response = self._http.get(
                url,
                timeout=request_timeout,
                headers={"Connection": "close"},
            )
            total_s = time.monotonic() - t0
            if response.status_code != 200:
                return None

            content = response.content
            if not self._is_valid_image_response(
                response.headers.get("Content-Type", ""), content
            ):
                return None
            if self._is_blank_screenshot(content):
                logger.warning("Fast screenshot returned blank")
                return None

            capture_ms = float(response.headers.get("X-Capture-Ms", 0))
            encode_ms = float(response.headers.get("X-Encode-Ms", 0))
            guest_s = (capture_ms + encode_ms) / 1000.0
            self.last_screenshot_timing = {
                "capture_s": round(capture_ms / 1000.0, 3),
                "encode_s": round(encode_ms / 1000.0, 3),
                "net_s": round(max(0, total_s - guest_s), 3),
                "total_s": round(total_s, 3),
                "size_bytes": int(response.headers.get("X-Size-Bytes", len(content))),
                "method": response.headers.get("X-Capture-Method", "unknown"),
            }
            return content
        except Exception as e:
            logger.warning(
                "Fast screenshot attempt failed for %s: %s", self.http_server, e
            )
            return None

    def get_screenshot(self) -> Optional[bytes]:
        """
        Gets a screenshot from the server. With the cursor. None -> no screenshot or unexpected error.
        """
        self.last_screenshot_timing = None
        cached_qemu_content = self._consume_recent_qemu_settle_screenshot()
        if cached_qemu_content is not None:
            return cached_qemu_content
        qemu_content = self._try_qemu_screenshot_if_requested()
        if qemu_content:
            return qemu_content
        if qemu_content == b"":
            return None

        timeout = self.screenshot_timeout
        if isinstance(timeout, (int, float)):
            timeout = (timeout, timeout)
        started_mono = time.monotonic()
        budget_exhausted = False
        for attempt_idx in range(self.retry_times):
            remaining_s = _remaining_budget_s(
                started_mono, self.screenshot_total_budget_s
            )
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            try:
                _t0 = time.monotonic()
                response = self._http.get(
                    self.http_server + "/screenshot",
                    timeout=_clip_timeout_to_budget(timeout, remaining_s),
                )
                _elapsed = time.monotonic() - _t0
                if response.status_code == 200:
                    content_type = response.headers.get("Content-Type", "")
                    content = response.content
                    if self._is_valid_image_response(content_type, content):
                        if self._is_blank_screenshot(content):
                            logger.warning(
                                "Blank screenshot detected (attempt %d/%d), "
                                "retrying in 1s...",
                                attempt_idx + 1,
                                self.retry_times,
                            )
                            if not _sleep_with_budget(
                                started_mono, self.screenshot_total_budget_s, 1.0
                            ):
                                budget_exhausted = True
                                break
                            continue
                        # Populate timing: use server headers if available,
                        # otherwise attribute entire round-trip to net_s.
                        capture_ms = float(response.headers.get("X-Capture-Ms", 0))
                        encode_ms = float(response.headers.get("X-Encode-Ms", 0))
                        guest_s = (capture_ms + encode_ms) / 1000.0
                        self.last_screenshot_timing = {
                            "capture_s": round(capture_ms / 1000.0, 3),
                            "encode_s": round(encode_ms / 1000.0, 3),
                            "net_s": round(max(0, _elapsed - guest_s), 3),
                            "total_s": round(_elapsed, 3),
                            "size_bytes": len(content),
                            "method": response.headers.get(
                                "X-Capture-Method", "legacy"
                            ),
                        }
                        logger.info("Got screenshot successfully")
                        return content
                    else:
                        logger.warning(
                            "Invalid screenshot payload (attempt %d/%d). %s",
                            attempt_idx + 1,
                            self.retry_times,
                            self._response_diagnostics(response),
                        )
                        logger.info("Retrying to get screenshot.")
                else:
                    logger.warning(
                        "Failed to get screenshot (attempt %d/%d). Status code: %d. %s",
                        attempt_idx + 1,
                        self.retry_times,
                        response.status_code,
                        self._response_diagnostics(response),
                    )
                    logger.info("Retrying to get screenshot.")
            except Exception as e:
                logger.warning(
                    "Screenshot attempt %d/%d failed for %s: %s",
                    attempt_idx + 1,
                    self.retry_times,
                    self.http_server,
                    e,
                )
                logger.info("Retrying to get screenshot.")
            if not _sleep_with_budget(
                started_mono, self.screenshot_total_budget_s, self.retry_interval
            ):
                budget_exhausted = True
                break

        if not budget_exhausted:
            remaining_s = _remaining_budget_s(
                started_mono, self.screenshot_total_budget_s
            )
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
            else:
                fast_content = self._get_fast_screenshot_once(
                    quality=70,
                    timeout=_clip_timeout_to_budget(timeout, remaining_s),
                )
                if fast_content is not None:
                    logger.info(
                        "Fast screenshot fallback succeeded after normal screenshot "
                        "attempts failed"
                    )
                    return fast_content

        # All fast retries failed. Try a slower recovery phase — the server
        # may have crashed and systemd is restarting it (RestartSec=5s), or the
        # VM host is overloaded and the guest is temporarily unresponsive.
        for recovery_idx in range(self.screenshot_recovery_attempts):
            remaining_s = _remaining_budget_s(
                started_mono, self.screenshot_total_budget_s
            )
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            # Kill any hung scrot process inside the guest.  The normal
            # (non-fast) screenshot path uses pyautogui.screenshot() which
            # spawns scrot.  When X11 is blocked (modal dialog, heavy
            # rendering), scrot hangs and the Flask screenshot handler
            # blocks.  Killing scrot unblocks the handler thread so the
            # next /screenshot request can succeed.
            try:
                self._http.post(
                    self.http_server + "/execute",
                    json={
                        "command": "import subprocess; subprocess.run(['pkill', '-9', 'scrot'], capture_output=True, timeout=2)",
                        "shell": False,
                    },
                    timeout=(2.0, 5.0),
                )
            except Exception:
                pass  # best-effort; /execute may also be slow

            logger.info(
                "Screenshot recovery attempt %d/%d (waiting %.0fs for server restart)...",
                recovery_idx + 1,
                self.screenshot_recovery_attempts,
                self.screenshot_recovery_interval,
            )
            if not _sleep_with_budget(
                started_mono,
                self.screenshot_total_budget_s,
                self.screenshot_recovery_interval,
            ):
                budget_exhausted = True
                break
            remaining_s = _remaining_budget_s(
                started_mono, self.screenshot_total_budget_s
            )
            if remaining_s is not None and remaining_s <= 0:
                budget_exhausted = True
                break
            try:
                response = self._http.get(
                    self.http_server + "/screenshot",
                    timeout=_clip_timeout_to_budget(
                        self.screenshot_recovery_timeout, remaining_s
                    ),
                )
                if response.status_code == 200:
                    content = response.content
                    content_type = response.headers.get("Content-Type", "")
                    if self._is_valid_image_response(content_type, content):
                        logger.info(
                            "Screenshot recovery succeeded on attempt %d/%d",
                            recovery_idx + 1,
                            self.screenshot_recovery_attempts,
                        )
                        return content
            except Exception as e:
                logger.debug("Recovery attempt %d failed: %s", recovery_idx + 1, e)

        if budget_exhausted:
            logger.warning(
                "Screenshot capture budget exhausted after %.1fs for %s; aborting retries.",
                self.screenshot_total_budget_s,
                self.http_server,
            )

        if self._qemu_screenshot_requested():
            qemu_content = self._try_qemu_screenshot_if_requested()
            if qemu_content:
                logger.info(
                    "QEMU screendump fallback succeeded after HTTP screenshot attempts failed"
                )
                return qemu_content
            if qemu_content == b"":
                return None
        elif qga_allowed_for_current_mode() and (
            getattr(self, "_qemu_snapshot_mgr", None) is not None
            or getattr(self, "_qemu_monitor_port", None) is not None
            or getattr(self, "_qemu_qmp_port", None) is not None
        ):
            if getattr(self, "_qemu_snapshot_mgr", None) is None:
                self._ensure_qemu_screenshot_manager()
            qemu_content = self._get_qemu_screenshot_once()
            if qemu_content is not None:
                logger.info(
                    "QEMU screendump fallback succeeded after HTTP screenshot attempts failed"
                )
                return qemu_content

        # When all retries failed: check VM reachability and log so logs show whether VM is up or down
        vm_reachable = None
        r: Optional[requests.Response] = None
        try:
            r = self._http.get(
                self.http_server + "/platform",
                timeout=(5.0, 5.0),
                headers={"Connection": "close"},
            )
            vm_reachable = (
                True  # Any response (200, 500, etc.) means server is reachable
            )
        except requests.exceptions.ConnectTimeout:
            vm_reachable = False
        except requests.exceptions.ReadTimeout:
            vm_reachable = False
        except requests.exceptions.ConnectionError:
            vm_reachable = False
        except Exception as e:
            vm_reachable = False
            logger.debug("Reachability check exception: %s", e)

        if vm_reachable is not True:
            remaining_s = _remaining_budget_s(
                started_mono, self.screenshot_total_budget_s
            )
            if (remaining_s is None or remaining_s > 0) and (
                self._restart_guest_http_for_screenshot()
            ):
                retry_timeout = _clip_timeout_to_budget(
                    self.screenshot_recovery_timeout,
                    remaining_s,
                )
                fast_content = self._get_fast_screenshot_once(
                    quality=70,
                    timeout=retry_timeout,
                )
                if fast_content is not None:
                    logger.info(
                        "Screenshot succeeded after out-of-band guest HTTP restart"
                    )
                    return fast_content
                try:
                    response = self._http.get(
                        self.http_server + "/screenshot",
                        timeout=retry_timeout,
                        headers={"Connection": "close"},
                    )
                    if response.status_code == 200 and self._is_valid_image_response(
                        response.headers.get("Content-Type", ""),
                        response.content,
                    ):
                        logger.info(
                            "Legacy screenshot succeeded after out-of-band guest HTTP restart"
                        )
                        return response.content
                except Exception as e:
                    logger.debug(
                        "Legacy screenshot retry after guest HTTP restart failed: %s",
                        e,
                    )

        if vm_reachable is True:
            final_diag = ""
            if r is not None:
                try:
                    final_diag = f" Last response: {self._response_diagnostics(r)}"
                except Exception:
                    final_diag = ""
            logger.error(
                "Failed to get screenshot after %d attempts. VM reachability: "
                "reachable (server responded to /platform; screenshot endpoint "
                "may be hung or returning errors).%s",
                self.retry_times,
                final_diag,
            )
        else:
            logger.error(
                "Failed to get screenshot after %d attempts. VM reachability: NOT reachable (connection failed or timeout). Check VM is running and port is open.",
                self.retry_times,
            )
        self.log_last_guest_memory_snapshot(
            "Screenshot capture failed; latest guest RAM snapshot"
        )
        # Host-side diagnostics at screenshot failure — helps distinguish
        # RAM vs CPU vs disk pressure when VMs become unresponsive.
        try:
            h = self._host_side_diag()
            iostat_hot = h.get("iostat_hot") or []
            top_threads = h.get("top_threads") or []
            logger.info(
                "Host diag at screenshot failure: qemu_pid=%s state=%s "
                "rss_kb=%s swap_kb=%s ctxt_vol=%s ctxt_invol=%s "
                "read_b=%s write_b=%s pgrep_note=%s "
                "iostat_hot=%s fw2=%s top_threads=%s",
                h.get("qemu_pid"),
                h.get("qemu_state"),
                h.get("qemu_vm_rss_kb"),
                h.get("qemu_vm_swap_kb"),
                h.get("qemu_ctxt_vol"),
                h.get("qemu_ctxt_invol"),
                h.get("qemu_read_bytes"),
                h.get("qemu_write_bytes"),
                h.get("pgrep_note"),
                iostat_hot or h.get("iostat_err"),
                h.get("fin_wait2", 0),
                [(t.get("comm"), t.get("u", 0) + t.get("s", 0)) for t in top_threads],
            )
            saturated = [
                d
                for d in iostat_hot
                if isinstance(d, dict) and d.get("util_pct", 0) >= 90.0
            ]
            if saturated:
                logger.warning(
                    "HOST DISK SATURATED at screenshot failure: %s",
                    ", ".join(
                        f"{d.get('dev')}={d.get('util_pct'):.1f}%" for d in saturated
                    ),
                )
        except Exception as e:
            logger.debug("Host diag at screenshot failure failed: %s", e)
        return None

    def get_screenshot_fast(self, quality: int = 70) -> Optional[bytes]:
        """Fast screenshot: JPEG, no cursor, no disk I/O on the guest.

        ~3-5x faster than get_screenshot() (skips cursor overlay, PNG encode,
        and disk write).  Intended for rollout judge screenshots where lossless
        quality is unnecessary.  Falls back to normal get_screenshot() if the
        guest server doesn't support ?fast=1 (returns non-JPEG).

        After a successful call, ``self.last_screenshot_timing`` is populated
        with a dict of sub-phase timings (seconds):
          capture_s, encode_s, net_s, total_s, size_bytes, method
        """
        self.last_screenshot_timing = None
        cached_qemu_content = self._consume_recent_qemu_settle_screenshot()
        if cached_qemu_content is not None:
            return cached_qemu_content
        if qga_allowed_for_current_mode() and self._env_flag(
            "OSWORLD_QEMU_SETTLE_SCREENSHOT_FIRST", False
        ):
            qemu_content = self._get_qemu_screenshot_once()
        else:
            qemu_content = self._try_qemu_screenshot_if_requested()
        if qemu_content:
            return qemu_content
        if qemu_content == b"" or (
            self._env_flag("OSWORLD_QEMU_SETTLE_SCREENSHOT_FIRST", False)
            and self._qemu_screenshot_strict_active()
            and not self._qemu_screenshot_http_fallback_enabled()
        ):
            return None
        content = self._get_fast_screenshot_once(quality=quality)
        if content is not None:
            return content
        logger.warning("Fast screenshot failed; falling back to normal screenshot")
        return self.get_screenshot()

    def check_vm_connection(
        self,
        timeout: float = 60.0,
        retries: int = 3,
        backoff: float = 10.0,
    ) -> None:
        """Quick connectivity check to the VM's screenshot server.

        Retries up to *retries* times with *backoff* seconds between attempts
        so transient hangs (e.g. heavy setup just finished) don't kill the task.

        Raises ``ConnectionError`` with a message that includes the VM host
        if the server is not reachable after all attempts, so callers get a
        fast, actionable failure instead of waiting through all screenshot
        retries.
        """
        if qga_allowed_for_current_mode() and (
            self._env_flag("OSWORLD_CPLUS_HOST_HEALTH_FIRST", False)
            or self._env_flag("OSWORLD_QGA_HOT_PATH", False)
        ):
            self._ensure_qemu_screenshot_manager()
            mgr = getattr(self, "_qemu_snapshot_mgr", None)
            qga = getattr(self, "_qga_client", None)
            if mgr is not None:
                try:
                    status = mgr.info_status()
                    if "paused" in str(status):
                        logger.warning(
                            "VM connection check: QMP reports paused (%s), issuing cont",
                            str(status).strip(),
                        )
                        mgr.cont_vm()
                        time.sleep(0.2)
                        status = mgr.info_status()
                    if "running" not in str(status):
                        raise ConnectionError(f"QMP status is not running: {status}")
                    if qga is None and self._env_flag("OSWORLD_QGA_STRICT", False):
                        raise ConnectionError(
                            "QGA strict mode is enabled but no QGA client is wired"
                        )
                    if qga is not None:
                        qga.ping(timeout=2.0)
                    if self._qemu_screenshot_requested():
                        content = self._get_qemu_screenshot_once()
                        if content is None:
                            raise ConnectionError(
                                "QEMU screendump did not return a valid screenshot"
                            )
                    logger.info(
                        "VM connection check passed via QMP%s%s",
                        " + QGA" if qga is not None else "",
                        " + QEMU screendump"
                        if self._qemu_screenshot_requested()
                        else "",
                    )
                    return
                except Exception as e:
                    logger.warning("VM connection check via QMP/QGA failed: %s", e)
                    if (
                        self._env_flag("OSWORLD_QGA_STRICT", False)
                        or self._qemu_screenshot_strict_active()
                    ):
                        raise ConnectionError(
                            f"VM connection check failed via QMP/QGA in strict mode: {e}"
                        ) from e

        last_err: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            try:
                r = self._http.get(
                    self.http_server + "/screenshot",
                    timeout=(timeout, timeout),
                )
                logger.info(
                    "VM connection check passed: %s responded with status %d (attempt %d/%d)",
                    self.http_server,
                    r.status_code,
                    attempt,
                    retries,
                )
                return
            except requests.exceptions.ConnectTimeout as e:
                last_err = e
                logger.warning(
                    "VM connection check: connect timeout after %.0fs to %s "
                    "(attempt %d/%d)",
                    timeout,
                    self.http_server,
                    attempt,
                    retries,
                )
            except requests.exceptions.ReadTimeout as e:
                last_err = e
                logger.warning(
                    "VM connection check: read timeout after %.0fs to %s "
                    "(attempt %d/%d)",
                    timeout,
                    self.http_server,
                    attempt,
                    retries,
                )
            except requests.exceptions.ConnectionError as e:
                last_err = e
                logger.warning(
                    "VM connection check: connection error to %s (attempt %d/%d): %s",
                    self.http_server,
                    attempt,
                    retries,
                    e,
                )
            except Exception as e:
                last_err = e
                logger.warning(
                    "VM connection check: unexpected error to %s (attempt %d/%d): %s",
                    self.http_server,
                    attempt,
                    retries,
                    e,
                )

            if attempt < retries:
                logger.info(
                    "Retrying VM connection check in %.0fs …",
                    backoff,
                )
                time.sleep(backoff)

        # All attempts exhausted — raise with context from the last error
        if isinstance(last_err, requests.exceptions.ConnectTimeout):
            raise ConnectionError(
                f"VM connection check failed after {retries} attempts: "
                f"connect timeout after {timeout}s to {self.http_server}. "
                f"Is the VM running and the port open?"
            )
        elif isinstance(last_err, requests.exceptions.ReadTimeout):
            raise ConnectionError(
                f"VM connection check failed after {retries} attempts: "
                f"read timeout after {timeout}s to {self.http_server}. "
                f"The server may be overloaded or hung."
            )
        elif isinstance(last_err, requests.exceptions.ConnectionError):
            raise ConnectionError(
                f"VM connection check failed after {retries} attempts: "
                f"cannot connect to {self.http_server}. "
                f"Check that the VM is running and the network/firewall "
                f"allows the port. Detail: {last_err}"
            )
        else:
            raise ConnectionError(
                f"VM connection check failed after {retries} attempts: "
                f"unexpected error connecting to {self.http_server}: "
                f"{last_err}"
            )
