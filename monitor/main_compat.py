"""Compatibility exports kept for older monitor.main imports."""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any


STATE_EXPORTS = {
    "TASK_CONFIG_PATH",
    "EXAMPLES_BASE_PATH",
    "RESULTS_BASE_PATH",
    "RUN_BRIEF_CACHE",
    "RUN_BRIEF_CACHE_ACTIVE_TTL",
    "RUN_BRIEF_CACHE_IDLE_TTL",
    "RUN_TIME_CACHE",
    "RUN_TIME_CACHE_ACTIVE_TTL",
    "RUN_TIME_CACHE_IDLE_TTL",
    "RUN_TIME_AGGREGATE_CACHE",
    "RUN_TIME_AGGREGATE_CACHE_ACTIVE_TTL",
    "RUN_TIME_AGGREGATE_CACHE_IDLE_TTL",
}

SERVER_PROCESS_EXPORTS = {
    "_SAFE_DEFAULT_FLASK_PORT",
    "_VM_POOL_BASES",
    "_default_flask_port",
    "_env_flag",
    "_is_reloader_child_process",
    "_listener_pids_on_port",
    "_lookup_pids",
    "_monitor_process_pids",
    "_next_bindable_monitor_port",
    "_parse_pids_from_lines",
    "_pid_alive",
    "_port_fallback_enabled",
    "_port_in_vm_pool",
    "_port_is_bindable",
    "_replace_existing_listener_on_port",
    "_resolve_monitor_bind_port",
    "_should_replace_existing_process_on_port",
    "_signal_processes",
    "_terminate_processes_on_port",
    "_wait_for_port_release",
    "_wait_for_process_exit",
}

SERVER_PROCESS_FUNCTION_EXPORTS = SERVER_PROCESS_EXPORTS - {
    "_SAFE_DEFAULT_FLASK_PORT",
    "_VM_POOL_BASES",
}


def state_attr(name: str) -> Any:
    import state

    return getattr(state, name)


def server_process_attr(name: str) -> Any:
    import server_process

    return getattr(server_process, name)


def main_or_state_attr(namespace: MutableMapping[str, Any], name: str) -> Any:
    """Return a monkeypatched main attr when present, otherwise state.<name>."""
    if name in namespace:
        return namespace[name]
    return state_attr(name)


def main_or_server_process_attr(namespace: MutableMapping[str, Any], name: str) -> Any:
    """Return a monkeypatched main attr when present, otherwise server_process.<name>."""
    if name in namespace:
        return namespace[name]
    return server_process_attr(name)


def make_main_getattr(module_name: str):
    """Build the module-level __getattr__ used by monitor.main."""

    def _getattr(name: str) -> Any:
        if name in STATE_EXPORTS:
            return state_attr(name)
        if name in SERVER_PROCESS_EXPORTS:
            return server_process_attr(name)
        raise AttributeError(f"module {module_name!r} has no attribute {name!r}")

    return _getattr


def _make_server_process_proxy(name: str):
    def _proxy(*args, **kwargs):
        return server_process_attr(name)(*args, **kwargs)

    _proxy.__name__ = name
    _proxy.__doc__ = f"Lazy proxy for server_process.{name}."
    return _proxy


def install_server_process_proxies(namespace: MutableMapping[str, Any]) -> None:
    """Install lazy server_process function proxies into a module namespace."""
    for name in SERVER_PROCESS_FUNCTION_EXPORTS:
        namespace.setdefault(name, _make_server_process_proxy(name))
