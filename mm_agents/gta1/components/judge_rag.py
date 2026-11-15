"""RAG tutorial image encoding utilities for the Judge component."""

import base64
import hashlib
import logging
import os
import threading
from collections import OrderedDict
from io import BytesIO
from typing import Dict, List, Optional, Tuple

from PIL import Image

from mm_agents.utils.qwen_vl_utils import smart_resize

logger = logging.getLogger("desktopenv.agent")

TUTORIAL_HEADER = "TUTORIAL EVIDENCE (if any; use to ground your simulation):\n\n"

# Same min as screenshot encoding so small RAG images aren't upscaled unnecessarily
_RAG_IMAGE_MIN_PIXELS = 1000

# In-process cache for RAG tutorial images: same file content → skip re-encode (same idea as encode_screenshot_canonical).
_RAG_ENCODE_CACHE: OrderedDict[str, Tuple[str, str]] = OrderedDict()
_RAG_ENCODE_CACHE_MAX_SIZE = 400
_RAG_ENCODE_CACHE_LOCK = threading.Lock()


def _encode_rag_image(
    raw: bytes,
    ext: str,
    max_pixels: Optional[int] = None,
) -> Optional[Tuple[str, str]]:
    """Encode image bytes to (base64_str, mime). If max_pixels set, resize to cap total pixels.
    Preprocessed tutorial images (WebP from reprocess_crawled_images.py) are used as-is.
    Results are cached by content hash so the same tutorial image across judge calls skips re-encoding.
    Returns None if the file is not a valid image (e.g. corrupt or wrong format)."""
    max_px = int(max_pixels) if max_pixels and max_pixels > 0 else 0
    cache_key = hashlib.sha256(raw).hexdigest() + f"_{ext}_{max_px}"
    with _RAG_ENCODE_CACHE_LOCK:
        if cache_key in _RAG_ENCODE_CACHE:
            _RAG_ENCODE_CACHE.move_to_end(cache_key)
            return _RAG_ENCODE_CACHE[cache_key]

    mime = "image/png"
    if ext in (".jpg", ".jpeg"):
        mime = "image/jpeg"
    elif ext == ".webp":
        mime = "image/webp"
    # Preprocessed WebP (max_pixels already applied by reprocess_crawled_images.py): use as-is
    if ext == ".webp":
        b64 = base64.standard_b64encode(raw).decode("ascii")
        result = b64, mime
        with _RAG_ENCODE_CACHE_LOCK:
            if cache_key not in _RAG_ENCODE_CACHE:
                if len(_RAG_ENCODE_CACHE) >= _RAG_ENCODE_CACHE_MAX_SIZE:
                    _RAG_ENCODE_CACHE.popitem(last=False)
                _RAG_ENCODE_CACHE[cache_key] = result
        return result
    if max_px <= 0:
        b64 = base64.standard_b64encode(raw).decode("ascii")
        result = b64, mime
        with _RAG_ENCODE_CACHE_LOCK:
            if cache_key not in _RAG_ENCODE_CACHE:
                if len(_RAG_ENCODE_CACHE) >= _RAG_ENCODE_CACHE_MAX_SIZE:
                    _RAG_ENCODE_CACHE.popitem(last=False)
                _RAG_ENCODE_CACHE[cache_key] = result
        return result
    try:
        pil = Image.open(BytesIO(raw)).convert("RGB")
    except (OSError, Exception) as e:
        if logger:
            logger.debug("Skip RAG image (not a valid image): %s", e)
        return None
    # smart_resize requires height, width >= 2 (factor 28); skip tiny/placeholder images
    if pil.height < 2 or pil.width < 2:
        if logger:
            logger.debug("Skip RAG image (too small %dx%d)", pil.width, pil.height)
        return None
    try:
        resampling = Image.Resampling.BICUBIC
    except AttributeError:
        resampling = 3
    height, width = smart_resize(
        pil.height,
        pil.width,
        factor=28,
        min_pixels=_RAG_IMAGE_MIN_PIXELS,
        max_pixels=max_px,
    )
    resized = pil.resize((width, height), resample=resampling)
    buf = BytesIO()
    resized.save(buf, format="PNG")
    b64 = base64.standard_b64encode(buf.getvalue()).decode("ascii")
    result = b64, "image/png"
    with _RAG_ENCODE_CACHE_LOCK:
        if cache_key not in _RAG_ENCODE_CACHE:
            if len(_RAG_ENCODE_CACHE) >= _RAG_ENCODE_CACHE_MAX_SIZE:
                _RAG_ENCODE_CACHE.popitem(last=False)
            _RAG_ENCODE_CACHE[cache_key] = result
    return result


def _rag_parts_to_content(
    rag_parts: Optional[List[Dict]] = None,
    rag_context: Optional[str] = None,
    rag_image_paths: Optional[List[str]] = None,
    max_rag_image_pixels: Optional[int] = None,
    include_header: bool = True,
) -> List[Dict]:
    """Convert RAG tutorial (interleaved text + images or plain text) to judge user content parts.
    Returns list of {"type": "text", "text": ...} and {"type": "image_url", "image_url": {"url": "data:...", "detail": "high"}}.
    """
    out: List[Dict] = []
    if rag_parts:
        for i, part in enumerate(rag_parts):
            if part.get("type") == "text":
                text = (part.get("text") or "").strip()
                if text:
                    if include_header and i == 0:
                        text = TUTORIAL_HEADER + text
                    out.append({"type": "text", "text": text})
            elif part.get("type") == "image":
                path = part.get("path")
                if path and os.path.isfile(path):
                    try:
                        with open(path, "rb") as f:
                            raw = f.read()
                    except Exception:
                        continue
                    ext = os.path.splitext(path)[1].lower()
                    encoded = _encode_rag_image(raw, ext, max_rag_image_pixels)
                    if encoded is None:
                        continue
                    b64, mime = encoded
                    out.append(
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime};base64,{b64}",
                                "detail": "high",
                            },
                        }
                    )
    elif rag_context:
        tutorial_text = (rag_context or "").strip()
        if include_header:
            tutorial_text = TUTORIAL_HEADER + tutorial_text
        out.append({"type": "text", "text": tutorial_text})
        if rag_image_paths:
            for path in rag_image_paths:
                if path and os.path.isfile(path):
                    try:
                        with open(path, "rb") as f:
                            raw = f.read()
                    except Exception:
                        continue
                    ext = os.path.splitext(path)[1].lower()
                    encoded = _encode_rag_image(raw, ext, max_rag_image_pixels)
                    if encoded is None:
                        continue
                    b64, mime = encoded
                    out.append(
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime};base64,{b64}",
                                "detail": "high",
                            },
                        }
                    )
    return out
