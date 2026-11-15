"""Background cache pre-warming helpers for the monitor."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from run_utils import is_run_dir_entry, run_dir_entry_mtime

if TYPE_CHECKING:
    from flask import Flask


_DEFAULT_CONFIG_REFRESH_INTERVAL_S = 300
_CACHE_WARMER_INTERVAL_S = 60


def _env_flag(name: str, *, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class CacheWarmerDependencies:
    get_default_config: object
    get_results_path: object
    get_latest_run_path: object
    get_currently_running_tasks: object
    get_cached_run_overview_payload: object
    store_cached_run_overview_payload: object
    get_all_tasks_status_brief_with_config: object
    run_brief_cache: object
    run_time_cache: object
    run_time_aggregate_cache: object
    run_brief_cache_active_ttl: int
    run_brief_cache_idle_ttl: int
    run_time_cache_active_ttl: int
    run_time_cache_idle_ttl: int
    run_time_aggregate_cache_active_ttl: int
    run_time_aggregate_cache_idle_ttl: int


def _should_start_cache_warmer(*, use_reloader: bool, is_reloader_child: bool) -> bool:
    """Start the warmer only in the process that serves requests."""
    if not _env_flag("MONITOR_CACHE_WARMER", default=False):
        return False
    if not use_reloader:
        return True
    return is_reloader_child


def _invoke_cache_warm_endpoint(
    flask_app: Flask, endpoint_name: str, path: str
) -> None:
    """Call a Flask endpoint directly under a request context to populate caches."""
    view_func = flask_app.view_functions.get(endpoint_name)
    if view_func is None:
        raise KeyError(f"Endpoint '{endpoint_name}' is not registered")

    with flask_app.test_request_context(path):
        response = flask_app.make_response(view_func())
        response.get_data()


def _get_default_config_refreshable(
    deps: CacheWarmerDependencies,
    cache: dict,
    *,
    refresh_interval_s: int = _DEFAULT_CONFIG_REFRESH_INTERVAL_S,
) -> dict:
    """Return get_default_config() with periodic refresh."""
    now = time.time()
    cached = cache.get("ts", 0)
    if cache.get("cfg") and (now - cached) < refresh_interval_s:
        return cache["cfg"]

    cache_clear = getattr(deps.get_default_config, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()
    cfg = deps.get_default_config()
    cache["cfg"] = cfg
    cache["ts"] = now
    return cfg


def _get_run_cache_ttls(
    run_is_active: bool,
    deps: CacheWarmerDependencies,
) -> tuple[int, int, int]:
    """Return cache TTLs for brief/time/aggregate payloads."""
    if run_is_active:
        return (
            deps.run_brief_cache_active_ttl,
            deps.run_time_cache_active_ttl,
            deps.run_time_aggregate_cache_active_ttl,
        )
    return (
        deps.run_brief_cache_idle_ttl,
        deps.run_time_cache_idle_ttl,
        deps.run_time_aggregate_cache_idle_ttl,
    )


def _get_latest_default_run_context(
    deps: CacheWarmerDependencies,
    default_config_cache: dict,
) -> dict | None:
    """Resolve the latest run for the current default config, if available."""
    contexts = _get_recent_default_run_contexts(
        deps,
        default_config_cache,
        run_limit=1,
    )
    return contexts[0] if contexts else None


def _get_recent_default_run_contexts(
    deps: CacheWarmerDependencies,
    default_config_cache: dict,
    *,
    run_limit: int = 1,
) -> list[dict]:
    """Resolve recent run directories for the current default config."""
    if run_limit <= 0:
        return []

    cfg = _get_default_config_refreshable(deps, default_config_cache)
    action_space = cfg["action_space"]
    observation_type = cfg["observation_type"]
    model_name = cfg["model_name"]

    config_results_path = deps.get_results_path(
        action_space, observation_type, model_name
    )
    if not os.path.isdir(config_results_path):
        return []

    run_paths: list[tuple[float, str]] = []
    try:
        with os.scandir(config_results_path) as entries:
            for entry in entries:
                if entry.name.startswith(".") or not is_run_dir_entry(entry):
                    continue
                mtime = run_dir_entry_mtime(entry)
                run_paths.append((mtime, entry.path))
    except OSError:
        return []

    run_paths.sort(
        key=lambda item: (item[0], os.path.basename(item[1])),
        reverse=True,
    )

    return [
        {
            "action_space": action_space,
            "observation_type": observation_type,
            "model_name": model_name,
            "results_path": run_path,
            "run_id": os.path.basename(run_path),
        }
        for _, run_path in run_paths[:run_limit]
    ]


def _warm_latest_run_caches(
    flask_app: Flask,
    deps: CacheWarmerDependencies,
    default_config_cache: dict,
    *,
    no_googledrive: bool = True,
    invoke_cache_warm_endpoint_fn=_invoke_cache_warm_endpoint,
) -> bool:
    """Warm the homepage caches for the latest run of the default config."""
    return _warm_recent_run_caches(
        flask_app,
        deps,
        default_config_cache,
        run_limit=1,
        no_googledrive=no_googledrive,
        force_aggregate_refresh=True,
        invoke_cache_warm_endpoint_fn=invoke_cache_warm_endpoint_fn,
    )


def _warm_recent_run_caches(
    flask_app: Flask,
    deps: CacheWarmerDependencies,
    default_config_cache: dict,
    *,
    run_limit: int = 1,
    no_googledrive: bool = True,
    force_aggregate_refresh: bool = False,
    invoke_cache_warm_endpoint_fn=_invoke_cache_warm_endpoint,
) -> bool:
    """Warm homepage caches for a recent window of default-config runs."""
    run_contexts = _get_recent_default_run_contexts(
        deps,
        default_config_cache,
        run_limit=run_limit,
    )
    if not run_contexts:
        return False

    first_context = run_contexts[0]
    action_space = first_context["action_space"]
    observation_type = first_context["observation_type"]
    model_name = first_context["model_name"]
    no_googledrive = bool(no_googledrive)

    # Warm the sidebar "available runs" list once so first page load doesn't
    # pay the full NFS scan (one walk per run_* dir).
    try:
        invoke_cache_warm_endpoint_fn(
            flask_app,
            "api_available_runs",
            "/api/available-runs?"
            + urlencode(
                {
                    "action_space": action_space,
                    "observation_type": observation_type,
                    "model_name": model_name,
                    "summary": "0",
                }
            ),
        )
        invoke_cache_warm_endpoint_fn(
            flask_app,
            "api_available_runs",
            "/api/available-runs?"
            + urlencode(
                {
                    "action_space": action_space,
                    "observation_type": observation_type,
                    "model_name": model_name,
                    "summary": "1",
                    "summary_limit": str(run_limit),
                }
            ),
        )
    except Exception as e:
        print(f"[cache-warmer] available-runs warm failed: {e}", flush=True)

    for run_context in run_contexts:
        _warm_run_context_caches(
            flask_app,
            deps,
            run_context,
            no_googledrive=no_googledrive,
            force_aggregate_refresh=force_aggregate_refresh,
            invoke_cache_warm_endpoint_fn=invoke_cache_warm_endpoint_fn,
        )

    return True


def _warm_run_context_caches(
    flask_app: Flask,
    deps: CacheWarmerDependencies,
    run_context: dict,
    *,
    no_googledrive: bool,
    force_aggregate_refresh: bool = False,
    invoke_cache_warm_endpoint_fn=_invoke_cache_warm_endpoint,
) -> None:
    """Warm homepage caches for a single resolved run context."""
    action_space = run_context["action_space"]
    observation_type = run_context["observation_type"]
    model_name = run_context["model_name"]
    results_path = run_context["results_path"]
    run_id = run_context["run_id"]
    run_is_active = bool(deps.get_currently_running_tasks(results_path))

    # Compute TTLs once using already-known run_is_active, avoiding redundant
    # get_currently_running_tasks NFS calls from the request-path helper.
    brief_ttl, time_ttl, agg_ttl = _get_run_cache_ttls(run_is_active, deps)
    brief_cache_key = (
        action_space,
        observation_type,
        model_name,
        run_id,
        no_googledrive,
    )
    if (
        deps.get_cached_run_overview_payload(
            deps.run_brief_cache,
            brief_cache_key,
            brief_ttl,
            run_is_active=run_is_active,
        )
        is None
    ):
        brief_payload = deps.get_all_tasks_status_brief_with_config(
            action_space,
            observation_type,
            model_name,
            run_id,
            no_googledrive=no_googledrive,
        )
        deps.store_cached_run_overview_payload(
            deps.run_brief_cache,
            brief_cache_key,
            brief_ttl,
            brief_payload,
            run_is_active=run_is_active,
        )

    time_cache_key = (action_space, observation_type, model_name, run_id)
    if (
        deps.get_cached_run_overview_payload(
            deps.run_time_cache,
            time_cache_key,
            time_ttl,
            run_is_active=run_is_active,
        )
        is None
    ):
        invoke_cache_warm_endpoint_fn(
            flask_app,
            "api_running_time",
            "/api/running-time?"
            + urlencode(
                {
                    "action_space": action_space,
                    "observation_type": observation_type,
                    "model_name": model_name,
                    "run_id": run_id,
                    "force_refresh": "1",
                }
            ),
        )

    # The homepage requests since=latest; let the route resolve that to the
    # exact session timestamp and populate the matching aggregate cache key.
    aggregate_params = {
        "action_space": action_space,
        "observation_type": observation_type,
        "model_name": model_name,
        "run_id": run_id,
        "no_googledrive": "1" if no_googledrive else "0",
        "since": "latest",
    }
    if run_is_active or force_aggregate_refresh:
        aggregate_params["force_refresh"] = "1"

    invoke_cache_warm_endpoint_fn(
        flask_app,
        "api_running_time_aggregate",
        "/api/running-time-aggregate?" + urlencode(aggregate_params),
    )


def _background_cache_warmer(
    flask_app: Flask,
    warm_latest_run_caches_fn,
    *,
    warm_interval: int = _CACHE_WARMER_INTERVAL_S,
    no_googledrive: bool = True,
) -> None:
    """Periodically pre-compute homepage caches."""
    while True:
        try:
            warm_latest_run_caches_fn(flask_app, no_googledrive=no_googledrive)
        except Exception as e:
            print(f"[cache-warmer] error: {e}", flush=True)
        time.sleep(warm_interval)
