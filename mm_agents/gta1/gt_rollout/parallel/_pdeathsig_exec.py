"""Exec a command after asking Linux to terminate it with its parent."""

from __future__ import annotations

import ctypes
import os
import signal
import sys


PR_SET_PDEATHSIG = 1


def _set_parent_death_signal(expected_parent_pid: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    rc = libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
    if rc != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))
    if os.getppid() != expected_parent_pid:
        os.kill(os.getpid(), signal.SIGTERM)
        raise SystemExit(128 + signal.SIGTERM)


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(
            "usage: _pdeathsig_exec.py <expected-parent-pid> <command> [args...]",
            file=sys.stderr,
        )
        return 2
    try:
        expected_parent_pid = int(argv[1])
    except ValueError:
        print(f"invalid parent pid: {argv[1]}", file=sys.stderr)
        return 2

    try:
        _set_parent_death_signal(expected_parent_pid)
    except Exception:
        # Do not break host commands on systems where prctl is unavailable.
        pass

    os.execvp(argv[2], argv[2:])
    return 127


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
