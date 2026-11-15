"""Screenshot comparison and State 0/State 1 validation for GT-rollout."""

from __future__ import annotations

import hashlib
import logging
import os
import time
from typing import Dict, List, Optional, Sequence, Tuple

from mm_agents.gta1.gt_rollout.io_utils import save_rollout_screenshot

logger = logging.getLogger("desktopenv.agent")

_FALSE_ENV_VALUES = {"0", "false", "no", "off"}


def loadvm_state0_assertions_enabled() -> bool:
    """Whether GT-rollout should assert that every loadvm restores State 0."""
    return (
        os.environ.get("GT_ROLLOUT_ASSERT_LOADVM_STATE0", "1").strip().lower()
        not in _FALSE_ENV_VALUES
    )


_STATE0_STRICT_DHASH_TOLERANCE = int(
    os.environ.get("GT_STATE0_STRICT_DHASH_TOLERANCE", "6")
)
_STATE0_MEAN_DIFF_TOLERANCE = float(
    os.environ.get("GT_STATE0_MEAN_DIFF_TOLERANCE", "2.0")
)
_STATE0_CHANGED_PIXEL_RATIO_TOLERANCE = float(
    os.environ.get("GT_STATE0_CHANGED_PIXEL_RATIO_TOLERANCE", "0.005")
)

_VLC_RECT_TOLERANCE_PX = int(os.environ.get("GT_STATE1_VLC_RECT_TOL_PX", "8"))

_STATE1_DHASH_TOLERANCE = int(os.environ.get("GT_STATE1_DHASH_TOLERANCE", "10"))
_STATE1_MEAN_DIFF_TOLERANCE = float(
    os.environ.get("GT_STATE1_MEAN_DIFF_TOLERANCE", "5.0")
)
_STATE1_CHANGED_PIXEL_RATIO_TOLERANCE = float(
    os.environ.get("GT_STATE1_CHANGED_PIXEL_RATIO_TOLERANCE", "0.02")
)
# Sleep this many seconds and re-capture the live main-VM screenshot once
# after a first-pass mismatch against the rollout VM, then re-compare. Covers
# async-render false positives where the rollout's post-action settle caught a
# mid-paint frame and the live VM's STATE1 snapshot landed at another
# mid-paint frame.
# Set to 0 to disable the recheck.
_STATE1_RECHECK_SECONDS = float(os.environ.get("GT_STATE1_RECHECK_SECONDS", "10.0"))


def _state1_recheck_seconds() -> float:
    """Read recheck delay dynamically so reload(execute) compatibility remains."""
    return float(
        os.environ.get("GT_STATE1_RECHECK_SECONDS", str(_STATE1_RECHECK_SECONDS))
    )


class GTState0MismatchError(AssertionError):
    """State-0 mismatch with screenshot metadata for monitor rendering."""

    def __init__(
        self,
        message: str,
        *,
        context: str,
        action_idx: int,
        obs_hash: str,
        live_hash: str,
        obs_capture_file: Optional[str] = None,
        live_capture_file: Optional[str] = None,
        live_capture_label: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.gt_state0_mismatch_context = context
        self.gt_state0_mismatch_candidate_idx = action_idx
        self.gt_state0_mismatch_obs_hash = obs_hash
        self.gt_state0_mismatch_live_hash = live_hash
        self.gt_state0_mismatch_obs_capture_file = obs_capture_file
        self.gt_state0_mismatch_live_capture_file = live_capture_file
        self.gt_state0_mismatch_live_capture_label = live_capture_label


class GTState1MismatchError(AssertionError):
    """State-1 mismatch: live next-step obs diverged from rollout screenshot."""

    def __init__(
        self,
        message: str,
        *,
        selected_idx: int,
        rollout_hash: str,
        live_hash: str,
        recheck_s: float = 0.0,
        rollout_capture_file: Optional[str] = None,
        live_capture_file: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.gt_state1_mismatch_selected_idx = selected_idx
        self.gt_state1_mismatch_rollout_hash = rollout_hash
        self.gt_state1_mismatch_live_hash = live_hash
        self.gt_state1_mismatch_recheck_s = recheck_s
        self.gt_state1_mismatch_rollout_capture_file = rollout_capture_file
        self.gt_state1_mismatch_live_capture_file = live_capture_file


def _md5_short(data: Optional[bytes]) -> str:
    """Return short MD5 hex of bytes, or 'None'."""
    if not data:
        return "None"
    return hashlib.md5(data).hexdigest()[:8]


def _perceptual_distance(img_a: bytes, img_b: bytes) -> Optional[int]:
    """Return 64-bit dhash Hamming distance, or None on error."""
    try:
        from io import BytesIO

        from PIL import Image

        def _dhash(data: bytes) -> int:
            img = Image.open(BytesIO(data)).convert("L").resize((9, 8), Image.BILINEAR)
            px = img.load()
            h = 0
            for y in range(8):
                for x in range(8):
                    if px[x, y] > px[x + 1, y]:
                        h |= 1 << (y * 8 + x)
            return h

        return bin(_dhash(img_a) ^ _dhash(img_b)).count("1")
    except Exception:
        return None


def _vlc_rects_compatible(a: Optional[Dict], b: Optional[Dict]) -> bool:
    """Whether two VLC video rects are close enough to use one mask rect."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    if bool(a.get("fullscreen")) or bool(b.get("fullscreen")):
        return True
    for key in ("x", "y", "width", "height"):
        va, vb = a.get(key), b.get(key)
        if va is None or vb is None:
            return False
        if abs(int(va) - int(vb)) > _VLC_RECT_TOLERANCE_PX:
            return False
    return True


def _unified_mask_rect(a: Dict, b: Dict) -> Dict[str, int]:
    """Return the rect to mask in both images."""
    area_a = int(a.get("width", 0)) * int(a.get("height", 0))
    area_b = int(b.get("width", 0)) * int(b.get("height", 0))
    return a if area_a >= area_b else b


def _mask_video_region(img_bytes: bytes, rect: Dict[str, int]) -> bytes:
    """Black-fill a rectangle in the image and return re-encoded PNG bytes."""
    from io import BytesIO

    from PIL import Image, ImageDraw

    img = Image.open(BytesIO(img_bytes)).convert("RGB")
    x, y = int(rect["x"]), int(rect["y"])
    w, h = int(rect["width"]), int(rect["height"])
    ImageDraw.Draw(img).rectangle([x, y, x + w, y + h], fill=(0, 0, 0))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _image_diff_stats(
    img_a: bytes, img_b: bytes
) -> Tuple[Optional[float], Optional[float]]:
    """Return (mean_diff, changed_ratio) on normalized grayscale thumbnails."""
    try:
        from io import BytesIO

        from PIL import Image, ImageChops, ImageStat

        size = (320, 180)
        a = Image.open(BytesIO(img_a)).convert("L").resize(size, Image.BILINEAR)
        b = Image.open(BytesIO(img_b)).convert("L").resize(size, Image.BILINEAR)
        diff = ImageChops.difference(a, b)
        mean_diff = float(ImageStat.Stat(diff).mean[0])
        pixels = list(diff.getdata())
        changed_ratio = sum(1 for px in pixels if px > 12) / float(len(pixels))
        return mean_diff, changed_ratio
    except Exception:
        return None, None


def _capture_current_screenshot(agent, obs: Optional[Dict] = None) -> Optional[bytes]:
    """Best-effort screenshot capture from the rollout VM's current state."""
    if agent._controller is not None:
        try:
            _rollout_ss = getattr(agent._controller, "get_screenshot_rollout", None)
            screenshot = (
                _rollout_ss() if _rollout_ss else agent._controller.get_screenshot()
            )
            if screenshot:
                return screenshot
        except Exception as e:
            logger.warning("GT-Rollout: failed to capture current screenshot: %s", e)
    if isinstance(obs, dict):
        screenshot = obs.get("screenshot")
        if screenshot:
            return screenshot
    return None


def _state0_mismatch_live_label(context: str) -> str:
    """Return the label shown in monitor for the live mismatch screenshot."""
    if context == "pre-action":
        return "Pre-action after loadvm"
    if context == "post-loadvm":
        return "Post-loadvm"
    if context.startswith("loadvm-candidate-"):
        return "Candidate State 0 after loadvm"
    if context == "post-rollout-live-vs-candidate":
        return "Post-rollout live VM after loadvm"
    return "Live VM"


def _persist_state0_mismatch_screenshots(
    agent,
    *,
    action_idx: int,
    context: str,
    obs_screenshot: Optional[bytes],
    live_screenshot: Optional[bytes],
) -> Tuple[Optional[str], Optional[str]]:
    """Save mismatch screenshots under the task result dir for monitor display."""
    if not agent or not getattr(agent, "_output_dir", None):
        return None, None

    step_num = getattr(agent, "current_step", 0)
    context_slug = (context or "unknown").strip().lower().replace("-", "_")
    obs_capture_file = save_rollout_screenshot(
        agent,
        step_num,
        action_idx,
        obs_screenshot,
        suffix=f"state0_mismatch_{context_slug}_obs_capture",
    )
    live_suffix = (
        "state0_mismatch_pre_action_after_loadvm"
        if context == "pre-action"
        else f"state0_mismatch_{context_slug}_live"
    )
    live_capture_file = save_rollout_screenshot(
        agent,
        step_num,
        action_idx,
        live_screenshot,
        suffix=live_suffix,
    )
    return obs_capture_file, live_capture_file


def _record_state0_mismatch_fields(agent, fields: Dict[str, object]) -> None:
    recorder = getattr(agent, "_record_state0_mismatch_fields", None)
    if not callable(recorder):
        return
    try:
        recorder(dict(fields))
    except Exception as e:
        logger.warning("GT-Rollout: failed to record STATE0 mismatch fields: %s", e)


def _assert_state0_matches_obs(
    agent,
    live_screenshot: Optional[bytes],
    obs: Optional[Dict],
    action_idx: int,
    context: str = "",
    strict: bool = True,
) -> Optional[Dict[str, object]]:
    """Check if the live VM screenshot diverges from the policy observation."""
    if obs is None or not isinstance(obs, dict):
        return None
    obs_screenshot = obs.get("screenshot")
    if not obs_screenshot or not live_screenshot:
        return None
    live_hash = _md5_short(live_screenshot)
    obs_hash = _md5_short(obs_screenshot)
    if live_hash != obs_hash:
        distance = _perceptual_distance(live_screenshot, obs_screenshot)
        mean_diff, changed_ratio = _image_diff_stats(live_screenshot, obs_screenshot)
        stats = []
        stats.append(
            f"dhash_distance={distance}" if distance is not None else "dhash=N/A"
        )
        stats.append(
            f"mean_diff={mean_diff:.2f}" if mean_diff is not None else "mean_diff=N/A"
        )
        stats.append(
            f"changed_ratio={changed_ratio:.4f}"
            if changed_ratio is not None
            else "changed_ratio=N/A"
        )
        distance_str = ", ".join(stats)
        near_match = (
            distance is not None and distance <= _STATE0_STRICT_DHASH_TOLERANCE
        ) or (
            mean_diff is not None
            and changed_ratio is not None
            and mean_diff <= _STATE0_MEAN_DIFF_TOLERANCE
            and changed_ratio <= _STATE0_CHANGED_PIXEL_RATIO_TOLERANCE
        )
        if near_match:
            logger.info(
                "GT-Rollout: STATE0 near-match %s candidate %d - "
                "live VM hash=%s vs obs hash=%s, %s "
                "(dhash<=%d or mean_diff<=%.2f & changed_ratio<=%.4f, continuing)",
                f"({context})" if context else "",
                action_idx,
                live_hash,
                obs_hash,
                distance_str,
                _STATE0_STRICT_DHASH_TOLERANCE,
                _STATE0_MEAN_DIFF_TOLERANCE,
                _STATE0_CHANGED_PIXEL_RATIO_TOLERANCE,
            )
            return None
        msg = (
            f"GT-Rollout: STATE0 MISMATCH {f'({context}) ' if context else ''}"
            f"candidate {action_idx} - "
            f"live VM hash={live_hash} vs obs hash={obs_hash}, {distance_str}. "
            f"The VM state drifted between obs capture and savevm/loadvm."
        )
        obs_capture_file, live_capture_file = _persist_state0_mismatch_screenshots(
            agent,
            action_idx=action_idx,
            context=context,
            obs_screenshot=obs_screenshot,
            live_screenshot=live_screenshot,
        )
        fields: Dict[str, object] = {
            "gt_state0_mismatch_message": msg,
            "gt_state0_mismatch_context": context,
            "gt_state0_mismatch_candidate_idx": action_idx,
            "gt_state0_mismatch_obs_hash": obs_hash,
            "gt_state0_mismatch_live_hash": live_hash,
            "gt_state0_mismatch_live_capture_label": _state0_mismatch_live_label(
                context
            ),
        }
        if obs_capture_file:
            fields["gt_state0_mismatch_obs_capture_file"] = obs_capture_file
        if live_capture_file:
            fields["gt_state0_mismatch_live_capture_file"] = live_capture_file
        suffix = (
            " (open-tabs task, continuing; recorded for monitor MISMATCH)"
            if not strict
            else " (continuing; recorded for monitor MISMATCH)"
        )
        logger.warning("%s%s", msg, suffix)
        _record_state0_mismatch_fields(agent, fields)
        return fields
    return None


def assert_loadvm_state0_screenshots_consistent(
    agent,
    state0_screenshots: Sequence[Optional[bytes]],
    *,
    live_screenshot: Optional[bytes] = None,
    strict: bool = True,
    check_candidates: bool = True,
) -> List[Dict[str, object]]:
    """Record any loadvm State0 screenshot mismatches against one baseline."""
    if not loadvm_state0_assertions_enabled():
        return []

    baseline_idx = None
    baseline_screenshot = None
    for idx, screenshot in enumerate(state0_screenshots or []):
        if screenshot:
            baseline_idx = idx
            baseline_screenshot = screenshot
            break
    if baseline_screenshot is None or baseline_idx is None:
        return []

    mismatches: List[Dict[str, object]] = []
    baseline_obs = {"screenshot": baseline_screenshot}
    if check_candidates:
        for idx, screenshot in enumerate(state0_screenshots or []):
            if idx == baseline_idx or not screenshot:
                continue
            mismatch = _assert_state0_matches_obs(
                agent,
                screenshot,
                baseline_obs,
                idx,
                context=f"loadvm-candidate-{idx}-vs-candidate-{baseline_idx}",
                strict=strict,
            )
            if mismatch:
                mismatches.append(mismatch)

    if live_screenshot:
        mismatch = _assert_state0_matches_obs(
            agent,
            live_screenshot,
            baseline_obs,
            baseline_idx,
            context="post-rollout-live-vs-candidate",
            strict=strict,
        )
        if mismatch:
            mismatches.append(mismatch)
    return mismatches


def _state1_compare(
    live_screenshot: bytes,
    expected_screenshot: bytes,
) -> Tuple[bool, str, Optional[int], Optional[float], Optional[float]]:
    """Compute dhash + pixel-diff stats and whether they fall within tolerance."""
    distance = _perceptual_distance(live_screenshot, expected_screenshot)
    mean_diff, changed_ratio = _image_diff_stats(live_screenshot, expected_screenshot)
    stats = []
    stats.append(f"dhash_distance={distance}" if distance is not None else "dhash=N/A")
    stats.append(
        f"mean_diff={mean_diff:.2f}" if mean_diff is not None else "mean_diff=N/A"
    )
    stats.append(
        f"changed_ratio={changed_ratio:.4f}"
        if changed_ratio is not None
        else "changed_ratio=N/A"
    )
    near_match = (distance is not None and distance <= _STATE1_DHASH_TOLERANCE) or (
        mean_diff is not None
        and changed_ratio is not None
        and mean_diff <= _STATE1_MEAN_DIFF_TOLERANCE
        and changed_ratio <= _STATE1_CHANGED_PIXEL_RATIO_TOLERANCE
    )
    return near_match, ", ".join(stats), distance, mean_diff, changed_ratio


def assert_state1_matches_expected(
    agent,
    live_screenshot: Optional[bytes],
    expected_screenshot: Optional[bytes],
    selected_idx: int,
) -> Optional[Dict[str, object]]:
    """Check that the next-step obs matches the winning rollout screenshot.

    Returns monitor metadata for mismatches. STATE1 drift is diagnostic now:
    log it, persist comparison screenshots, and let the task continue.
    """
    if not live_screenshot or not expected_screenshot:
        return None

    live_hash = _md5_short(live_screenshot)
    rollout_hash = _md5_short(expected_screenshot)
    if live_hash == rollout_hash:
        return None

    controller = getattr(agent, "_controller", None)
    if os.environ.get("GT_STATE1_SKIP_FOR_VLC", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    ):
        try:
            _active_name = (
                controller.get_active_window_name() if controller is not None else None
            )
        except Exception:
            _active_name = None
        if _active_name and "vlc" in _active_name.lower():
            logger.info(
                "GT-Rollout: STATE1 skipped (VLC active window %r) - video "
                "playback drift makes dhash comparison unreliable; trusting "
                "the action",
                _active_name,
            )
            return None

    rollout_rect = getattr(agent, "_expected_next_vlc_rect", None)
    live_rect = None
    if rollout_rect is not None and controller is not None:
        try:
            live_rect = controller.get_vlc_video_rect()
        except Exception:
            live_rect = None

    vlc_mask_rect: Optional[Dict[str, int]] = None
    if _vlc_rects_compatible(rollout_rect, live_rect):
        vlc_mask_rect = _unified_mask_rect(rollout_rect, live_rect)
        live_screenshot = _mask_video_region(live_screenshot, vlc_mask_rect)
        expected_screenshot = _mask_video_region(expected_screenshot, vlc_mask_rect)
        logger.info(
            "GT-Rollout: STATE1 VLC video mask applied "
            "(rect=%sx%s @ (%s,%s), rollout_fs=%s, live_fs=%s)",
            vlc_mask_rect.get("width"),
            vlc_mask_rect.get("height"),
            vlc_mask_rect.get("x"),
            vlc_mask_rect.get("y"),
            rollout_rect.get("fullscreen"),
            live_rect.get("fullscreen"),
        )

    near_match, distance_str, _d, _m, _r = _state1_compare(
        live_screenshot, expected_screenshot
    )
    if near_match:
        logger.info(
            "GT-Rollout: STATE1 near-match candidate %d - "
            "live hash=%s vs rollout hash=%s, %s (within tolerance, continuing)",
            selected_idx,
            live_hash,
            rollout_hash,
            distance_str,
        )
        return None

    recheck_seconds = _state1_recheck_seconds()
    recheck_s_used = 0.0
    if (
        recheck_seconds > 0
        and controller is not None
        and hasattr(controller, "get_screenshot")
    ):
        logger.warning(
            "GT-Rollout: STATE1 first-pass mismatch candidate %d - %s. "
            "Sleeping %.2fs and re-capturing live screenshot before continuing.",
            selected_idx,
            distance_str,
            recheck_seconds,
        )
        time.sleep(recheck_seconds)
        recheck_s_used = recheck_seconds
        try:
            recaptured = controller.get_screenshot()
        except Exception as exc:
            logger.warning(
                "GT-Rollout: STATE1 recheck screenshot failed (%s); "
                "falling back to first-pass result.",
                exc,
            )
            recaptured = None
        if recaptured:
            if vlc_mask_rect is not None:
                recaptured = _mask_video_region(recaptured, vlc_mask_rect)
            live_screenshot = recaptured
            live_hash = _md5_short(recaptured)
            near_match, distance_str, _d, _m, _r = _state1_compare(
                live_screenshot, expected_screenshot
            )
            if near_match:
                logger.info(
                    "GT-Rollout: STATE1 recheck-near-match candidate %d - "
                    "live hash=%s vs rollout hash=%s, %s "
                    "(within tolerance after %.2fs settle, continuing)",
                    selected_idx,
                    live_hash,
                    rollout_hash,
                    distance_str,
                    recheck_seconds,
                )
                return None

    msg = (
        f"GT-Rollout: STATE1 MISMATCH candidate {selected_idx} - "
        f"next-step observation hash={live_hash} vs rollout post-action "
        f"hash={rollout_hash}, "
        f"{distance_str}. The VM state diverged from the rollout prediction."
    )

    rollout_capture_file = None
    live_capture_file = None
    if getattr(agent, "_output_dir", None):
        step_num = getattr(agent, "current_step", 0)
        rollout_capture_file = save_rollout_screenshot(
            agent,
            step_num,
            selected_idx,
            expected_screenshot,
            suffix="state1_mismatch_rollout_capture",
        )
        live_capture_file = save_rollout_screenshot(
            agent,
            step_num,
            selected_idx,
            live_screenshot,
            suffix="state1_mismatch_live_capture",
        )

    logger.warning("%s Continuing task; mismatch is recorded for monitor.", msg)
    fields: Dict[str, object] = {
        "gt_state1_mismatch_message": msg,
        "gt_state1_mismatch_selected_idx": selected_idx,
        "gt_state1_mismatch_rollout_hash": rollout_hash,
        "gt_state1_mismatch_live_hash": live_hash,
        "gt_state1_mismatch_recheck_s": recheck_s_used,
    }
    if rollout_capture_file is not None:
        fields["gt_state1_mismatch_rollout_capture_file"] = rollout_capture_file
    if live_capture_file is not None:
        fields["gt_state1_mismatch_live_capture_file"] = live_capture_file
    return fields
