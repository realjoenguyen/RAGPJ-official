"""Lightweight stdlib-only reload watcher for the monitor entry point."""

from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping


def should_run_reload_watcher(
    argv: Iterable[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when the current process should act as the reload parent."""
    argv = sys.argv if argv is None else argv
    environ = os.environ if environ is None else environ
    return "--reload" in argv and environ.get("WERKZEUG_RUN_MAIN") != "true"


def _scan_python_mtimes(monitor_dir: pathlib.Path) -> dict[str, float]:
    """Return mtimes for monitor Python files, skipping bytecode caches."""
    mtimes: dict[str, float] = {}
    for path in monitor_dir.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        try:
            mtimes[str(path)] = path.stat().st_mtime
        except OSError:
            pass
    return mtimes


def _terminate_child(proc: subprocess.Popen, *, timeout_s: float = 5.0) -> None:
    """Terminate a child process, escalating when it ignores SIGTERM."""
    proc.terminate()
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()


def _changed_python_files(
    current: dict[str, float],
    previous: dict[str, float],
) -> list[str]:
    """Return paths whose Python-file mtime appeared, changed, or disappeared."""
    changed = [path for path, mtime in current.items() if previous.get(path) != mtime]
    changed.extend(path for path in previous if path not in current)
    return changed


def run_reload_watcher(
    *,
    argv: list[str] | None = None,
    executable: str | None = None,
    main_file: str,
) -> None:
    """Run a tiny parent process that restarts the monitor child on file changes."""
    argv = list(sys.argv if argv is None else argv)
    executable = executable or sys.executable
    main_path = pathlib.Path(main_file).resolve()
    monitor_dir = main_path.parent
    child_argv = [arg for arg in argv[1:] if arg != "--reload"]

    # --reload implies --debug; preserve that for the child.
    if "--debug" not in child_argv:
        child_argv.append("--debug")
    child_cmd = [executable, str(main_path)] + child_argv

    last = _scan_python_mtimes(monitor_dir)
    proc = subprocess.Popen(child_cmd)
    print(f" * Reload watcher active (watching {monitor_dir})", flush=True)

    def _shutdown(sig, frame):  # noqa: ANN001
        _terminate_child(proc)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        while True:
            time.sleep(2)
            current = _scan_python_mtimes(monitor_dir)
            changed = _changed_python_files(current, last)
            if changed:
                rel = os.path.relpath(changed[0], str(monitor_dir))
                print(f" * Detected change in {rel}, restarting...", flush=True)
                _terminate_child(proc)
                proc = subprocess.Popen(child_cmd)
                last = _scan_python_mtimes(monitor_dir)
    except KeyboardInterrupt:
        _terminate_child(proc)
