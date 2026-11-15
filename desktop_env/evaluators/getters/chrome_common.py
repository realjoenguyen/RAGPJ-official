import json
import logging
import os
import platform
import re
import socket
import sqlite3
import time
from urllib.parse import unquote
from typing import Dict, Any, List
from urllib.parse import urlparse, parse_qs

import lxml.etree
import requests
from lxml.cssselect import CSSSelector
from lxml.etree import _Element
from contextlib import contextmanager
from playwright.sync_api import sync_playwright, expect, TimeoutError
from pydrive.auth import GoogleAuth
from pydrive.drive import GoogleDrive, GoogleDriveFileList, GoogleDriveFile

_accessibility_ns_map = {
    "st": "uri:deskat:state.at-spi.gnome.org",
    "attr": "uri:deskat:attributes.at-spi.gnome.org",
    "cp": "uri:deskat:component.at-spi.gnome.org",
    "doc": "uri:deskat:document.at-spi.gnome.org",
    "docattr": "uri:deskat:attributes.document.at-spi.gnome.org",
    "txt": "uri:deskat:text.at-spi.gnome.org",
    "val": "uri:deskat:value.at-spi.gnome.org",
    "act": "uri:deskat:action.at-spi.gnome.org",
}

logger = logging.getLogger("desktopenv.getters.chrome")

# Browser/interstitial titles that must never count as successful page content.
_CHROME_BLOCKED_PAGE_TITLE_MARKERS = (
    "access denied",
    "pardon our interruption",
    "access temporarily restricted",
    "chrome-error",
)


def _is_chrome_blocked_page_title(title: Any) -> bool:
    normalized_title = " ".join(str(title or "").casefold().split())
    return any(
        marker in normalized_title for marker in _CHROME_BLOCKED_PAGE_TITLE_MARKERS
    )


def _normalize_chrome_page_url(url: Any) -> str:
    """Normalize CDP/accessibility URLs for active-target matching."""
    return unquote(str(url or "")).strip().rstrip("/")


def _get_chrome_page_title_for_url(env, active_url: str):
    """Read title for active URL from Chrome's raw CDP target list.

    Raw HTTP keeps evaluator validation independent from Playwright's runtime
    attachment. Missing/unreadable targets return ``None`` so callers fail
    closed instead of parsing a URL that may belong to an interstitial.
    """
    host = _resolve_cdp_host(getattr(env, "vm_ip", ""))
    port = getattr(env, "chromium_port", None)
    if not host or not port or not active_url:
        return None
    try:
        response = requests.get(
            f"http://{host}:{port}/json/list",
            timeout=10,
            proxies={"http": None, "https": None},
        )
        if response.status_code != 200:
            return None
        targets = response.json()
    except Exception as err:
        logger.debug("Could not read Chrome page title over CDP: %s", err)
        return None
    if not isinstance(targets, list):
        return None
    expected_url = _normalize_chrome_page_url(active_url)
    matching_titles = []
    for target in targets:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        if _normalize_chrome_page_url(target.get("url")) != expected_url:
            continue
        title = target.get("title")
        matching_titles.append(title if isinstance(title, str) else None)
    if len(matching_titles) != 1:
        if matching_titles:
            logger.warning(
                "Ambiguous Chrome CDP title lookup for %s: %d matching targets",
                active_url,
                len(matching_titles),
            )
        return None
    title = matching_titles[0]
    return title if isinstance(title, str) and title.strip() else None


@contextmanager
def _safe_sync_playwright(max_retries: int = 3, retry_delay: float = 2.0):
    """Wrap sync_playwright() with retry on startup failure.

    Playwright 1.57+ can crash in __exit__ with ``'PlaywrightContextManager'
    object has no attribute '_playwright'`` when __enter__ fails.  This wrapper
    retries and surfaces the real error.
    """
    for attempt in range(1, max_retries + 1):
        cm = sync_playwright()
        try:
            pw = cm.__enter__()
            break
        except Exception as exc:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass
            if attempt < max_retries:
                logger.warning(
                    "sync_playwright() start failed (attempt %d/%d): %s — retrying in %.1fs",
                    attempt,
                    max_retries,
                    exc,
                    retry_delay,
                )
                time.sleep(retry_delay)
            else:
                raise RuntimeError(
                    f"sync_playwright() failed after {max_retries} attempts: {exc}"
                ) from exc
    try:
        yield pw
    finally:
        try:
            cm.__exit__(None, None, None)
        except Exception:
            pass


USE_CHROME_PAC_PROXY_MODE = os.getenv("OSWORLD_CHROME_PAC_PROXY_MODE", "1").lower() in (
    "1",
    "true",
    "yes",
)
if USE_CHROME_PAC_PROXY_MODE:
    # Must be the HTTP URL (served by the PAC server started in _proxy_setup):
    # Chrome on Linux silently ignores file:// PAC URLs, which would send this
    # relaunch DIRECT and break bot-protected task sites. Keep in sync with
    # PROXY_PAC_HTTP_URL in desktop_env/controllers/setup.py.
    CHROME_PROXY_FLAGS = (
        "--proxy-pac-url=http://127.0.0.1:18889/proxy_exclude_background.pac",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-domain-reliability",
        "--disable-sync",
        "--metrics-recording-only",
        "--no-first-run",
        "--disable-default-apps",
        "--safebrowsing-disable-auto-update",
    )
else:
    # Upstream/legacy behavior.
    CHROME_PROXY_FLAGS = ("--proxy-server=http://127.0.0.1:18888",)

"""
WARNING: 
1. Functions from this script assume that no account is registered on Chrome, otherwise the default file path needs to be changed.
2. The functions are not tested on Windows and Mac, but they should work.
"""


def _resolve_cdp_host(host: str) -> str:
    """Resolve hostnames to IPv4 for CDP endpoints.

    In some environments, CDP `/json/version` returns HTTP 500 when the Host
    header is a hostname (e.g. `vmhost1`) instead of an IP/localhost.
    """
    h = (host or "").strip()
    if not h or h in {"localhost", "127.0.0.1", "::1"}:
        return h
    try:
        socket.inet_aton(h)
        return h
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(h)
        # Playwright uses the URL host for the CDP Host header. If resolving a
        # cluster hostname to an IP, also bypass any ambient HTTP proxy for that
        # IP so /json/version is served by Chrome itself.
        for var in ("NO_PROXY", "no_proxy"):
            cur = (os.environ.get(var) or "").strip()
            parts = [p.strip() for p in cur.split(",") if p.strip()]
            if ip not in parts:
                parts.append(ip)
                os.environ[var] = ",".join(parts)
        return ip or h
    except Exception:
        return h


def _build_chrome_launch_command(
    env, is_arm: bool, extra_args: List[str] = None, log_prefix: str = ""
) -> List[str]:
    """
    Build a Chrome launch command for evaluator fallbacks.

    Ensure proxy is applied consistently for all chrome evaluation launch paths
    when env.current_use_proxy is enabled.
    """
    app = "chromium" if is_arm else "google-chrome"
    command: List[str] = [app, "--remote-debugging-port=1337"]
    if extra_args:
        command.extend(extra_args)

    use_proxy = bool(getattr(env, "current_use_proxy", False))
    if use_proxy:
        for flag in CHROME_PROXY_FLAGS:
            if flag not in command:
                command.append(flag)
        if log_prefix:
            if USE_CHROME_PAC_PROXY_MODE:
                logger.info(
                    "%s Using proxy PAC (background traffic excluded)", log_prefix
                )
            else:
                logger.info(
                    "%s Using proxy-server=127.0.0.1:18888 (upstream-compatible)",
                    log_prefix,
                )
    return command
