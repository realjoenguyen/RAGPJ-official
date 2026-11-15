"""Lightweight advisory probes for GTA1 run ownership state."""

from __future__ import annotations

import fcntl
import os
import stat


RESUME_ACTIVE_GUARD_NAME = ".resume_active.guard"


def probe_resume_guard_active(run_dir: str) -> str:
    """Probe whether another process currently holds a run's guard.

    Returns ``"active"`` when another process holds the guard, ``"available"``
    when the guard is absent or can be acquired and released, and
    ``"indeterminate"`` when the path cannot be safely inspected. This probe
    never creates, removes, or rewrites run state.
    """
    guard_path = os.path.join(run_dir, RESUME_ACTIVE_GUARD_NAME)
    try:
        guard_stat = os.lstat(guard_path)
    except FileNotFoundError:
        return "available"
    except OSError:
        return "indeterminate"

    if stat.S_ISLNK(guard_stat.st_mode) or not stat.S_ISREG(guard_stat.st_mode):
        return "indeterminate"

    try:
        guard_fd = os.open(
            guard_path,
            os.O_RDWR
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
    except FileNotFoundError:
        # The owner may have released and removed the path between lstat/open.
        return "available"
    except OSError:
        return "indeterminate"

    acquired = False
    try:
        opened_stat = os.fstat(guard_fd)
        if (
            not stat.S_ISREG(opened_stat.st_mode)
            or opened_stat.st_dev != guard_stat.st_dev
            or opened_stat.st_ino != guard_stat.st_ino
        ):
            return "indeterminate"
        try:
            fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            return "active"
        except OSError:
            return "indeterminate"

        try:
            fcntl.flock(guard_fd, fcntl.LOCK_UN)
        except OSError:
            acquired = False
            return "indeterminate"
        acquired = False
        return "available"
    finally:
        if acquired:
            try:
                fcntl.flock(guard_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(guard_fd)
        except OSError:
            pass
