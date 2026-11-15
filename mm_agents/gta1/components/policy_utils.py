"""Pure helpers for the GTA1 policy component."""

from __future__ import annotations

import re
from typing import List, Optional, Tuple


RETRY_ERROR_MAX_ITEMS = 6
RETRY_ERROR_MAX_EACH = 240
RETRY_ERROR_MAX_TOTAL = 1200
REPETITION_TRUNCATION_ERROR = "repetitive output truncated"

_REPEAT_CHAR_PATTERN = re.compile(r"(.)\1{19,}")
_REPEAT_PHRASE_MIN_LEN = 8
_REPEAT_PHRASE_MAX_LEN = 60
_REPEAT_PHRASE_MIN_COUNT = 4


def _truncate_repetition(text: str) -> Tuple[str, bool]:
    """
    Truncate at first runaway repetition.

    Returns (truncated_text, was_truncated). Helps when the policy model
    degenerates into repeated characters or repeated phrases.
    """
    if not text or len(text) < 50:
        return text, False
    truncate_at = len(text)
    m = _REPEAT_CHAR_PATTERN.search(text)
    if m and m.start() < truncate_at:
        truncate_at = m.start()
    for phrase_len in range(
        _REPEAT_PHRASE_MIN_LEN,
        min(_REPEAT_PHRASE_MAX_LEN + 1, len(text) // _REPEAT_PHRASE_MIN_COUNT + 1),
    ):
        max_start = min(600, max(0, len(text) - phrase_len * _REPEAT_PHRASE_MIN_COUNT))
        for start in range(max_start):
            phrase = text[start : start + phrase_len]
            count = 0
            i = start
            while i + phrase_len <= len(text) and text[i : i + phrase_len] == phrase:
                count += 1
                i += phrase_len
            if count >= _REPEAT_PHRASE_MIN_COUNT and start < truncate_at:
                truncate_at = start
    if truncate_at < len(text):
        return text[:truncate_at].rstrip(), True
    return text, False


def _compact_text(text: str, max_len: int) -> str:
    """Trim text to max_len with a visible truncation marker."""
    text = (text or "").strip()
    if len(text) <= max_len:
        return text
    return text[:max_len] + "...(truncated)"


def _bound_error_messages(
    error_messages: List[str],
    *,
    max_items: int = RETRY_ERROR_MAX_ITEMS,
    max_each: int = RETRY_ERROR_MAX_EACH,
    max_total: int = RETRY_ERROR_MAX_TOTAL,
) -> List[str]:
    """Deduplicate and bound error messages so retry prompts do not explode."""
    bounded: List[str] = []
    seen = set()
    total_chars = 0
    omitted_count = 0
    for raw in error_messages or []:
        compact = _compact_text(str(raw or ""), max_each)
        if not compact:
            continue
        dedup_key = " ".join(compact.split()).lower()
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        if len(bounded) >= max_items or (total_chars + len(compact) > max_total):
            omitted_count += 1
            continue
        bounded.append(compact)
        total_chars += len(compact)
    if omitted_count > 0 and (len(bounded) < max_items):
        suffix = f"... ({omitted_count} more errors omitted)"
        if total_chars + len(suffix) <= max_total:
            bounded.append(suffix)
    return bounded


def _format_retry_error_messages(error_messages: List[str]) -> str:
    bounded = _bound_error_messages(error_messages)
    if not bounded:
        return "No specific errors reported"
    return "\n".join(bounded)


def _format_forbidden_actions(actions: List[str], max_items: int = 6) -> str:
    """Format previously-invalid action calls for retry prompts."""
    unique_actions: List[str] = []
    seen = set()
    for action in actions or []:
        a = (action or "").strip()
        if not a:
            continue
        key = " ".join(a.split())
        if key in seen:
            continue
        seen.add(key)
        unique_actions.append(a)
        if len(unique_actions) >= max_items:
            break
    if not unique_actions:
        return ""
    return "\n".join(f"- {a}" for a in unique_actions)


def _sanitize_batch_responses(
    responses: Optional[List[str]],
) -> Tuple[List[str], List[bool]]:
    """Truncate repetitive text in each response and return truncation flags."""
    cleaned: List[str] = []
    was_truncated: List[bool] = []
    for response in responses or []:
        text, truncated = _truncate_repetition(response or "")
        cleaned.append(text)
        was_truncated.append(truncated)
    return cleaned, was_truncated


_BASE_ALLOWED_AGENT_METHODS = {
    "answer",
    "click",
    "done",
    "drag_and_drop",
    "fail",
    "highlight_text_span",
    "hover",
    "hold_and_press",
    "hotkey",
    "open",
    "scroll",
    "set_cell_values",
    "switch_applications",
    "type",
    "wait",
}


def _allowed_agent_methods(allow_answer: bool = False) -> set[str]:
    methods = set(_BASE_ALLOWED_AGENT_METHODS)
    if not allow_answer:
        methods.remove("answer")
    return methods


def _split_to_batches(n: int, batch_size: int = 8) -> List[int]:
    """Split n into batch sizes (e.g. 10 -> [8, 2])."""
    batches = [batch_size] * (n // batch_size)
    remainder = n % batch_size
    if remainder:
        batches.append(remainder)
    return batches
