"""
Logging helper utilities for setting up colored formatters and file handlers.
"""

import fcntl
import logging
import os
import sys
import datetime
import multiprocessing
import re
from typing import List, Optional, Set, Tuple

from desktop_env.utils.logging_utils import (
    PacificTimeFormatter,
    create_simple_pacific_time_formatter,
)


def _clear_stdio_nonblock() -> None:
    # Some shells/ptys (VS Code terminal, crashed node, etc.) leave stdout/stderr
    # with O_NONBLOCK set. multiprocessing.Popen calls sys.stdout.flush() before
    # every fork; if the pipe is full the flush raises BlockingIOError and kills
    # the spawner mid-run. Clear the flag once at import time.
    for stream in (sys.stdout, sys.stderr):
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
        try:
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            if flags & os.O_NONBLOCK:
                fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
        except OSError:
            pass


_clear_stdio_nonblock()

# Log time / filename time:
# Use Pacific Time by default (matches Oregon/Pacific logs). Override with LOG_TIMEZONE.
_datetime_override = (os.getenv("OSWORLD_LOG_DATETIME_STR") or "").strip()
if _datetime_override:
    # Allows callers (e.g. batch runners) to deterministically choose log filenames and
    # avoid races with other concurrently running scripts.
    datetime_str: str = _datetime_override
else:
    try:
        from zoneinfo import ZoneInfo  # py3.9+

        _log_tz = ZoneInfo(os.getenv("LOG_TIMEZONE", "America/Los_Angeles"))
        datetime_str = datetime.datetime.now(tz=_log_tz).strftime("%Y_%m_%d@%H%M%S")
    except Exception:
        # Fallback: system local time if zoneinfo isn't available
        datetime_str = datetime.datetime.now().strftime("%Y_%m_%d@%H%M%S")


class ANSIColorFormatter(logging.Formatter):
    """Formatter that colors stdout log lines based on severity."""

    ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
    RESET = "\x1b[0m"
    COLORS = {
        logging.DEBUG: "\x1b[36m",  # cyan
        logging.INFO: "\x1b[32m",  # green
        logging.WARNING: "\x1b[33m",  # yellow
        logging.ERROR: "\x1b[31m",  # red
        logging.CRITICAL: "\x1b[41m\x1b[97m",  # white on red bg
    }
    FULL_LINE_COLORS = {
        logging.WARNING: "\x1b[33m",  # yellow
        logging.ERROR: "\x1b[31m",  # red
        logging.CRITICAL: "\x1b[41m\x1b[97m",  # white on red bg
    }

    def format(self, record: logging.LogRecord) -> str:
        original_levelname = record.levelname
        line_color = self.FULL_LINE_COLORS.get(record.levelno, "")
        level_color = self.COLORS.get(record.levelno, "")
        if level_color and not line_color:
            record.levelname = f"{level_color}{original_levelname}{self.RESET}"
        try:
            rendered = super().format(record)
        finally:
            record.levelname = original_levelname
        if line_color:
            return f"{line_color}{self.ANSI_ESCAPE_RE.sub('', rendered)}{self.RESET}"
        return rendered


class ANSIColorPacificFormatter(ANSIColorFormatter, PacificTimeFormatter):
    """Pacific-time timestamps + severity-colored stdout formatting."""

    pass


class _BestEffortHandlerMixin:
    _SUPPRESSED_STREAM_ERRORS = (
        BrokenPipeError,
        BlockingIOError,
        ValueError,
        OSError,
    )

    def handleError(self, record: logging.LogRecord) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, self._SUPPRESSED_STREAM_ERRORS):
            return
        super().handleError(record)

    def flush(self) -> None:
        try:
            super().flush()
        except self._SUPPRESSED_STREAM_ERRORS:
            return


class _BestEffortStreamHandler(_BestEffortHandlerMixin, logging.StreamHandler):
    """Console handler that drops broken stdout writes.

    This keeps worker shutdown from printing Python's internal logging
    traceback when a batch tee/stdout pipe is already unavailable.
    """

    pass


class _BestEffortFileHandler(_BestEffortHandlerMixin, logging.FileHandler):
    """File handler that treats transient log I/O failures as non-fatal."""

    pass


def _make_stream_handler_best_effort(handler: logging.Handler) -> None:
    """Patch inherited stream handlers so logging I/O errors stay non-fatal."""
    if getattr(handler, "_osworld_best_effort_handler", False):
        return
    if isinstance(handler, _BestEffortHandlerMixin):
        setattr(handler, "_osworld_best_effort_handler", True)
        return
    if not isinstance(handler, logging.StreamHandler):
        return

    original_flush = handler.flush
    original_handle_error = handler.handleError
    suppressed_errors = _BestEffortHandlerMixin._SUPPRESSED_STREAM_ERRORS

    def flush() -> None:
        try:
            original_flush()
        except suppressed_errors:
            return

    def handle_error(record: logging.LogRecord) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, suppressed_errors):
            return
        original_handle_error(record)

    handler.flush = flush
    handler.handleError = handle_error
    setattr(handler, "_osworld_best_effort_handler", True)


def prune_old_logs(
    logs_dir: str,
    max_log_files: int = 30,
    keep_paths: Optional[Set[str]] = None,
) -> int:
    """
    Best-effort: keep only the newest `max_log_files` *.log files in `logs_dir`.

    - Only considers files ending with ".log" (leaves .txt/.json/etc alone).
    - Never deletes `latest_run.log` or `latest_prompts.log`.
    - Never deletes any path in `keep_paths`.
    """
    try:
        logs_dir_abs = os.path.abspath(logs_dir)
        if not os.path.isdir(logs_dir_abs):
            return 0

        keep_paths_abs = {os.path.abspath(p) for p in (keep_paths or set())}
        always_keep_names = {"latest_run.log", "latest_prompts.log"}

        all_logs: List[Tuple[float, str, str]] = []
        deletable: List[Tuple[float, str]] = []
        with os.scandir(logs_dir_abs) as it:
            for entry in it:
                try:
                    if not entry.is_file():
                        continue
                    if not entry.name.endswith(".log"):
                        continue
                    st = entry.stat()
                    path_abs = os.path.abspath(entry.path)
                    all_logs.append((st.st_mtime, path_abs, entry.name))
                    if entry.name in always_keep_names or path_abs in keep_paths_abs:
                        continue
                    deletable.append((st.st_mtime, path_abs))
                except OSError:
                    # Ignore transient races (file deleted/changed mid-scan)
                    continue

        if len(all_logs) <= max_log_files:
            return 0

        # Oldest-first deletion among deletable logs only.
        deletable.sort(key=lambda x: (x[0], x[1]))
        to_delete = max(0, len(all_logs) - max_log_files)
        deleted = 0
        for _, path_abs in deletable[:to_delete]:
            try:
                os.remove(path_abs)
                deleted += 1
            except OSError:
                # Best-effort; skip files that can't be deleted (permissions, in-use, etc.)
                continue
        return deleted
    except Exception:
        return 0


def setup_logging(log_level: str = "INFO") -> logging.Logger:
    """
    Set up logging with file handlers and colored stdout formatter.

    Args:
        log_level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)

    Returns:
        Configured logger instance
    """
    logger = logging.getLogger()
    log_level_enum = getattr(logging, log_level.upper())
    logger.setLevel(log_level_enum)
    for handler in list(logger.handlers):
        _make_stream_handler_best_effort(handler)

    # Ensure logs dir exists
    os.makedirs("logs", exist_ok=True)
    logs_dir = os.path.abspath("logs")

    # Create file handlers
    file_handler = _BestEffortFileHandler(
        os.path.join(logs_dir, f"normal-{datetime_str}.log"), encoding="utf-8"
    )
    debug_handler = _BestEffortFileHandler(
        os.path.join(logs_dir, f"debug-{datetime_str}.log"), encoding="utf-8"
    )
    # Latest run log: overwritten each run for easy debugging (tail -f logs/latest_run.log)
    latest_run_handler = _BestEffortFileHandler(
        os.path.join(logs_dir, "latest_run.log"), mode="w", encoding="utf-8"
    )
    stdout_handler = _BestEffortStreamHandler(sys.stdout)

    file_handler.setLevel(logging.INFO)
    debug_handler.setLevel(logging.DEBUG)
    latest_run_handler.setLevel(logging.DEBUG)
    stdout_handler.setLevel(log_level_enum)

    # Create formatters
    stdout_formatter = ANSIColorPacificFormatter(
        fmt="\x1b[1;33m[%(asctime)s %(levelname)s \x1b[32m%(module)s/%(lineno)d-%(processName)s\x1b[1;33m] \x1b[0m%(message)s"
    )
    file_formatter = create_simple_pacific_time_formatter(
        fmt="[%(asctime)s %(levelname)s %(module)s/%(lineno)d-%(processName)s] %(message)s"
    )

    file_handler.setFormatter(file_formatter)
    debug_handler.setFormatter(file_formatter)
    latest_run_handler.setFormatter(file_formatter)
    stdout_handler.setFormatter(stdout_formatter)

    stdout_handler.addFilter(logging.Filter("desktopenv"))

    logger.addHandler(file_handler)
    logger.addHandler(debug_handler)
    logger.addHandler(latest_run_handler)
    logger.addHandler(stdout_handler)

    # Prune logs once in the parent process to avoid deleting files in-use by workers.
    if multiprocessing.current_process().name == "MainProcess":
        max_files = int(os.getenv("OSWORLD_MAX_LOG_FILES", "100"))
        keep = {
            os.path.join(logs_dir, f"normal-{datetime_str}.log"),
            os.path.join(logs_dir, f"debug-{datetime_str}.log"),
            os.path.join(logs_dir, "latest_run.log"),
        }
        prune_old_logs(logs_dir, max_log_files=max_files, keep_paths=keep)

    return logging.getLogger("desktopenv.experiment")
