"""
Image encoding utilities for GTA1 agent.
"""

import base64
import hashlib
import os
import threading
from collections import OrderedDict
from io import BytesIO
from typing import Optional

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageStat

from mm_agents.gta1.utils.errors import InstanceFailedError
from mm_agents.utils.qwen_vl_utils import smart_resize

DEFAULT_GROUNDING_FACTOR = 28
DEFAULT_MIN_PIXELS = 1000
DEFAULT_MAX_PIXELS = 1000000000000

# Vision model resize configs: factor = patch_size x spatial_merge_size from the
# checkpoint config. Matching the serving model avoids a second resize inside vLLM
# (double resampling blurs the image and can waste tokens on rounding).
# Qwen3-VL / Qwen3.5 and UI-Venus-1.5 (Qwen3-VL based): 16 x 2 = 32.
# Qwen2/2.5-VL: 14 x 2 = 28. Gemma 4: 14.
# First matching key wins, so version-specific keys must precede generic "qwen".
VISION_RESIZE_CONFIGS = {
    "qwen3": {"factor": 32, "min_pixels": 1000},
    "ui-venus-1.5": {"factor": 32, "min_pixels": 1000},
    "qwen": {"factor": 28, "min_pixels": 1000},
    "gemma4": {"factor": 14, "min_pixels": 1000},
}


def _bounded_env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _bounded_env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _dhash64(data: bytes) -> Optional[int]:
    try:
        img = Image.open(BytesIO(data)).convert("L").resize((9, 8), Image.BILINEAR)
    except Exception:
        return None
    px = img.load()
    h = 0
    for y in range(8):
        for x in range(8):
            if px[x, y] > px[x + 1, y]:
                h |= 1 << (y * 8 + x)
    return h


def history_screenshot_changed(
    prev_bytes: Optional[bytes],
    cur_bytes: Optional[bytes],
    dhash_tolerance: Optional[int] = None,
    changed_ratio_tolerance: Optional[float] = None,
    mean_diff_tolerance: Optional[float] = None,
) -> bool:
    """Cheap perceptual diff between two history screenshots.

    Used to pick a per-image pixel budget: a step whose screen looks the
    same as the prior step's needs less resolution than one where the
    screen visibly changed. Tolerances mirror the dhash/mean-diff/changed-
    ratio combo already used for GT-Rollout STATE0/STATE1 checks
    (mm_agents/gta1/gt_rollout/state_checks.py), tuned tighter here since a
    false "changed" only costs a few more image tokens, while a false
    "static" would blur a step the model actually needs to read.
    Returns True (treat as "changed") whenever either image can't be
    decoded, or there's nothing to compare against — a broken diff signal
    must never silently downgrade image quality.
    """
    if not prev_bytes or not cur_bytes:
        return True
    dhash_tol = (
        _bounded_env_int("GTA1_HISTORY_CHANGE_DHASH_TOLERANCE", 6, 0, 64)
        if dhash_tolerance is None
        else dhash_tolerance
    )
    ratio_tol = (
        _bounded_env_float("GTA1_HISTORY_CHANGE_RATIO_TOLERANCE", 0.01, 0.0, 1.0)
        if changed_ratio_tolerance is None
        else changed_ratio_tolerance
    )
    mean_tol = (
        _bounded_env_float("GTA1_HISTORY_CHANGE_MEAN_DIFF_TOLERANCE", 3.0, 0.0, 255.0)
        if mean_diff_tolerance is None
        else mean_diff_tolerance
    )
    try:
        prev_hash = _dhash64(prev_bytes)
        cur_hash = _dhash64(cur_bytes)
        if prev_hash is None or cur_hash is None:
            return True
        distance = bin(prev_hash ^ cur_hash).count("1")
        if distance <= dhash_tol:
            return False

        size = (320, 180)
        a = Image.open(BytesIO(prev_bytes)).convert("L").resize(size, Image.BILINEAR)
        b = Image.open(BytesIO(cur_bytes)).convert("L").resize(size, Image.BILINEAR)
        diff = ImageChops.difference(a, b)
        mean_diff = float(ImageStat.Stat(diff).mean[0])
        pixels = list(diff.getdata())
        changed_ratio = sum(1 for px in pixels if px > 12) / float(len(pixels))
        return not (mean_diff <= mean_tol and changed_ratio <= ratio_tol)
    except Exception:
        return True


def get_resize_factor(model_name: Optional[str] = None) -> int:
    """Return the vision resize factor for a model name. Defaults to 28 (Qwen2.5-VL)."""
    if model_name is None:
        return DEFAULT_GROUNDING_FACTOR
    name = model_name.lower()
    for key, cfg in VISION_RESIZE_CONFIGS.items():
        if key in name:
            return cfg["factor"]
    return DEFAULT_GROUNDING_FACTOR


# In-process cache for encode_screenshot_canonical: same screenshot bytes → skip re-encode (~0.5s per image saved).
_ENCODE_CANONICAL_CACHE: OrderedDict[str, str] = OrderedDict()
_ENCODE_CANONICAL_CACHE_MAX_SIZE = 300
_ENCODE_CANONICAL_CACHE_LOCK = threading.Lock()


def encode_screenshot_canonical(
    screenshot_bytes: bytes,
    use_webp: bool = False,
    webp_quality: int = 98,
    max_pixels: Optional[int] = None,
    resize_factor: int = DEFAULT_GROUNDING_FACTOR,
) -> Optional[str]:
    """Encode a screenshot to base64 using dimensions derived from that image only.
    Same screenshot → same encoding → high MM cache hit when same image is sent
    in both planner and select (and across steps).
    Results are cached by content hash so repeated screenshots (e.g. history images
    reused across steps) skip re-encoding (~0.5s per image saved).
    Quality: PNG is lossless; use_webp=True with webp_quality=98 for ~62% smaller payload.
    max_pixels: cap on total pixels (smaller → fewer image tokens). None = DEFAULT_MAX_PIXELS.
    resize_factor: patch-aligned resize factor (28 for Qwen, 14 for Gemma 4).
    Returns None if the image is corrupt (e.g. broken PNG from VM); caller should skip or placeholder.
    """
    if screenshot_bytes is None or not isinstance(screenshot_bytes, (bytes, bytearray)):
        raise InstanceFailedError(
            "Screenshot is None or not bytes (get_screenshot failed after retries). "
            "Check logs for VM reachability details (logged by get_screenshot)."
        )
    max_px = max_pixels if max_pixels is not None else DEFAULT_MAX_PIXELS
    webp_method = _bounded_env_int("GTA1_WEBP_METHOD", 0, 0, 6)
    png_compress_level = _bounded_env_int("GTA1_PNG_COMPRESS_LEVEL", 1, 0, 9)
    if use_webp:
        format_key = f"_webp_q{webp_quality}_m{webp_method}"
    else:
        format_key = f"_png_c{png_compress_level}"
    cache_key = (
        hashlib.sha256(screenshot_bytes).hexdigest()
        + format_key
        + f"_{max_px}_f{resize_factor}"
    )

    with _ENCODE_CANONICAL_CACHE_LOCK:
        if cache_key in _ENCODE_CANONICAL_CACHE:
            _ENCODE_CANONICAL_CACHE.move_to_end(cache_key)
            return _ENCODE_CANONICAL_CACHE[cache_key]

    try:
        pil = Image.open(BytesIO(screenshot_bytes))
        height, width = smart_resize(
            pil.height,
            pil.width,
            factor=resize_factor,
            min_pixels=DEFAULT_MIN_PIXELS,
            max_pixels=max_px,
        )
        try:
            resampling = Image.Resampling.BICUBIC
        except AttributeError:
            resampling = 3  # BICUBIC
        resized = pil.resize((width, height), resample=resampling)
        if use_webp:
            encoded = pil_to_base64(
                resized,
                format="WEBP",
                quality=webp_quality,
                method=webp_method,
            )
        else:
            encoded = pil_to_base64(
                resized,
                format="PNG",
                compress_level=png_compress_level,
            )
        with _ENCODE_CANONICAL_CACHE_LOCK:
            if cache_key not in _ENCODE_CANONICAL_CACHE:
                if len(_ENCODE_CANONICAL_CACHE) >= _ENCODE_CANONICAL_CACHE_MAX_SIZE:
                    _ENCODE_CANONICAL_CACHE.popitem(last=False)
                _ENCODE_CANONICAL_CACHE[cache_key] = encoded
        return encoded
    except (SyntaxError, OSError, ValueError):
        # Broken/corrupt PNG (e.g. chunk b'\x00\x00\x00\x00'), invalid stream, or smart_resize (e.g. too small)
        return None


def encode_image(image_content: bytes) -> str:
    """Encode image bytes to base64 string."""
    return base64.b64encode(image_content).decode("utf-8")


def encode_image_bytes(image_content: bytes) -> str:
    """Encode image bytes to base64 string (alias for encode_image)."""
    return base64.b64encode(image_content).decode("utf-8")


def pil_to_base64(
    image: Image.Image,
    format: str = "PNG",
    quality: Optional[int] = None,
    method: Optional[int] = None,
    compress_level: Optional[int] = None,
) -> str:
    """
    Encode PIL image to base64.
    """
    buffer = BytesIO()
    if format.upper() == "WEBP":
        webp_quality = quality if quality is not None else 98
        webp_method = 0 if method is None else max(0, min(6, int(method)))
        image.save(
            buffer,
            format="WEBP",
            quality=webp_quality,
            method=webp_method,
        )
    else:
        save_kwargs = {}
        if format.upper() == "PNG" and compress_level is not None:
            save_kwargs["compress_level"] = max(0, min(9, int(compress_level)))
        image.save(buffer, format=format, **save_kwargs)
    return base64.b64encode(buffer.getvalue()).decode("utf-8")


def encode_numpy_image_to_base64(image: np.ndarray) -> str:
    """Converts an RGB numpy array image to base64 string.

    Args:
        image: RGB numpy array representing an image (height, width, channels)

    Returns:
        Base64 encoded string of the image
    """
    # cv2.imencode expects BGR; callers pass RGB (PIL-decoded), so convert
    # or the encoded PNG has red/blue swapped (grounding saw blue UI as orange).
    success, buffer = cv2.imencode(".png", cv2.cvtColor(image, cv2.COLOR_RGB2BGR))
    if not success:
        raise ValueError("Failed to encode image to png format")

    # Convert bytes to base64 string
    image_bytes = buffer.tobytes()
    base64_string = base64.b64encode(image_bytes).decode("utf-8")

    return base64_string
