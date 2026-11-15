"""Patchable clock object shared by warm-pool helper modules."""

from __future__ import annotations

from types import SimpleNamespace
import time as _time


time = SimpleNamespace(time=_time.time, sleep=_time.sleep)
