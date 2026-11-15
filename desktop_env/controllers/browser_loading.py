"""Compatibility facade for browser loading and Chrome snapshot helpers.

Implementation lives in ``desktop_env.controllers.browser``. This module keeps
legacy imports stable for callers that still import from
``desktop_env.controllers.browser_loading``.
"""

from __future__ import annotations

from desktop_env.controllers.browser.cdp import (
    BROWSER_EXTENDED_SETTLE_MAX_S,
    BROWSER_WINDOW_KEYWORDS,
    active_tab_is_loading,
    active_window_is_browser,
    browser_is_still_loading,
    dispatch_cdp_enter,
)
from desktop_env.controllers.browser.chrome_snapshot import (
    drain_chrome_microtasks,
    kill_chrome_network_service,
    probe_chrome_timeticks,
    quiesce_chrome_for_savevm,
)
from desktop_env.controllers.browser.network_idle import NetworkIdleTracker

__all__ = [
    "BROWSER_EXTENDED_SETTLE_MAX_S",
    "BROWSER_WINDOW_KEYWORDS",
    "NetworkIdleTracker",
    "active_tab_is_loading",
    "active_window_is_browser",
    "browser_is_still_loading",
    "dispatch_cdp_enter",
    "drain_chrome_microtasks",
    "kill_chrome_network_service",
    "probe_chrome_timeticks",
    "quiesce_chrome_for_savevm",
]
