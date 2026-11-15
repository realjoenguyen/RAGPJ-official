#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OSWorld monitor — thin entry point.

All route handlers live in routes.py; business logic is split across
state.py, task_data.py, task_status.py, run_utils.py, model_args.py,
host_utils.py, and media.py.
"""
# ruff: noqa: E402

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flask import Flask

# ---------------------------------------------------------------------------
# Lightweight reload-watcher — MUST stay before all heavy imports.
#
# With werkzeug's run_simple(use_reloader=True), the parent process already
# has the full app loaded (Flask, task_status, routes …) before it forks the
# child, so both parent and child carry ~3-4 GB each.  Instead, we detect
# --reload here, before any imports, run a minimal stdlib watcher in the
# parent (~50 MB), and let only the child carry the full app.
# ---------------------------------------------------------------------------
import os as _os
import sys as _sys

_MONITOR_DIR = _os.path.dirname(_os.path.abspath(__file__))
if _MONITOR_DIR not in _sys.path:
    _sys.path.insert(0, _MONITOR_DIR)

if "--reload" in _sys.argv and _os.environ.get("WERKZEUG_RUN_MAIN") != "true":
    from reload_watcher import run_reload_watcher as _run_reload_watcher

    _run_reload_watcher(
        argv=_sys.argv,
        executable=_sys.executable,
        main_file=__file__,
    )
    _sys.exit(0)

del _os, _sys

from app_factory import (
    LazyMonitorApp as _LazyMonitorApp,
    app,
    as_list,
    create_app,
    get_app,
    intcomma,
    selection_decision_paragraphs,
)
from cache_warmer_runtime import (
    CACHE_WARMER_INTERVAL_S as _CACHE_WARMER_INTERVAL_S,
    DEFAULT_CONFIG_REFRESH_INTERVAL_S as _DEFAULT_CONFIG_REFRESH_INTERVAL_S,
    MainCacheWarmerRuntime,
    cache_warmer_run_limit_from_env,
)
from main_compat import (
    SERVER_PROCESS_EXPORTS as _SERVER_PROCESS_EXPORTS,
    SERVER_PROCESS_FUNCTION_EXPORTS as _SERVER_PROCESS_FUNCTION_EXPORTS,
    STATE_EXPORTS as _STATE_EXPORTS,
    _make_server_process_proxy,
    install_server_process_proxies,
    main_or_server_process_attr as _compat_main_or_server_process_attr,
    main_or_state_attr as _compat_main_or_state_attr,
    make_main_getattr,
    server_process_attr as _server_process_attr,
    state_attr as _state_attr,
)
from shutdown import (
    _fast_shutdown_enabled,
    _hard_exit_on_shutdown_signal,
    _install_fast_shutdown_signal_handlers,
)

__all__ = [
    "_CACHE_WARMER_INTERVAL_S",
    "_CACHE_WARMER_RUN_LIMIT",
    "_DEFAULT_CONFIG_REFRESH_INTERVAL_S",
    "_LazyMonitorApp",
    "_SERVER_PROCESS_EXPORTS",
    "_SERVER_PROCESS_FUNCTION_EXPORTS",
    "_STATE_EXPORTS",
    "_fast_shutdown_enabled",
    "_hard_exit_on_shutdown_signal",
    "_install_fast_shutdown_signal_handlers",
    "_make_server_process_proxy",
    "_server_process_attr",
    "_state_attr",
    "app",
    "as_list",
    "create_app",
    "get_app",
    "intcomma",
    "selection_decision_paragraphs",
]

__getattr__ = make_main_getattr(__name__)
install_server_process_proxies(globals())


def _main_or_server_process_attr(name: str):
    return _compat_main_or_server_process_attr(globals(), name)


def _main_or_state_attr(name: str):
    """Return a monkeypatched main attr when present, otherwise state.<name>."""
    return _compat_main_or_state_attr(globals(), name)


_default_config_cache: dict = {}  # {"cfg": ..., "ts": float}


def get_default_config(*args, **kwargs):
    from model_args import get_default_config as _get_default_config

    return _get_default_config(*args, **kwargs)


def _get_default_config_cache_clear() -> None:
    from model_args import get_default_config as _get_default_config

    _get_default_config.cache_clear()
    _default_config_cache.clear()


get_default_config.cache_clear = _get_default_config_cache_clear


def get_results_path(*args, **kwargs):
    from run_utils import get_results_path as _get_results_path

    return _get_results_path(*args, **kwargs)


def get_latest_run_path(*args, **kwargs):
    from run_utils import get_latest_run_path as _get_latest_run_path

    return _get_latest_run_path(*args, **kwargs)


def get_currently_running_tasks(*args, **kwargs):
    from run_utils import get_currently_running_tasks as _get_currently_running_tasks

    return _get_currently_running_tasks(*args, **kwargs)


def _get_cached_run_overview_payload(*args, **kwargs):
    from run_utils import (
        _get_cached_run_overview_payload as _run_utils_get_cached_payload,
    )

    return _run_utils_get_cached_payload(*args, **kwargs)


def _get_run_overview_cache_ttl(*args, **kwargs):
    from run_utils import _get_run_overview_cache_ttl as _run_utils_get_cache_ttl

    return _run_utils_get_cache_ttl(*args, **kwargs)


def _store_cached_run_overview_payload(*args, **kwargs):
    from run_utils import (
        _store_cached_run_overview_payload as _run_utils_store_cached_payload,
    )

    return _run_utils_store_cached_payload(*args, **kwargs)


def get_all_tasks_status_brief_with_config(*args, **kwargs):
    from task_status import (
        get_all_tasks_status_brief_with_config as _get_all_tasks_status_brief,
    )

    return _get_all_tasks_status_brief(*args, **kwargs)


_CACHE_WARMER_RUN_LIMIT = cache_warmer_run_limit_from_env()
_cache_warmer_runtime = MainCacheWarmerRuntime(
    globals(),
    default_config_cache=_default_config_cache,
    run_limit=_CACHE_WARMER_RUN_LIMIT,
)


def _cache_warmer_deps():
    """Build cache-warmer dependencies from main globals for easy test patching."""
    return _cache_warmer_runtime.deps()


def _get_default_config_refreshable() -> dict:
    """get_default_config() with periodic refresh."""
    return _cache_warmer_runtime.get_default_config_refreshable()


def _get_run_cache_ttls(run_is_active: bool) -> tuple[int, int, int]:
    """Return cache TTLs for brief/time/aggregate payloads."""
    return _cache_warmer_runtime.get_run_cache_ttls(run_is_active)


def _get_latest_default_run_context() -> dict | None:
    """Resolve the latest run for the current default config, if available."""
    return _cache_warmer_runtime.get_latest_default_run_context()


def _warm_recent_run_caches(
    flask_app: Flask,
    *,
    run_limit: int = _CACHE_WARMER_RUN_LIMIT,
    no_googledrive: bool = True,
) -> bool:
    """Warm homepage caches for a recent window of default-config runs."""
    return _cache_warmer_runtime.warm_recent_run_caches(
        flask_app, run_limit=run_limit, no_googledrive=no_googledrive
    )


def _warm_latest_run_caches(flask_app: Flask, *, no_googledrive: bool = True) -> bool:
    """Warm the homepage caches for the latest run of the default config."""
    return _cache_warmer_runtime.warm_latest_run_caches(
        flask_app, no_googledrive=no_googledrive
    )


def _background_cache_warmer(
    flask_app: Flask,
    *,
    warm_interval: int = _CACHE_WARMER_INTERVAL_S,
    no_googledrive: bool = True,
) -> None:
    """Periodically pre-compute homepage caches."""
    _cache_warmer_runtime.background_cache_warmer(
        flask_app, warm_interval=warm_interval, no_googledrive=no_googledrive
    )


def _should_start_cache_warmer(*, use_reloader: bool, is_reloader_child: bool) -> bool:
    """Start the warmer only in the process that serves requests."""
    return _cache_warmer_runtime.should_start_cache_warmer(
        use_reloader=use_reloader, is_reloader_child=is_reloader_child
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for the monitor entry point."""
    from cli_runtime import build_arg_parser

    return build_arg_parser(
        default_flask_port_fn=_main_or_server_process_attr("_default_flask_port"),
        safe_default_flask_port=_main_or_server_process_attr(
            "_SAFE_DEFAULT_FLASK_PORT"
        ),
    )


def _warn_missing_startup_paths() -> None:
    """Emit startup warnings for commonly required monitor paths."""
    from cli_runtime import warn_missing_startup_paths

    warn_missing_startup_paths(
        task_config_path=_state_attr("TASK_CONFIG_PATH"),
        examples_base_path=_state_attr("EXAMPLES_BASE_PATH"),
        results_base_path=_state_attr("RESULTS_BASE_PATH"),
    )


def _resolve_runtime_options(args: argparse.Namespace) -> tuple[str, int, bool, bool]:
    """Resolve runtime options from CLI args and environment."""
    from cli_runtime import resolve_runtime_options

    return resolve_runtime_options(
        args,
        port_in_vm_pool_fn=_main_or_server_process_attr("_port_in_vm_pool"),
        vm_pool_bases=_main_or_server_process_attr("_VM_POOL_BASES"),
        safe_default_flask_port=_main_or_server_process_attr(
            "_SAFE_DEFAULT_FLASK_PORT"
        ),
        env_flag_fn=_main_or_server_process_attr("_env_flag"),
    )


def _start_cache_warmer_if_needed(
    flask_app: Flask,
    *,
    use_reloader: bool,
    is_reloader_child: bool,
) -> None:
    """Start the background cache-warmer thread in the serving process only."""
    from cli_runtime import start_cache_warmer_if_needed

    start_cache_warmer_if_needed(
        flask_app,
        use_reloader=use_reloader,
        is_reloader_child=is_reloader_child,
        should_start_cache_warmer_fn=_should_start_cache_warmer,
        background_cache_warmer_fn=_background_cache_warmer,
    )


def _run_monitor_server(flask_app: Flask, *, host: str, port: int, debug: bool) -> None:
    """Run the Flask app (always without internal reloader; --reload is handled by the parent watcher)."""
    from cli_runtime import run_monitor_server

    run_monitor_server(flask_app, host=host, port=port, debug=debug)


def main() -> int:
    """CLI entry point for the monitor web app."""
    args = _build_arg_parser().parse_args()
    _install_fast_shutdown_signal_handlers()
    _warn_missing_startup_paths()

    host, port, debug, replace_existing_on_port = _resolve_runtime_options(args)
    # --reload causes early exit in _run_reload_watcher() above; the server
    # child always arrives here without --reload, so use_reloader is always False.
    is_reloader_child = _main_or_server_process_attr("_is_reloader_child_process")()

    if _main_or_server_process_attr("_should_replace_existing_process_on_port")(
        use_reloader=False,
        replace_existing_on_port=replace_existing_on_port,
        is_reloader_child=is_reloader_child,
    ):
        print("Checking for existing listeners on port %d..." % port, flush=True)
        _main_or_server_process_attr("_replace_existing_listener_on_port")(port)

    port = _main_or_server_process_attr("_resolve_monitor_bind_port")(host, port)

    flask_app = get_app()
    _start_cache_warmer_if_needed(
        flask_app, use_reloader=False, is_reloader_child=is_reloader_child
    )

    # Replay pre-cache at startup disabled — replays are generated on demand
    # when the user clicks "Generate replay" in the task detail view.
    _run_monitor_server(flask_app, host=host, port=port, debug=debug)
    return 0


# ---------------------------------------------------------------------------
# __main__
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    raise SystemExit(main())
