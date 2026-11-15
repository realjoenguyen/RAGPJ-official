"""Browser loading helpers used by GT-rollout settle logic."""

from __future__ import annotations

from desktop_env.controllers.browser_loading import (
    BROWSER_EXTENDED_SETTLE_MAX_S,
    browser_is_still_loading as _shared_browser_is_still_loading,
)


def _browser_is_still_loading(agent) -> bool:
    """Agent-bound one-shot readyState/network-loading poll.

    Kept for diagnostic callers. Production rollout settle uses
    ``_build_browser_loading_tracker`` so SPA fetches are observed via CDP.
    """
    controller = getattr(agent, "_controller", None)
    if controller is None:
        return False
    endpoint = getattr(agent, "_chromium_endpoint", None) or (None, None)
    if isinstance(endpoint, tuple) and len(endpoint) == 2:
        vm_ip, port = endpoint
    else:
        vm_ip, port = (None, None)
    return _shared_browser_is_still_loading(
        controller.get_active_window_name, vm_ip, port
    )


def _build_browser_loading_tracker(agent):
    """Return a NetworkIdleTracker for the agent VM/CDP endpoint, or None.

    ``adaptive_settle`` closes the tracker in its finally block, so callers
    only have to pass it as ``loading_check``.
    """
    controller = getattr(agent, "_controller", None)
    if controller is None:
        return None
    endpoint = getattr(agent, "_chromium_endpoint", None) or (None, None)
    if isinstance(endpoint, tuple) and len(endpoint) == 2:
        vm_ip, port = endpoint
    else:
        vm_ip, port = (None, None)
    if not vm_ip or not port:
        return None
    from desktop_env.controllers.browser_loading import NetworkIdleTracker

    return NetworkIdleTracker(vm_ip, port, controller.get_active_window_name)


def _prime_browser_loading_tracker(agent):
    """Open the CDP tracker before dispatching a browser action.

    The post-action settle can miss very fast request/frame-start events if
    it attaches only after the click or keypress. A primed tracker buffers
    those events for ``adaptive_settle``.
    """
    tracker = _build_browser_loading_tracker(agent)
    if tracker is None:
        return None
    try:
        tracker()
    except Exception:
        close = getattr(tracker, "close", None)
        if callable(close):
            close()
        return None
    if getattr(tracker, "_open_failed", False):
        close = getattr(tracker, "close", None)
        if callable(close):
            close()
        return None
    return tracker
