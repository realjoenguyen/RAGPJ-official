"""Lightweight exceptions shared by OSWorld task execution layers."""

from __future__ import annotations


class TaskWallTimeLimitExceeded(TimeoutError):
    """Task exceeded wall budget; skip post-task evaluation and replace env."""
