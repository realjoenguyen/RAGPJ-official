"""Per-host concurrency gate for QEMU savevm/loadvm.

Both savevm and loadvm push or pull the entire saved RAM blob through one
qcow2 file on disk. When ~30 EnvProcess workers try to do this simultaneously
on the same VM host, the host's storage saturates and a single op stretches
from ~10s to several minutes (often hitting QEMU monitor timeouts).

This module provides a cross-process semaphore keyed by (host, kind) using
fcntl.flock on slot files under /tmp. Slots are auto-released by the kernel
on process death — no orphan-cleanup logic needed.

Usage:

    from desktop_env.snapshot_gate import snapshot_slot

    with snapshot_slot("gpub-4", "savevm", max_concurrent=4):
        mgr.savevm("init_state")
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import stat
import time
from typing import Iterator, Optional

logger = logging.getLogger("desktopenv.snapshot_gate")

SNAPSHOT_GATE_MAX_CONCURRENT_ENV = "OSWORLD_SNAPSHOT_MAX_CONCURRENT"
SNAPSHOT_GATE_DEFAULT_MAX_CONCURRENT = 40
SNAPSHOT_GATE_DEFAULT_POLL_S = 0.1


def _slot_dir(host_key: str, kind: str) -> str:
    uid = os.getuid()
    safe_host = host_key.replace("/", "_") or "local"
    safe_kind = kind.replace("/", "_") or "op"
    return f"/tmp/osworld-{safe_kind}-slots-{uid}-{safe_host}"


def _open_slot(path: str, *, create: bool = False) -> Optional[int]:
    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT
    fd = None
    try:
        fd = os.open(path, flags, 0o600) if create else os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            os.close(fd)
            fd = None
            return None
        return fd
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        return None


def _ensure_slots(slot_dir: str, max_concurrent: int) -> list[str]:
    try:
        os.makedirs(slot_dir, mode=0o700, exist_ok=True)
        info = os.lstat(slot_dir)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            return []
    except Exception:
        return []
    paths = []
    for i in range(max_concurrent):
        p = os.path.join(slot_dir, f"slot-{i}.lock")
        fd = _open_slot(p, create=True)
        if fd is None:
            continue
        try:
            os.close(fd)
        except Exception:
            pass
        paths.append(p)
    return paths


def acquire_slot(
    host_key: str,
    kind: str = "snapshot",
    max_concurrent: int = 4,
    poll_s: float = SNAPSHOT_GATE_DEFAULT_POLL_S,
) -> Optional[int]:
    """Spin until a free slot file can be flock'd. Returns the held fd.

    Caller MUST os.close(fd) to release. Returns None on a setup failure
    (fail-open: better to storm than hang forever).
    """
    slot_dir = _slot_dir(host_key, kind)
    slot_paths = _ensure_slots(slot_dir, max_concurrent)
    if not slot_paths:
        return None
    while True:
        opened_any = False
        saw_contention = False
        for p in slot_paths:
            fd = _open_slot(p)
            if fd is None:
                continue
            opened_any = True
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                saw_contention = True
                os.close(fd)
                continue
            except Exception:
                try:
                    os.close(fd)
                except Exception:
                    pass
                continue
        if not opened_any or not saw_contention:
            return None
        time.sleep(poll_s)


def try_acquire_slot(
    host_key: str,
    kind: str = "snapshot",
    max_concurrent: int = 4,
) -> Optional[int]:
    """Try once to acquire a slot file and return the held fd, else None."""
    slot_dir = _slot_dir(host_key, kind)
    slot_paths = _ensure_slots(slot_dir, max_concurrent)
    if not slot_paths:
        return None
    for p in slot_paths:
        fd = _open_slot(p)
        if fd is None:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
    return None


@contextlib.contextmanager
def snapshot_slot(
    host_key: str,
    kind: str = "snapshot",
    max_concurrent: int = 4,
    *,
    poll_s: float = SNAPSHOT_GATE_DEFAULT_POLL_S,
) -> Iterator[None]:
    """Context manager wrapping acquire_slot/release."""
    fd = acquire_slot(
        host_key,
        kind=kind,
        max_concurrent=max_concurrent,
        poll_s=poll_s,
    )
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def _parse_max_concurrent(raw_value, default: int) -> int:
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return default


def env_max_concurrent(env_var: str, default: int) -> int:
    """Read an int from env, falling back to default on parse error."""
    return _parse_max_concurrent(os.environ.get(env_var, str(default)), default)


def snapshot_gate_limit(
    default: int = SNAPSHOT_GATE_DEFAULT_MAX_CONCURRENT,
) -> tuple[int, str]:
    """Return the configured snapshot gate limit and env var source."""
    env_var = SNAPSHOT_GATE_MAX_CONCURRENT_ENV
    if env_var in os.environ:
        return _parse_max_concurrent(os.environ.get(env_var), default), env_var
    return default, SNAPSHOT_GATE_MAX_CONCURRENT_ENV


def snapshot_gate_limit_label(
    default: int = SNAPSHOT_GATE_DEFAULT_MAX_CONCURRENT,
) -> str:
    """Return a concise human-readable label for monitor display."""
    limit, env_var = snapshot_gate_limit(default=default)
    if limit == 0:
        return f"{env_var}=0 disabled"
    return f"{env_var}={limit} per host"
