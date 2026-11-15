"""Fast monitor shutdown signal handling."""

from __future__ import annotations

import os


def _fast_shutdown_enabled() -> bool:
    value = os.getenv("MONITOR_FAST_SHUTDOWN", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _hard_exit_on_shutdown_signal(signum, _frame) -> None:
    """Exit without waiting for stuck request/cache-warmer thread pools."""
    try:
        import signal

        signame = signal.Signals(signum).name
    except Exception:
        signame = str(signum)
    print(f"\nReceived {signame}; exiting monitor immediately.", flush=True)
    os._exit(128 + int(signum))


def _install_fast_shutdown_signal_handlers() -> None:
    """Make Ctrl-C/SIGTERM bypass Python atexit joins for blocked I/O threads."""
    if not _fast_shutdown_enabled():
        return
    import signal

    signal.signal(signal.SIGINT, _hard_exit_on_shutdown_signal)
    signal.signal(signal.SIGTERM, _hard_exit_on_shutdown_signal)
