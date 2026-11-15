"""Best-effort cleanup helpers for interrupted multi-env runs."""

from __future__ import annotations

import argparse
import fcntl
import glob
import json
import os
import time
from dataclasses import dataclass

RESUME_ACTIVE_LOCK_NAME = ".resume_active.lock"
RESUME_ACTIVE_GUARD_NAME = ".resume_active.guard"


@dataclass(frozen=True)
class RunInactiveResult:
    session_closed: bool
    worker_markers_removed: int
    resume_lock_removed: bool
    run_active: bool


def _try_acquire_run_guard(run_dir: str) -> int | None:
    path = os.path.join(run_dir, RESUME_ACTIVE_GUARD_NAME)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release_run_guard(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _load_json_line(line: str) -> dict | None:
    try:
        data = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def close_open_session(
    run_dir: str,
    *,
    session_id: str | None = None,
    end_time: float | None = None,
) -> bool:
    """Close the newest open session row in ``sessions.jsonl``.

    If ``session_id`` is provided, only that session is eligible. The function
    preserves unrelated lines and returns whether it wrote a session end.
    """
    if not run_dir:
        return False
    sessions_file = os.path.join(run_dir, "sessions.jsonl")
    try:
        with open(sessions_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return False

    target_idx = -1
    target = None
    wanted_session_id = (session_id or "").strip()
    for idx in range(len(lines) - 1, -1, -1):
        candidate = _load_json_line(lines[idx])
        if candidate is None or candidate.get("end") is not None:
            continue
        if wanted_session_id and candidate.get("session_id") != wanted_session_id:
            continue
        target_idx = idx
        target = candidate
        break

    if target_idx < 0 or target is None:
        return False

    target["end"] = time.time() if end_time is None else float(end_time)
    lines[target_idx] = json.dumps(target) + "\n"
    tmp_path = f"{sessions_file}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
        os.replace(tmp_path, sessions_file)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return False
    return True


def clear_worker_task_files(run_dir: str) -> int:
    """Remove worker markers that make the monitor treat a run as active."""
    removed = 0
    if not run_dir:
        return removed
    for path in glob.glob(os.path.join(run_dir, "worker_*_task.json")):
        try:
            os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


def clear_resume_active_lock(run_dir: str) -> bool:
    """Remove the sentinel while the caller holds the per-run guard."""
    if not run_dir:
        return False
    path = os.path.join(run_dir, RESUME_ACTIVE_LOCK_NAME)
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def mark_run_inactive(
    run_dir: str,
    *,
    session_id: str | None = None,
    end_time: float | None = None,
    clear_worker_markers: bool = False,
) -> RunInactiveResult:
    """Close an interrupted run session and optionally clear worker markers."""
    guard_fd = _try_acquire_run_guard(run_dir)
    if guard_fd is None:
        return RunInactiveResult(
            session_closed=False,
            worker_markers_removed=0,
            resume_lock_removed=False,
            run_active=True,
        )
    try:
        session_closed = close_open_session(
            run_dir,
            session_id=session_id,
            end_time=end_time,
        )
        removed = clear_worker_task_files(run_dir) if clear_worker_markers else 0
        lock_removed = clear_resume_active_lock(run_dir)
        return RunInactiveResult(
            session_closed=session_closed,
            worker_markers_removed=removed,
            resume_lock_removed=lock_removed,
            run_active=False,
        )
    finally:
        _release_run_guard(guard_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mark an interrupted OSWorld run session inactive."
    )
    parser.add_argument("run_dir")
    parser.add_argument("--session-id", default="")
    parser.add_argument("--clear-worker-markers", action="store_true")
    args = parser.parse_args(argv)

    result = mark_run_inactive(
        args.run_dir,
        session_id=args.session_id,
        clear_worker_markers=args.clear_worker_markers,
    )
    print(
        json.dumps(
            {
                "session_closed": result.session_closed,
                "worker_markers_removed": result.worker_markers_removed,
                "resume_lock_removed": result.resume_lock_removed,
                "run_active": result.run_active,
            },
            separators=(",", ":"),
        )
    )
    return 2 if result.run_active else 0


if __name__ == "__main__":
    raise SystemExit(main())
