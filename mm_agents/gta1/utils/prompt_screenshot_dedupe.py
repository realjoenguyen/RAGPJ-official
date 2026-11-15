"""Utilities for replacing duplicate prompt screenshots with text references."""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
from typing import Any, Dict, List, Optional, Tuple


_STEP_PATTERNS = (
    re.compile(r"\bStep\s+(\d+)\b", re.IGNORECASE),
    re.compile(r"\bCurrent\s+step:\s*(\d+)\b", re.IGNORECASE),
    re.compile(r"\bYou\s+are\s+on\s+step\s+(\d+)\b", re.IGNORECASE),
)
_SCREENSHOT_CONTEXT_RE = re.compile(
    r"\b(?:screenshot|current\s+state|current\s+screenshot)\b",
    re.IGNORECASE,
)
_ACTION_CONTEXT_RE = re.compile(r"\bAction\s*:", re.IGNORECASE)
_CONTEXT_TAIL_CHARS = 4000
_LABEL_LOOKBACK_CHARS = 1200
_NEARBY_LABEL_CHARS = 300
_TEXT_PART_TYPES = {"text", "input_text", "output_text"}
_IMAGE_PART_TYPES = {"image_url", "input_image", "image"}
_TRUTHY = {"1", "true", "yes", "on"}
_TUTORIAL_SECTION_PREFIXES = (
    "TUTORIAL",
    "TUTORIAL EVIDENCE",
    "TUTORIAL/REFERENCE",
)
_PROMPT_SECTION_CLOSE_PREFIXES = (
    "TASK INSTRUCTION",
    "TASK OBJECTIVE",
    "HISTORY",
    "STEP HISTORY",
    "CURRENT SCREENSHOT",
    "CURRENT STEP",
    "CANDIDATE ACTION",
    "CANDIDATE ACTIONS",
    "CANDIDATE THOUGHT AND ACTION",
    "SIMULATED ROLLOUT TRAJECTORIES",
    "YOUR TASK",
    "STEP",
    "OUTPUT FORMAT",
)
_DEDUP_SCREENSHOTS_ENABLED = (
    os.environ.get("GTA1_DEDUP_SCREENSHOTS", "").strip().lower() in _TRUTHY
)


def set_prompt_screenshot_dedupe_enabled(enabled: bool) -> None:
    """Enable/disable screenshot dedupe for subsequent prompt payloads."""
    global _DEDUP_SCREENSHOTS_ENABLED
    _DEDUP_SCREENSHOTS_ENABLED = bool(enabled)
    os.environ["GTA1_DEDUP_SCREENSHOTS"] = "1" if enabled else "0"


def prompt_screenshot_dedupe_enabled() -> bool:
    return bool(_DEDUP_SCREENSHOTS_ENABLED)


def _image_reference(part: Dict[str, Any]) -> Optional[str]:
    image_url = part.get("image_url")
    if isinstance(image_url, dict):
        url = image_url.get("url")
        return url if isinstance(url, str) and url else None
    if isinstance(image_url, str) and image_url:
        return image_url
    image = part.get("image")
    if isinstance(image, str) and image:
        return image
    return None


def _image_hash(part: Dict[str, Any]) -> Optional[str]:
    reference = _image_reference(part)
    if not reference:
        return None
    if reference.startswith("data:"):
        _header, sep, encoded = reference.partition(",")
        if sep:
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                raw = reference.encode("utf-8", errors="surrogatepass")
            return "sha256:" + hashlib.sha256(raw).hexdigest()
    return (
        "refsha256:"
        + hashlib.sha256(reference.encode("utf-8", errors="surrogatepass")).hexdigest()
    )


def _append_context(context: str, text: Any) -> str:
    if not text:
        return context
    return (context + "\n" + str(text))[-_CONTEXT_TAIL_CHARS:]


def _step_label_from_context(context: str) -> Optional[str]:
    context = context or ""
    screenshot_markers = list(_SCREENSHOT_CONTEXT_RE.finditer(context))
    if screenshot_markers:
        marker_start = screenshot_markers[-1].start()
        search_context = context[max(0, marker_start - _LABEL_LOOKBACK_CHARS) :]
    else:
        search_context = context[-_NEARBY_LABEL_CHARS:]

    best_match = None
    best_pos = -1
    for pattern in _STEP_PATTERNS:
        for match in pattern.finditer(search_context):
            if match.start() >= best_pos:
                best_pos = match.start()
                best_match = match
    if best_match is None:
        return None
    last_action = None
    for action_match in _ACTION_CONTEXT_RE.finditer(search_context):
        last_action = action_match
    if last_action is not None and last_action.start() > best_pos:
        return None
    return f"STEP {best_match.group(1)}"


def _same_screenshot_text(first_label: str, *, text_type: str) -> Dict[str, str]:
    return {"type": text_type, "text": f"<SAME SCREENSHOT WITH {first_label}>\n"}


def _replacement_text_type(image_part_type: str) -> str:
    if image_part_type == "input_image":
        return "input_text"
    return "text"


def _normalized_prompt_heading(line: str) -> str:
    text = (line or "").strip()
    while text.startswith("#"):
        text = text[1:].strip()
    return text.upper()


def _update_tutorial_section_state(in_tutorial_section: bool, text: Any) -> bool:
    for line in str(text or "").splitlines():
        heading = _normalized_prompt_heading(line)
        if not heading:
            continue
        if heading.startswith(_TUTORIAL_SECTION_PREFIXES):
            in_tutorial_section = True
            continue
        if heading.startswith(_PROMPT_SECTION_CLOSE_PREFIXES):
            in_tutorial_section = False
    return in_tutorial_section


def deduplicate_prompt_screenshots(
    messages: List[Dict[str, Any]],
    *,
    enabled: Optional[bool] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Replace repeated exact-match screenshot parts with a text reference.

    The dedupe scope is only the current prompt payload. The first occurrence
    of each exact screenshot payload hash stays in the prompt; later occurrences
    become text such as ``<SAME SCREENSHOT WITH STEP 2>`` so the LLM can refer
    back to an earlier image it has already seen in the same prompt.
    """
    if enabled is None:
        enabled = prompt_screenshot_dedupe_enabled()
    if not enabled:
        return messages, 0

    seen: Dict[str, str] = {}
    seen_first_labels = set()
    deduped_messages: List[Dict[str, Any]] = []
    context_since_last_image = ""
    in_tutorial_section = False
    retained_image_index = 0
    duplicate_count = 0

    for message in messages or []:
        if not isinstance(message, dict):
            deduped_messages.append(message)
            continue

        new_message = dict(message)
        content = message.get("content")
        if isinstance(content, str):
            in_tutorial_section = _update_tutorial_section_state(
                in_tutorial_section,
                content,
            )
            context_since_last_image = _append_context(
                context_since_last_image,
                content,
            )
            deduped_messages.append(new_message)
            continue
        if not isinstance(content, list):
            deduped_messages.append(new_message)
            continue

        new_content: List[Any] = []
        for part in content:
            if not isinstance(part, dict):
                new_content.append(part)
                context_since_last_image = _append_context(
                    context_since_last_image,
                    part,
                )
                continue

            part_type = part.get("type")
            if part_type in _TEXT_PART_TYPES:
                new_content.append(dict(part))
                in_tutorial_section = _update_tutorial_section_state(
                    in_tutorial_section,
                    part.get("text", ""),
                )
                context_since_last_image = _append_context(
                    context_since_last_image,
                    part.get("text", ""),
                )
                continue

            if part_type not in _IMAGE_PART_TYPES:
                new_content.append(dict(part))
                continue

            screenshot_hash = _image_hash(part)
            if not screenshot_hash:
                new_content.append(dict(part))
                continue

            if in_tutorial_section:
                new_content.append(dict(part))
                continue

            first_label = seen.get(screenshot_hash)
            if first_label is None:
                retained_image_index += 1
                current_label = (
                    _step_label_from_context(context_since_last_image)
                    or f"IMAGE {retained_image_index}"
                )
                label_key = current_label.upper()
                if label_key.startswith("STEP ") and label_key in seen_first_labels:
                    current_label = f"IMAGE {retained_image_index}"
                    label_key = current_label
                seen[screenshot_hash] = current_label
                seen_first_labels.add(label_key)
                new_content.append(dict(part))
                context_since_last_image = ""
                continue

            duplicate_count += 1
            new_content.append(
                _same_screenshot_text(
                    first_label,
                    text_type=_replacement_text_type(str(part_type or "")),
                )
            )
            context_since_last_image = ""

        new_message["content"] = new_content
        deduped_messages.append(new_message)

    return deduped_messages, duplicate_count
