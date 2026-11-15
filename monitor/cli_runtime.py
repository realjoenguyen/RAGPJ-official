"""CLI and runtime startup helpers for the monitor entry point."""

from __future__ import annotations

import argparse
import os
import threading


def build_arg_parser(
    *,
    default_flask_port_fn,
    safe_default_flask_port: int,
) -> argparse.ArgumentParser:
    """Build the CLI parser for the monitor entry point."""
    parser = argparse.ArgumentParser(description="Run OSWorld monitor web app.")
    parser.add_argument(
        "--host",
        default=os.getenv("FLASK_HOST", "0.0.0.0"),
        help="Host to bind (default: FLASK_HOST or 0.0.0.0).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_flask_port_fn(),
        help=(
            f"Port to bind (default: FLASK_PORT or {safe_default_flask_port} — "
            "outside singularity VM hostfwd pools)."
        ),
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Auto-reload server when Python files change (dev mode).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable Flask debug mode.",
    )
    replace_group = parser.add_mutually_exclusive_group()
    replace_group.add_argument(
        "--replace-existing-on-port",
        dest="replace_existing_on_port",
        action="store_true",
        help="Terminate any existing listener on the target port before binding.",
    )
    replace_group.add_argument(
        "--no-replace-existing-on-port",
        dest="replace_existing_on_port",
        action="store_false",
        help="Do not terminate an existing listener on the target port before binding.",
    )
    parser.set_defaults(replace_existing_on_port=None)
    return parser


def warn_missing_startup_paths(
    *,
    task_config_path: str,
    examples_base_path: str,
    results_base_path: str,
) -> None:
    """Emit startup warnings for commonly required monitor paths."""
    if not os.path.isfile(task_config_path):
        print(f"Warning: Task config file does not exist: {task_config_path}")
    if not os.path.isdir(examples_base_path):
        print(f"Warning: Task examples directory does not exist: {examples_base_path}")
    if not os.path.isdir(results_base_path):
        print(f"Warning: Results directory does not exist: {results_base_path}")


def resolve_runtime_options(
    args: argparse.Namespace,
    *,
    port_in_vm_pool_fn,
    vm_pool_bases: tuple[int, ...],
    safe_default_flask_port: int,
    env_flag_fn,
) -> tuple[str, int, bool, bool]:
    """Resolve runtime options from CLI args and environment."""
    host = args.host
    port = args.port
    if port_in_vm_pool_fn(port):
        print(
            f"Warning: port {port} is inside a singularity VM hostfwd pool "
            f"(bases={vm_pool_bases}); a VM teardown may SIGTERM the monitor. "
            f"Consider FLASK_PORT={safe_default_flask_port}.",
            flush=True,
        )
    debug = bool(args.debug or args.reload or env_flag_fn("FLASK_DEBUG"))
    replace_existing_on_port = (
        args.replace_existing_on_port
        if args.replace_existing_on_port is not None
        else env_flag_fn("FLASK_REPLACE_EXISTING_ON_PORT", default=True)
    )
    return host, port, debug, replace_existing_on_port


def start_cache_warmer_if_needed(
    flask_app,
    *,
    use_reloader: bool,
    is_reloader_child: bool,
    should_start_cache_warmer_fn,
    background_cache_warmer_fn,
) -> None:
    """Start the background cache-warmer thread in the serving process only."""
    if not should_start_cache_warmer_fn(
        use_reloader=use_reloader,
        is_reloader_child=is_reloader_child,
    ):
        return

    threading.Thread(
        target=background_cache_warmer_fn,
        args=(flask_app,),
        daemon=True,
        name="monitor-cache-warmer",
    ).start()
    print("[cache-warmer] Background cache pre-warming thread started.", flush=True)


def run_monitor_server(flask_app, *, host: str, port: int, debug: bool) -> None:
    """Run the Flask app without Werkzeug's internal reloader."""
    flask_app.run(host=host, port=port, debug=debug, use_reloader=False, threaded=True)
