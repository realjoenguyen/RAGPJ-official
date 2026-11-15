"""Persistent CDP network-idle tracking for browser settle."""

from __future__ import annotations

import logging
import os
import sys
import time
from typing import Callable, Optional

from desktop_env.controllers.browser.cdp import (
    active_tab_is_loading,
    active_window_is_browser,
)
from desktop_env.controllers.cdp_utils import _resolve_cdp_host

logger = logging.getLogger("desktopenv.experiment")

# NetworkIdleTracker tunables. INIT_WAIT_S is how long we wait for the FIRST
# request after opening the tracker before declaring "action triggered no
# navigation" -- covers the Chrome event-loop delay between xdotool Enter
# and the resulting ``requestWillBeSent``. IDLE_QUIET_S is how long the
# network must stay at 0 in-flight requests (after activity was seen) to
# count as settled -- matches Chrome's own ``networkAlmostIdle`` threshold.
_NETWORK_IDLE_INIT_WAIT_S: float = float(
    os.environ.get("GT_NETWORK_IDLE_INIT_WAIT_S", "0.5")
)
_NETWORK_IDLE_QUIET_S: float = float(os.environ.get("GT_NETWORK_IDLE_QUIET_S", "0.5"))
_NETWORK_IDLE_DRAIN_MAX_S: float = float(
    os.environ.get("GT_NETWORK_IDLE_DRAIN_MAX_S", "0.25")
)
_NETWORK_IDLE_DRAIN_MAX_MESSAGES: int = max(
    1, int(os.environ.get("GT_NETWORK_IDLE_DRAIN_MAX_MESSAGES", "200"))
)

# Enable CDP ``Page.lifecycleEvent`` subscription. Chrome's internal
# ``networkIdle`` / ``networkAlmostIdle`` lifecycle events fire when its
# own network tracker (same signal as the tab spinner) sees no in-flight
# requests for >=500ms -- a more authoritative "page is truly done" signal
# than manually counting Network.* events (our tracking misses requests
# that fired before the CDP attach). Covers SPA fetches (history.pushState
# + async XHR), MathJax/lazy sub-resource tails, and late analytics
# beacons uniformly. Orthogonal to the readyState OR-guard (which catches
# PDFium and other Chrome-internal rendering invisible to Network).
_USE_LIFECYCLE_EVENT: bool = os.environ.get(
    "GT_USE_LIFECYCLE_EVENT", "1"
).strip().lower() not in ("0", "false", "no", "off")


def _active_tab_is_loading(vm_ip: Optional[str], port: Optional[int]) -> Optional[bool]:
    """Use the legacy facade probe when tests or callers monkeypatch it."""
    facade = sys.modules.get("desktop_env.controllers.browser_loading")
    probe = getattr(facade, "active_tab_is_loading", active_tab_is_loading)
    return probe(vm_ip, port)


class NetworkIdleTracker:
    """Persistent CDP tracker that returns True while the active tab has
    in-flight ``Network.*`` activity, mirroring the signal Chrome itself
    uses to drive its URL-bar blue progress bar.

    Why this beats ``document.readyState``:

    * SPA navigations (Chrome Web Store, Google search autocomplete,
      GitHub's Turbo/pjax) keep readyState at ``"complete"`` throughout,
      but trigger ``Network.requestWillBeSent`` events.
    * One-shot polls can miss the entire loading window when the
      navigation starts and finishes between two poll ticks. A persistent
      CDP subscription buffers events from the moment we open, so we see
      everything that happened during the settle.

    State machine (read from ``is_loading``):

    * ``INIT``       — just opened; ``became_active`` still False.
                      Returns True for up to ``init_wait_s`` (action may
                      still be in Chrome's event loop, not yet dispatched
                      a request).
    * ``ACTIVE``     — at least one ``requestWillBeSent`` observed.
                      Returns True while ``pending > 0``.
    * ``IDLE``       — ``ACTIVE`` → 0 pending for ``idle_quiet_s``.
                      Returns False: stop extending the settle.
    * ``NEVER_START``— ``init_wait_s`` elapsed with no activity.
                      Returns False: action did not trigger any network.

    ``close()`` shuts down the WebSocket. ``adaptive_settle`` calls it via
    a finally block so callers don't have to juggle resource management.
    """

    def __init__(
        self,
        vm_ip: Optional[str],
        chromium_port: Optional[int],
        window_name_getter: Callable[[], Optional[str]],
        init_wait_s: float = _NETWORK_IDLE_INIT_WAIT_S,
        idle_quiet_s: float = _NETWORK_IDLE_QUIET_S,
        ready_state_poll_s: float = 1.0,
        use_lifecycle: bool = _USE_LIFECYCLE_EVENT,
        max_drain_s: float = _NETWORK_IDLE_DRAIN_MAX_S,
        max_drain_messages: int = _NETWORK_IDLE_DRAIN_MAX_MESSAGES,
    ):
        self._vm_ip = vm_ip
        self._port = chromium_port
        self._window_getter = window_name_getter
        self._init_wait_s = float(init_wait_s)
        self._idle_quiet_s = float(idle_quiet_s)
        # OR-guard: when the Network-events path would report "idle", also
        # query ``document.readyState`` to catch cases the Network domain
        # can't see — Chrome's PDFium plugin (PDF tabs), embedded Flash/
        # applet plugins, and any renderer work scheduled after fetch
        # completes. Rate-limited so the extra CDP hop doesn't balloon
        # settle cost. Set <= 0 to disable the OR-guard.
        self._ready_state_poll_s = float(ready_state_poll_s)
        self._use_lifecycle = bool(use_lifecycle)
        self._max_drain_s = float(max_drain_s)
        self._max_drain_messages = max(1, int(max_drain_messages))

        self._ws = None
        self._pending_req_ids: set = set()
        self._became_active: bool = False
        self._last_activity_time: float = 0.0
        self._opened_at: float = 0.0
        self._open_attempted: bool = False
        self._open_failed: bool = False
        self._next_msg_id: int = 1
        self._last_ready_state_check: float = 0.0
        self._cached_ready_state_loading: bool = False
        # Page.lifecycleEvent state. ``_lifecycle_network_idle`` is Chrome's
        # authoritative "all in-flight requests done ≥500ms" signal — when
        # True, we override ``_pending_req_ids`` / ``idle_quiet_s`` heuristics
        # and declare the page settled immediately. Reset by ``init`` /
        # ``frameStartedLoading`` events (new navigation starts).
        self._lifecycle_network_idle: bool = False
        self._frame_loading: bool = False

    def __call__(self) -> bool:
        return self.is_loading()

    def is_loading(self) -> bool:
        """Return True while the page is still loading by network-activity
        criteria, with a ``document.readyState`` OR-guard for cases the
        Network domain can't see (PDF/PDFium plugin, applet rendering).
        Safe to call repeatedly; the WebSocket opens lazily on the first
        call so the init window starts as close to action-time as possible.
        """
        if not self._open_attempted:
            # One-time active-window gate. Skip CDP entirely when the
            # foreground app isn't a browser — keeps tracker overhead to
            # zero for GIMP/LibreOffice/terminal steps.
            if not active_window_is_browser(self._window_getter):
                self._open_failed = True
                self._open_attempted = True
                return False
            self._open()

        if self._open_failed or self._ws is None:
            return False

        self._drain()

        now = time.time()
        elapsed = now - self._opened_at

        # Network-based decision first (fast path: already-drained events).
        _debug = os.environ.get("GT_BROWSER_LOADING_DEBUG", "0") == "1"
        _reason = ""
        _verdict: bool
        if not self._became_active:
            if elapsed < self._init_wait_s:
                _verdict = True
                _reason = f"init-wait ({elapsed:.2f}s<{self._init_wait_s})"
            else:
                network_says_loading = False
                _reason = "post-init, never-active"
                _verdict = None  # fall through to readyState
        elif self._frame_loading:
            # Chrome says the main frame is still loading. Most authoritative
            # "wait" signal — overrides even an empty ``_pending_req_ids`` set.
            _verdict = True
            _reason = "Page.frameStartedLoading (no frameStoppedLoading yet)"
        elif self._lifecycle_network_idle:
            # Chrome's own ``networkIdle`` lifecycle event fired → network
            # is truly quiet per Chrome's accounting (catches MathJax chunks,
            # SPA fetches, late analytics pixels our manual tracking may miss).
            network_says_loading = False
            _reason = "lifecycle:networkIdle"
            _verdict = None  # fall through to readyState check
        elif self._pending_req_ids:
            _verdict = True
            _reason = f"pending_req_ids={len(self._pending_req_ids)}"
        else:
            network_says_loading = (now - self._last_activity_time) < self._idle_quiet_s
            _reason = (
                f"idle_quiet (since_last_activity={now - self._last_activity_time:.2f}s "
                f"vs {self._idle_quiet_s}s)"
            )
            _verdict = None

        if _verdict is True:
            if _debug:
                logger.info("CDP-LOADING: is_loading=True — %s", _reason)
            return True
        if _verdict is False or network_says_loading:
            if _debug:
                logger.info(
                    "CDP-LOADING: network_says_loading=%s — %s",
                    network_says_loading,
                    _reason,
                )
            if network_says_loading:
                return True

        # Network says idle. OR-guard: document.readyState catches cases
        # Network can't see — Chrome's PDFium plugin (PDF tabs) renders
        # internally after the HTTP fetch completes. readyState stays
        # != "complete" during that window; the tab spinner visible in
        # Chrome's UI corresponds exactly to this state.
        rs_loading = self._check_ready_state_loading()
        if _debug:
            logger.info(
                "CDP-LOADING: is_loading=%s (network_reason=%s, readyState_loading=%s, "
                "frame_loading=%s, lifecycle_netidle=%s, pending_reqs=%d)",
                rs_loading,
                _reason,
                rs_loading,
                self._frame_loading,
                self._lifecycle_network_idle,
                len(self._pending_req_ids),
            )
        return rs_loading

    def _check_ready_state_loading(self) -> bool:
        """Rate-limited ``document.readyState != "complete"`` probe.
        Delegates to ``active_tab_is_loading`` (one-shot CDP call) with a
        ``ready_state_poll_s`` cache so frequent tracker polls don't each
        pay the full /json/list + WebSocket round-trip. Returns the cached
        verdict between checks.
        """
        if self._ready_state_poll_s <= 0:
            return False
        now = time.time()
        if now - self._last_ready_state_check < self._ready_state_poll_s:
            return self._cached_ready_state_loading
        self._last_ready_state_check = now
        verdict = _active_tab_is_loading(self._vm_ip, self._port)
        # None = CDP unreachable; treat as not-loading so a broken endpoint
        # can't extend the settle indefinitely (mirrors existing fallback).
        self._cached_ready_state_loading = (
            bool(verdict) if verdict is not None else False
        )
        return self._cached_ready_state_loading

    def close(self) -> None:
        """Idempotent WebSocket shutdown."""
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _open(self) -> None:
        self._open_attempted = True
        if not self._vm_ip or not self._port:
            self._open_failed = True
            return
        try:
            import json as _json
            import requests as _requests
            import websocket as _websocket  # type: ignore
        except ImportError:
            self._open_failed = True
            return
        host = _resolve_cdp_host(self._vm_ip)
        try:
            r = _requests.get(f"http://{host}:{self._port}/json/list", timeout=0.8)
            if r.status_code != 200:
                self._open_failed = True
                return
            pages = [p for p in r.json() if p.get("type") == "page"]
            if not pages:
                self._open_failed = True
                return
            page = pages[0]
            url = (page.get("url") or "").lower()
            if url.startswith("chrome://"):
                self._open_failed = True
                return
            ws_url = page.get("webSocketDebuggerUrl")
            if not ws_url:
                self._open_failed = True
                return
            ws = _websocket.create_connection(ws_url, timeout=1.0)
            # Short recv timeout: we poll in a non-blocking drain; the
            # WebSocketTimeoutException breaks the drain loop cleanly once
            # we've consumed all buffered events.
            ws.settimeout(0.02)
            ws.send(_json.dumps({"id": self._next_msg_id, "method": "Network.enable"}))
            self._next_msg_id += 1
            if self._use_lifecycle:
                # Enable Page domain + lifecycle events so Chrome will emit
                # its own ``networkIdle`` / ``networkAlmostIdle`` signals —
                # more authoritative than our manual request-ID accounting.
                ws.send(
                    _json.dumps(
                        {
                            "id": self._next_msg_id,
                            "method": "Page.enable",
                        }
                    )
                )
                self._next_msg_id += 1
                ws.send(
                    _json.dumps(
                        {
                            "id": self._next_msg_id,
                            "method": "Page.setLifecycleEventsEnabled",
                            "params": {"enabled": True},
                        }
                    )
                )
                self._next_msg_id += 1
            self._ws = ws
            self._opened_at = time.time()
            self._last_activity_time = self._opened_at
        except Exception:
            self._open_failed = True
            if self._ws is not None:
                try:
                    self._ws.close()
                except Exception:
                    pass
                self._ws = None

    def _drain(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            import json as _json
            import websocket as _websocket  # type: ignore
        except ImportError:
            return
        started_at = time.time()
        messages = 0
        while True:
            if self._max_drain_s > 0 and time.time() - started_at >= self._max_drain_s:
                return
            if messages >= self._max_drain_messages:
                return
            try:
                raw = ws.recv()
                messages += 1
            except _websocket.WebSocketTimeoutException:
                return
            except Exception:
                # Connection broken — stop draining; state stays as-is.
                # adaptive_settle will time out on extended_max_s if needed.
                self._open_failed = True
                try:
                    ws.close()
                except Exception:
                    pass
                self._ws = None
                return
            try:
                msg = _json.loads(raw)
            except Exception:
                continue
            method = msg.get("method")
            if method == "Network.requestWillBeSent":
                params = msg.get("params") or {}
                req_id = params.get("requestId")
                if req_id:
                    self._pending_req_ids.add(req_id)
                    self._became_active = True
                    self._last_activity_time = time.time()
                    # Chrome fires a new request → network is no longer idle.
                    # Without this reset, a prior ``networkIdle`` lifecycle
                    # event stays sticky and is_loading() returns False even
                    # while new in-flight requests exist (observed on
                    # da52d699/deec51c9 settle: pending_reqs=1 but tracker
                    # claimed idle). Chrome re-fires ``networkIdle`` once the
                    # new request completes and stays quiet for 500 ms.
                    self._lifecycle_network_idle = False
            elif method in (
                "Network.loadingFinished",
                "Network.loadingFailed",
            ):
                params = msg.get("params") or {}
                req_id = params.get("requestId")
                if req_id is not None:
                    self._pending_req_ids.discard(req_id)
                    self._last_activity_time = time.time()
            elif method == "Page.lifecycleEvent":
                # Chrome's own authoritative lifecycle states. ``networkIdle``
                # = 0 in-flight for 500ms (same signal as the tab spinner
                # turning off). ``init`` = new navigation started — reset
                # the idle flag so we wait for it to fire again.
                params = msg.get("params") or {}
                name = (params.get("name") or "").strip()
                if name == "networkIdle":
                    self._lifecycle_network_idle = True
                    self._last_activity_time = time.time()
                elif name in ("init", "firstPaint"):
                    self._lifecycle_network_idle = False
                    self._became_active = True
                    self._last_activity_time = time.time()
            elif method == "Page.frameStartedLoading":
                # New navigation in progress — Chrome's own "frame loading"
                # signal. Treat as activity, reset idle.
                self._lifecycle_network_idle = False
                self._frame_loading = True
                self._became_active = True
                self._last_activity_time = time.time()
            elif method == "Page.frameStoppedLoading":
                self._frame_loading = False
