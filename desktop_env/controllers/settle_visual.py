"""Visual stability helpers for adaptive post-action settle."""

from __future__ import annotations

import os
import time
from io import BytesIO
from typing import Callable, Optional

_DHASH_GRID_W = int(os.environ.get("GT_SETTLE_DHASH_W", "16"))
_DHASH_GRID_H = int(os.environ.get("GT_SETTLE_DHASH_H", "16"))

# Full-resolution pixel-diff threshold for the stability-exit anti-spinner
# check: when dhash says stable, if >= this fraction of pixels changed by
# more than GT_SETTLE_PIXEL_DIFF_INTENSITY between the last two frames, reset
# the stability counter.
_PIXEL_DIFF_SIG_RATIO = float(os.environ.get("GT_SETTLE_PIXEL_DIFF_SIG_RATIO", "2e-5"))
_PIXEL_DIFF_INTENSITY = int(os.environ.get("GT_SETTLE_PIXEL_DIFF_INTENSITY", "8"))


def _significant_pixel_change(a: Optional[bytes], b: Optional[bytes]) -> bool:
    """True when enough pixels changed by a meaningful amount."""
    if a is None or b is None or _PIXEL_DIFF_SIG_RATIO <= 0:
        return False
    try:
        from PIL import Image
        import numpy as np

        ia = np.asarray(Image.open(BytesIO(a)).convert("L"), dtype=np.int16)
        ib = np.asarray(Image.open(BytesIO(b)).convert("L"), dtype=np.int16)
        if ia.shape != ib.shape:
            return False
        sig = float((np.abs(ia - ib) > _PIXEL_DIFF_INTENSITY).mean())
        return sig > _PIXEL_DIFF_SIG_RATIO
    except Exception:
        return False


def _compute_dhash(data: bytes) -> Optional[int]:
    """Compute dhash once (no re-decode). None on error."""
    try:
        from PIL import Image

        w, h = _DHASH_GRID_W, _DHASH_GRID_H
        img = Image.open(BytesIO(data)).convert("L").resize((w + 1, h), Image.BILINEAR)
        px = img.load()
        out = 0
        for y in range(h):
            for x in range(w):
                if px[x, y] > px[x + 1, y]:
                    out |= 1 << (y * w + x)
        return out
    except Exception:
        return None


def _looks_like_gimp_checkerboard(data: bytes) -> bool:
    """Detect a large neutral, periodic GIMP transparency grid.

    A stalled File -> Open has normal GIMP chrome, title, and layer metadata,
    but the central canvas remains the high-frequency gray checkerboard.  The
    edge-density check distinguishes that grid from GIMP's blank gray logo.
    """
    try:
        from PIL import Image
        import numpy as np

        image = np.asarray(Image.open(BytesIO(data)).convert("RGB"), dtype=np.int16)
        height, width = image.shape[:2]
        if width < 640 or height < 360:
            return False
        roi = image[
            int(height * 0.25) : int(height * 0.85),
            int(width * 0.35) : int(width * 0.68),
        ]
        # A genuinely transparent image has a neutral checker thumbnail in the
        # Layers dock too.  In the observed stalls the layer thumbnail already
        # contains decoded image content while the central canvas is still a
        # checkerboard.  The display-tab thumbnail may also have decoded by
        # then, so comparing the two thumbnail means misses that later phase.
        layer_thumb = image[
            int(height * 0.509) : int(height * 0.558),
            int(width * 0.935) : int(width * 0.960),
        ]
        if layer_thumb.size == 0:
            return False
        layer_spread = layer_thumb.max(axis=2) - layer_thumb.min(axis=2)
        layer_has_decoded_content = bool(float((layer_spread > 12).mean()) > 0.10)
        spread = roi.max(axis=2) - roi.min(axis=2)
        gray = roi.mean(axis=2)
        dx = np.abs(gray[:, 1:] - gray[:, :-1])
        dy = np.abs(gray[1:, :] - gray[:-1, :])
        return bool(
            float((spread > 12).mean()) < 0.30
            and layer_has_decoded_content
            and float(gray.std()) > 15.0
            and float(((gray > 60) & (gray < 200)).mean()) > 0.70
            and float((dx > 12).mean()) > 0.08
            and float((dy > 12).mean()) > 0.08
        )
    except Exception:
        return False


def _fast_settle_screenshot(
    controller, quality: int = 40, timeout: Optional[float] = None
) -> Optional[bytes]:
    """Cheapest screenshot for settle polling: JPEG via mss, low quality."""
    if controller is None:
        return None

    qemu_settle_first = False
    try:
        qemu_settle_first = bool(
            getattr(controller, "_qemu_screenshot_requested", lambda: False)()
            or os.environ.get("OSWORLD_QEMU_SETTLE_SCREENSHOT_FIRST", "")
            .strip()
            .lower()
            in {"1", "true", "yes", "on", "y"}
        )
    except Exception:
        qemu_settle_first = False
    if qemu_settle_first:
        try:
            _qemu_once = getattr(controller, "_get_qemu_screenshot_once", None)
            if callable(_qemu_once):
                content = _qemu_once()
                if content is not None:
                    try:
                        setattr(controller, "_last_qemu_settle_screenshot", content)
                        setattr(
                            controller,
                            "_last_qemu_settle_screenshot_monotonic",
                            time.monotonic(),
                        )
                    except Exception:
                        pass
                    return content
            _strict = getattr(controller, "_qemu_screenshot_strict_active", None)
            if callable(_strict) and _strict():
                return None
        except Exception:
            _strict = getattr(controller, "_qemu_screenshot_strict_active", None)
            if callable(_strict) and _strict():
                return None

    if timeout is not None and timeout > 0:
        _http_server = getattr(controller, "http_server", None)
        if _http_server:
            try:
                url = f"{_http_server}/screenshot?fast=1&quality={quality}"
                http = getattr(controller, "_http", None)
                if http is not None and hasattr(http, "get"):
                    resp = http.get(
                        url,
                        timeout=timeout,
                        headers={"Connection": "close"},
                    )
                else:
                    import requests as _req

                    resp = _req.get(
                        url,
                        timeout=timeout,
                        headers={"Connection": "close"},
                    )
                if resp.status_code == 200 and len(resp.content) > 100:
                    return resp.content
            except Exception:
                pass
            return None

    _fast = getattr(controller, "get_screenshot_fast", None)
    try:
        if _fast:
            return _fast(quality=quality)
        _rollout = getattr(controller, "get_screenshot_rollout", None)
        if _rollout:
            return _rollout()
        return controller.get_screenshot()
    except Exception:
        return None


def run_dhash_stability_loop(
    controller,
    *,
    budget_s: float,
    min_s: float,
    interval: float,
    stable_polls: int,
    settle_screenshot_timeout_s: Optional[float],
    loading_check: Optional[Callable[[], bool]] = None,
    debug_call_dir: Optional[str] = None,
    allow_cdp_budget_extend: bool = False,
    cdp_extended_cap_s: Optional[float] = None,
    budget_extend_check: Optional[Callable[[], bool]] = None,
    stable_frame_recovery: Optional[Callable[[bytes, float], bool]] = None,
    stable_frame_blocker: Optional[Callable[[bytes], bool]] = None,
    recovery_extended_cap_s: Optional[float] = None,
) -> int:
    """Poll screenshots until consecutive dhashes match or budget expires."""
    checks = 0
    phase_t0 = time.time()
    prev_hash: Optional[int] = None
    prev_ss: Optional[bytes] = None
    required_matches = max(1, int(stable_polls) - 1)
    consecutive_matches = 0
    first_iter = True
    cdp_debug = os.environ.get("GT_BROWSER_LOADING_DEBUG", "0") == "1"
    original_budget_s = budget_s
    budget_extended = False
    recovery_attempted = False

    while (time.time() - phase_t0) < budget_s:
        sleep_dur = min_s if first_iter else interval
        first_iter = False
        remaining = budget_s - (time.time() - phase_t0)
        if remaining > 0:
            time.sleep(min(sleep_dur, remaining))

        # The near-cap extension and stable-frame exit can both need the
        # readiness result. Sample it at most once for this screenshot so two
        # READY confirmations cannot be consumed by one visual poll.
        loading_sampled = False
        loading_verdict = False

        def _loading_for_this_frame() -> bool:
            nonlocal loading_sampled, loading_verdict
            if loading_sampled or loading_check is None:
                return loading_verdict
            loading_sampled = True
            try:
                loading_verdict = bool(loading_check())
            except Exception:
                loading_verdict = False
            return loading_verdict

        ss = _fast_settle_screenshot(
            controller,
            timeout=settle_screenshot_timeout_s,
        )
        checks += 1

        if cdp_debug and loading_check is not None:
            cdp_says_loading = _loading_for_this_frame()
            import logging as _lg

            _lg.getLogger("desktopenv.experiment").info(
                "DHASH-LOOP t=%.2fs: loading/readiness=%s",
                time.time() - phase_t0,
                cdp_says_loading,
            )
        if ss is None:
            continue
        cur_hash = _compute_dhash(ss)
        if cur_hash is None:
            continue
        if debug_call_dir:
            try:
                with open(
                    os.path.join(
                        debug_call_dir,
                        f"t{time.time() - phase_t0:.2f}s_{cur_hash:08x}.jpg",
                    ),
                    "wb",
                ) as fh:
                    fh.write(ss)
            except Exception:
                pass

        # A known-incomplete frame should trigger recovery as soon as it is
        # visible, not only after it has already consumed the full stability
        # window.  This leaves enough time for a bounded repaint command and a
        # complete baseline + stable-polls verification sequence afterwards.
        blocked = False
        if stable_frame_blocker is not None and (time.time() - phase_t0) >= min_s:
            try:
                blocked = bool(stable_frame_blocker(ss))
            except Exception:
                blocked = False
        if blocked:
            elapsed_s = time.time() - phase_t0
            recovery_cap_s = max(
                budget_s,
                float(recovery_extended_cap_s or budget_s),
            )
            remaining_s = recovery_cap_s - elapsed_s
            reserve_s = max(
                float(interval) * max(2, int(stable_polls)) + 0.25,
                0.75,
            )
            minimum_recovery_budget_s = 1.5
            recovered = False
            if (
                stable_frame_recovery is not None
                and not recovery_attempted
                and remaining_s >= reserve_s + minimum_recovery_budget_s
            ):
                recovery_attempted = True
                callback_budget_s = min(1.8, remaining_s - reserve_s)
                try:
                    recovered = bool(stable_frame_recovery(ss, callback_budget_s))
                except Exception:
                    recovered = False
            if recovered:
                # Extend only enough to verify a complete stable post-repaint
                # sequence, and never beyond adaptive_settle's hard cap.
                budget_s = max(
                    budget_s,
                    min(
                        recovery_cap_s,
                        (time.time() - phase_t0) + reserve_s,
                    ),
                )

            # Never accept the known-incomplete checkerboard.  A naturally
            # completed or recovered canvas must itself pass normal stability.
            consecutive_matches = 0
            prev_hash = None
            prev_ss = None
            continue

        # Extend before evaluating the stable-frame exit.  A static loading
        # frame takes the loading_check ``continue`` path below, so putting
        # this only at the end of the loop would leave it stuck at the normal
        # visual budget instead of the caller-provided hard cap.
        elapsed = time.time() - phase_t0
        if (
            allow_cdp_budget_extend
            and not budget_extended
            and budget_s - elapsed < 0.6
            and (budget_extend_check is not None or loading_check is not None)
            and cdp_extended_cap_s is not None
            and cdp_extended_cap_s > budget_s
        ):
            try:
                should_extend = _loading_for_this_frame()
                if not should_extend and budget_extend_check is not None:
                    should_extend = bool(budget_extend_check())
                if should_extend:
                    budget_s = cdp_extended_cap_s
                    budget_extended = True
                    if cdp_debug:
                        import logging as _lg

                        _lg.getLogger("desktopenv.experiment").info(
                            "DHASH-LOOP t=%.2fs: loading/readiness at cap - "
                            "extending budget %.1fs -> %.1fs",
                            elapsed,
                            original_budget_s,
                            budget_s,
                        )
            except Exception:
                pass

        if prev_hash is not None and cur_hash == prev_hash:
            consecutive_matches += 1
            if (
                consecutive_matches >= required_matches
                and (time.time() - phase_t0) >= min_s
            ):
                if _significant_pixel_change(prev_ss, ss):
                    consecutive_matches = 0
                    prev_ss = ss
                    prev_hash = cur_hash
                    continue
                if loading_check is not None:
                    if _loading_for_this_frame():
                        consecutive_matches = 0
                        continue
                break
        else:
            consecutive_matches = 0

        prev_hash = cur_hash
        prev_ss = ss

    return checks
