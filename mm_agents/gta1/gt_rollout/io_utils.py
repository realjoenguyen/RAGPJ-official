"""Small I/O helpers used by the GT-rollout agent."""

from __future__ import annotations

import io
import logging
import os
import tempfile
from typing import Optional, Tuple

from PIL import Image

logger = logging.getLogger("desktopenv.agent")

_ROLLOUT_WEBP_QUALITY = 95
_ROLLOUT_WEBP_METHOD = 4


def _bounded_env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _source_image_extension(screenshot_bytes: bytes) -> str:
    """Return a truthful extension for raw fallback bytes."""
    if screenshot_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if screenshot_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if (
        len(screenshot_bytes) >= 12
        and screenshot_bytes[:4] == b"RIFF"
        and screenshot_bytes[8:12] == b"WEBP"
    ):
        return ".webp"
    if screenshot_bytes.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if screenshot_bytes.startswith(b"BM"):
        return ".bmp"
    return ".bin"


def _screenshot_for_save(agent, screenshot_bytes: bytes) -> Tuple[bytes, str]:
    """Return full-resolution artifact bytes and a truthful filename extension."""
    message_builder = getattr(agent, "message_builder", None)
    use_webp = bool(
        getattr(
            message_builder,
            "use_webp",
            getattr(agent, "use_webp", False),
        )
    )
    source_extension = _source_image_extension(screenshot_bytes)
    if not use_webp or source_extension == ".webp":
        return screenshot_bytes, source_extension

    try:
        image = Image.open(io.BytesIO(screenshot_bytes))
        if image.mode != "RGB":
            image = image.convert("RGB")
        buffer = io.BytesIO()
        image.save(
            buffer,
            format="WEBP",
            quality=_bounded_env_int(
                "GTA1_ROLLOUT_WEBP_QUALITY", _ROLLOUT_WEBP_QUALITY, 1, 100
            ),
            method=_bounded_env_int(
                "GTA1_ROLLOUT_WEBP_METHOD", _ROLLOUT_WEBP_METHOD, 0, 6
            ),
        )
        return buffer.getvalue(), ".webp"
    except Exception as exc:
        logger.warning(
            "GT-Rollout: failed to encode persisted rollout screenshot; "
            "saving original bytes: %s",
            exc,
        )
        return screenshot_bytes, _source_image_extension(screenshot_bytes)


def _atomic_write(path: str, data: bytes) -> None:
    """Atomically replace path with data without exposing a partial screenshot."""
    directory = os.path.dirname(path)
    prefix = f".{os.path.basename(path)}."
    target_mode = None
    for mode_source in (path, os.path.splitext(path)[0] + ".png"):
        try:
            target_mode = os.stat(mode_source).st_mode & 0o777
            break
        except FileNotFoundError:
            continue
    if target_mode is None:
        target_mode = (os.stat(directory).st_mode & 0o666) or 0o644
    fd, temp_path = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as temp_file:
            temp_file.write(data)
        os.chmod(temp_path, target_mode)
        os.replace(temp_path, path)
    finally:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass


def save_rollout_screenshot(
    agent,
    step_num: int,
    candidate_idx: int,
    screenshot_bytes: Optional[bytes],
    *,
    suffix: Optional[str] = None,
) -> Optional[str]:
    """Persist a candidate rollout screenshot to disk.

    Returns the path relative to _output_dir (suitable for URL construction),
    or None if output_dir is unset or bytes are missing.
    """
    if not agent._output_dir or not screenshot_bytes:
        return None
    rel_dir = os.path.join("gt_rollouts", f"step_{step_num}")
    abs_dir = os.path.join(agent._output_dir, rel_dir)
    try:
        os.makedirs(abs_dir, exist_ok=True)
        persisted_bytes, extension = _screenshot_for_save(agent, screenshot_bytes)
        filename = f"candidate_{candidate_idx}{extension}"
        if suffix:
            filename = f"candidate_{candidate_idx}_{suffix}{extension}"
        rel_path = os.path.join(rel_dir, filename)
        abs_path = os.path.join(agent._output_dir, rel_path)
        _atomic_write(abs_path, persisted_bytes)
        return rel_path
    except Exception as e:
        logger.warning("GT-Rollout: failed to save rollout screenshot: %s", e)
        return None
