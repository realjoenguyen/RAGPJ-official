"""Runtime adapter between monitor.main compatibility globals and cache_warmer."""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any

from main_compat import main_or_state_attr

if TYPE_CHECKING:
    from flask import Flask


DEFAULT_CONFIG_REFRESH_INTERVAL_S = 300
CACHE_WARMER_INTERVAL_S = 60


def cache_warmer_run_limit_from_env() -> int:
    try:
        return max(1, int(os.getenv("MONITOR_CACHE_WARMER_RUN_LIMIT", "3")))
    except (TypeError, ValueError):
        return 3


class MainCacheWarmerRuntime:
    """Build cache-warmer calls from monitor.main's compatibility namespace."""

    def __init__(
        self,
        namespace: MutableMapping[str, Any],
        *,
        default_config_cache: dict | None = None,
        run_limit: int,
    ) -> None:
        self._namespace = namespace
        self._default_config_cache = (
            default_config_cache if default_config_cache is not None else {}
        )
        self.run_limit = run_limit

    @property
    def default_config_cache(self) -> dict:
        return self._namespace.get("_default_config_cache", self._default_config_cache)

    def deps(self):
        """Build cache-warmer dependencies from main globals for test patching."""
        from cache_warmer import CacheWarmerDependencies

        namespace = self._namespace
        return CacheWarmerDependencies(
            get_default_config=namespace["get_default_config"],
            get_results_path=namespace["get_results_path"],
            get_latest_run_path=namespace["get_latest_run_path"],
            get_currently_running_tasks=namespace["get_currently_running_tasks"],
            get_cached_run_overview_payload=namespace[
                "_get_cached_run_overview_payload"
            ],
            store_cached_run_overview_payload=namespace[
                "_store_cached_run_overview_payload"
            ],
            get_all_tasks_status_brief_with_config=namespace[
                "get_all_tasks_status_brief_with_config"
            ],
            run_brief_cache=main_or_state_attr(namespace, "RUN_BRIEF_CACHE"),
            run_time_cache=main_or_state_attr(namespace, "RUN_TIME_CACHE"),
            run_time_aggregate_cache=main_or_state_attr(
                namespace, "RUN_TIME_AGGREGATE_CACHE"
            ),
            run_brief_cache_active_ttl=main_or_state_attr(
                namespace, "RUN_BRIEF_CACHE_ACTIVE_TTL"
            ),
            run_brief_cache_idle_ttl=main_or_state_attr(
                namespace, "RUN_BRIEF_CACHE_IDLE_TTL"
            ),
            run_time_cache_active_ttl=main_or_state_attr(
                namespace, "RUN_TIME_CACHE_ACTIVE_TTL"
            ),
            run_time_cache_idle_ttl=main_or_state_attr(
                namespace, "RUN_TIME_CACHE_IDLE_TTL"
            ),
            run_time_aggregate_cache_active_ttl=main_or_state_attr(
                namespace, "RUN_TIME_AGGREGATE_CACHE_ACTIVE_TTL"
            ),
            run_time_aggregate_cache_idle_ttl=main_or_state_attr(
                namespace, "RUN_TIME_AGGREGATE_CACHE_IDLE_TTL"
            ),
        )

    def get_default_config_refreshable(self) -> dict:
        """get_default_config() with periodic refresh."""
        from cache_warmer import _get_default_config_refreshable

        return _get_default_config_refreshable(
            self._namespace["_cache_warmer_deps"](),
            self.default_config_cache,
            refresh_interval_s=DEFAULT_CONFIG_REFRESH_INTERVAL_S,
        )

    def get_run_cache_ttls(self, run_is_active: bool) -> tuple[int, int, int]:
        """Return cache TTLs for brief/time/aggregate payloads."""
        from cache_warmer import _get_run_cache_ttls

        return _get_run_cache_ttls(
            run_is_active, self._namespace["_cache_warmer_deps"]()
        )

    def get_latest_default_run_context(self) -> dict | None:
        """Resolve the latest run for the current default config, if available."""
        from cache_warmer import _get_latest_default_run_context

        return _get_latest_default_run_context(
            self._namespace["_cache_warmer_deps"](),
            self.default_config_cache,
        )

    def warm_recent_run_caches(
        self,
        flask_app: Flask,
        *,
        run_limit: int | None = None,
        no_googledrive: bool = True,
    ) -> bool:
        """Warm homepage caches for a recent window of default-config runs."""
        from cache_warmer import _invoke_cache_warm_endpoint, _warm_recent_run_caches

        return _warm_recent_run_caches(
            flask_app,
            self._namespace["_cache_warmer_deps"](),
            self.default_config_cache,
            run_limit=self.run_limit if run_limit is None else run_limit,
            no_googledrive=no_googledrive,
            invoke_cache_warm_endpoint_fn=_invoke_cache_warm_endpoint,
        )

    def warm_latest_run_caches(
        self,
        flask_app: Flask,
        *,
        no_googledrive: bool = True,
    ) -> bool:
        """Warm the homepage caches for the latest run of the default config."""
        from cache_warmer import _invoke_cache_warm_endpoint, _warm_latest_run_caches

        return _warm_latest_run_caches(
            flask_app,
            self._namespace["_cache_warmer_deps"](),
            self.default_config_cache,
            no_googledrive=no_googledrive,
            invoke_cache_warm_endpoint_fn=_invoke_cache_warm_endpoint,
        )

    def background_cache_warmer(
        self,
        flask_app: Flask,
        *,
        warm_interval: int = CACHE_WARMER_INTERVAL_S,
        no_googledrive: bool = True,
    ) -> None:
        """Periodically pre-compute homepage caches."""
        from cache_warmer import _background_cache_warmer

        _background_cache_warmer(
            flask_app,
            self._namespace["_warm_recent_run_caches"],
            warm_interval=warm_interval,
            no_googledrive=no_googledrive,
        )

    def should_start_cache_warmer(
        self, *, use_reloader: bool, is_reloader_child: bool
    ) -> bool:
        """Start the warmer only in the process that serves requests."""
        from cache_warmer import _should_start_cache_warmer

        return _should_start_cache_warmer(
            use_reloader=use_reloader,
            is_reloader_child=is_reloader_child,
        )
