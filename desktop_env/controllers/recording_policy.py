"""Shared policy for OSWorld video recording.

Recording is off by default to keep high-concurrency runs within host RAM.
Use RECORDING=1 to enable it for a run.
"""

from __future__ import annotations

import os
from typing import Optional


_TRUTHY = {"1", "true", "yes", "on", "y"}
_FALSY = {"0", "false", "no", "off", "n", ""}


def _env_bool(name: str) -> Optional[bool]:
    raw = os.getenv(name)
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    return False


def recording_enabled() -> bool:
    """Return whether host video recording should start/save."""
    recording = _env_bool("RECORDING")
    if recording is not None:
        return recording

    return False


def recording_unavailable_reason() -> Optional[str]:
    if recording_enabled():
        return None
    if os.getenv("RECORDING") is not None:
        return f"RECORDING={os.getenv('RECORDING')}"
    return "RECORDING=0"
