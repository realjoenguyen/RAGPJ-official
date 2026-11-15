"""Low-level Chrome DevTools Protocol browser helpers."""

from __future__ import annotations

import os
from typing import Callable, Optional, Tuple

from desktop_env.controllers.cdp_utils import _resolve_cdp_host

# Window-title substrings that classify the active window as a browser.
# Keep this list in one place so live and rollout agree on which windows
# trigger the extended CDP wait.
BROWSER_WINDOW_KEYWORDS: Tuple[str, ...] = (
    "chrome",
    "chromium",
    "google-chrome",
    "firefox",
)

# Optional phase-1 loading wait before the dhash stability loop. Default 0 s
# disables the standalone browser-loading wait; the dhash path still consults
# CDP loading state before it exits so browser steps stay bounded by the main
# adaptive-settle budget instead of paying an extra pre-wait.
BROWSER_EXTENDED_SETTLE_MAX_S: float = float(
    os.environ.get("GT_BROWSER_EXTENDED_SETTLE_MAX_S", "0.0")
)


def active_window_is_browser(
    window_name_getter: Callable[[], Optional[str]],
) -> bool:
    """True iff the active window title matches any of ``BROWSER_WINDOW_KEYWORDS``.

    ``window_name_getter`` is a no-arg callable that returns the current
    active window name (or None on failure). Passing a callable (instead
    of a raw string) lets callers plug in either the controller's fast
    HTTP endpoint or an ``xdotool`` subprocess without this module having
    to know about either.
    """
    try:
        name = (window_name_getter() or "").lower()
    except Exception:
        return False
    return any(k in name for k in BROWSER_WINDOW_KEYWORDS)


def active_tab_is_loading(
    vm_ip: Optional[str], chromium_port: Optional[int]
) -> Optional[bool]:
    """Query Chrome CDP ``document.readyState`` for the front-most tab.

    Returns True if state != "complete" (i.e. still ``"loading"`` or
    ``"interactive"`` — DOM parsed but sub-resources still fetching, e.g.
    arxiv MathJax/images), False when complete, or None on any failure
    (no endpoint, no tabs, websocket error). Callers treat None as
    "don't extend settle".

    ``chrome://`` internal pages (``chrome://settings``, ``chrome://newtab``,
    etc.) are force-treated as "not loading" regardless of readyState,
    because they often sit on ``"interactive"`` indefinitely and would
    otherwise cause unbounded extended waits.

    Kept for diagnostic callers; ``NetworkIdleTracker`` is the primary
    settle gate because readyState misses SPA fetches (history.pushState +
    XHR) and the brief loading window between one-shot polls.
    """
    if not vm_ip or not chromium_port:
        return None
    try:
        import json as _json
        import requests as _requests
        import websocket as _websocket  # type: ignore
    except ImportError:
        return None
    host = _resolve_cdp_host(vm_ip)
    try:
        r = _requests.get(f"http://{host}:{chromium_port}/json/list", timeout=0.8)
        if r.status_code != 200:
            return None
        pages = [p for p in r.json() if p.get("type") == "page"]
        if not pages:
            return None
        page = pages[0]
        url = (page.get("url") or "").lower()
        if url.startswith("chrome://"):
            return False
        ws_url = page.get("webSocketDebuggerUrl")
        if not ws_url:
            return None
        ws = _websocket.create_connection(ws_url, timeout=1.0)
        try:
            ws.send(
                _json.dumps(
                    {
                        "id": 1,
                        "method": "Runtime.evaluate",
                        "params": {"expression": "document.readyState"},
                    }
                )
            )
            resp = _json.loads(ws.recv())
        finally:
            ws.close()
        state = (resp.get("result") or {}).get("result", {}).get("value")
        if state is None:
            return None
        return state != "complete"
    except Exception:
        return None
def browser_is_still_loading(
    window_name_getter: Callable[[], Optional[str]],
    vm_ip: Optional[str],
    chromium_port: Optional[int],
) -> bool:
    """True iff the active window is a browser AND its front-most tab is
    currently loading (``document.readyState`` poll). A ``None`` from
    ``active_tab_is_loading`` (CDP unreachable) is treated as False so a
    broken endpoint never extends the settle indefinitely.

    Kept for diagnostic callers; for the actual adaptive_settle gate, use
    ``NetworkIdleTracker`` which tracks in-flight network requests and
    catches SPA fetches + loading-window races that this one-shot misses.
    """
    if not active_window_is_browser(window_name_getter):
        return False
    return bool(active_tab_is_loading(vm_ip, chromium_port))


# Virtual-key codes (Windows / CDP mapping) used by CDP Input.dispatchKeyEvent.
_CDP_KEY_ENTER = {
    "type": "keyDown",
    "windowsVirtualKeyCode": 13,
    "nativeVirtualKeyCode": 13,
    "key": "Enter",
    "code": "Enter",
    "text": "\r",
    "unmodifiedText": "\r",
}
_CDP_KEY_ENTER_UP = dict(_CDP_KEY_ENTER)
_CDP_KEY_ENTER_UP["type"] = "keyUp"


def dispatch_cdp_enter(
    vm_ip: Optional[str],
    chromium_port: Optional[int],
) -> Optional[bool]:
    """Dispatch an Enter keypress directly into Chrome via CDP
    ``Input.dispatchKeyEvent`` — bypassing X event queue / xdotool entirely.

    Diagnostic for the "xdotool XTEST → X-server → Chrome event queue race"
    hypothesis: if mismatches drop when we dispatch Enter via CDP (which
    delivers synthesised events directly into Chrome's WebContents),
    xdotool's XTEST path is implicated.

    Returns True on success, None if CDP unreachable / no real page. Silent
    on errors (diagnostic-only — never blocks the main flow).
    """
    if not vm_ip or not chromium_port:
        return None
    try:
        import json as _json
        import requests as _requests
        import websocket as _websocket  # type: ignore
    except ImportError:
        return None
    host = _resolve_cdp_host(vm_ip)
    try:
        r = _requests.get(f"http://{host}:{chromium_port}/json/list", timeout=0.8)
        if r.status_code != 200:
            return None
        pages = [p for p in r.json() if p.get("type") == "page"]
        if not pages:
            return None
        page = pages[0]
        url = (page.get("url") or "").lower()
        if url.startswith("chrome://"):
            return None
        ws_url = page.get("webSocketDebuggerUrl")
        if not ws_url:
            return None
        ws = _websocket.create_connection(ws_url, timeout=1.0)
        try:
            ws.send(
                _json.dumps(
                    {
                        "id": 1,
                        "method": "Input.dispatchKeyEvent",
                        "params": _CDP_KEY_ENTER,
                    }
                )
            )
            ws.settimeout(1.0)
            ws.recv()
            ws.send(
                _json.dumps(
                    {
                        "id": 2,
                        "method": "Input.dispatchKeyEvent",
                        "params": _CDP_KEY_ENTER_UP,
                    }
                )
            )
            ws.recv()
        finally:
            ws.close()
        return True
    except Exception:
        return None
