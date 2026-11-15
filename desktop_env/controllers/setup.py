import json
import logging
import os
import os.path
import platform
import re
import shlex
import shutil
import sqlite3
import socket
import tempfile
import time
import traceback
import uuid
from datetime import datetime, timedelta
from typing import Any, Union, Optional, Tuple
from typing import Dict, List
from urllib.parse import urlparse

import requests
import tldextract
from playwright.sync_api import sync_playwright, TimeoutError
from pydrive.auth import GoogleAuth
from pydrive.drive import GoogleDrive, GoogleDriveFile, GoogleDriveFileList
from requests_toolbelt.multipart.encoder import MultipartEncoder

from desktop_env.controllers.python import (
    PythonController,
    _stabilize_terminal_hotkey_command,
)
from desktop_env.controllers import host_recorder
from desktop_env.controllers.host_recorder import HostRecorder
from desktop_env.controllers.settle import _compute_dhash
from desktop_env.utils.url_utils import compare_urls
from desktop_env.providers.proxy_pool import (
    get_global_proxy_pool,
    init_proxy_pool,
    ProxyInfo,
)

import dotenv

from desktop_env.qga_policy import qga_allowed_for_current_mode

# Load environment variables from .env file
dotenv.load_dotenv()

# Suppress Node DeprecationWarning (e.g. url.parse) from Playwright/bundled Node driver
_node_opts = os.environ.get("NODE_OPTIONS", "")
if "--no-deprecation" not in _node_opts:
    os.environ["NODE_OPTIONS"] = (_node_opts + " --no-deprecation").strip()

PROXY_CONFIG_FILE = os.getenv(
    "PROXY_CONFIG_FILE", "evaluation_examples/settings/proxy/dataimpulse.json"
)  # Default proxy config file

# PAC file on VM: sends Chrome background traffic (optimization guide, updates, CDN) DIRECT
# so proxy is not charged for that traffic; all other traffic uses proxy 127.0.0.1:18888.
# IMPORTANT: Chrome on Linux silently ignores file:// PAC URLs (both managed-policy and
# CLI flag). We serve the PAC over HTTP on port 18889 so Chrome actually loads it.
PROXY_PAC_VM_PATH = "/dev/shm/osworld-pac/proxy_exclude_background.pac"
PROXY_PAC_HTTP_PORT = 18889  # Tiny HTTP server on VM serving the PAC file
PROXY_PAC_HTTP_URL = (
    f"http://127.0.0.1:{PROXY_PAC_HTTP_PORT}/proxy_exclude_background.pac"
)
CHROME_PROXY_POLICY_PATHS = (
    "/etc/opt/chrome/policies/managed/osworld_proxy_policy.json",
    "/etc/chromium/policies/managed/osworld_proxy_policy.json",
    "/etc/chromium-browser/policies/managed/osworld_proxy_policy.json",
)
# Managed policy forcing PAC routing for every Chrome instance (setup-launched,
# getter-relaunched, and manual). ProxySettings is the current policy; the legacy
# top-level ProxyMode/ProxyPacUrl keys are kept for older Chrome builds that
# predate ProxySettings. Chrome ignores whichever form it does not support.
CHROME_PROXY_POLICY_CONTENT = json.dumps(
    {
        "ProxyMode": "pac_script",
        "ProxyPacUrl": PROXY_PAC_HTTP_URL,
        "ProxyPacMandatory": True,
        "ProxySettings": {
            "ProxyMode": "pac_script",
            "ProxyPacUrl": PROXY_PAC_HTTP_URL,
            "ProxyPacMandatory": True,
        },
    }
)
# VM-side staging path for the policy file before sudo-installing it into the
# managed-policy directories (upload avoids shell-quoting the JSON).
CHROME_PROXY_POLICY_VM_TMP = "/tmp/osworld_proxy_policy.json"
CHROME_PROXY_SERVER_FLAG = "--proxy-server=http://127.0.0.1:18888"
CHROME_FULL_PROXY_TASK_IDS = frozenset(
    {
        # Formerly excluded bot-protected tasks. Do not apply cost-saving
        # bypasses here; a full residential proxy path is what made them load.
        "2888b4e6-5b47-4b57-8bf5-c73827890774",  # macys.com
        "47543840-672a-467d-80df-8f7c3b9788c9",  # budget.com
        "1704f00f-79e6-43a7-961b-cedd3724d5fd",  # rentalcars.com
        "82279c77-8fc6-46f6-9622-3ba96f61b477",  # cars.com
        "06fe7178-4491-4589-810f-2e2bc9502122",  # tripadvisor tab restore
        "b7895e80-f4d1-4648-bee0-4eb45a6f1fa8",  # tripadvisor hotel search
        "cabb3bae-cccb-41bd-9f5d-0f3a9fecd825",  # kohls.com
    }
)
CHROME_SCHOLAR_PROXY_TASK_IDS = frozenset(
    {
        "36037439-2044-4b50-b9d1-875b5a332143",  # corresponding-author Scholar page
        "58565672-7bfe-48ab-b828-db349231de6b",  # existing Scholar tab
        "5990457f-2adb-467b-a4af-5c857c92d762",  # Yann LeCun Scholar data
    }
)
# Bypass list: domains that stay DIRECT for ordinary proxy tasks to avoid
# unnecessary DataImpulse spend. Full-proxy tasks skip this entire list.
CHROME_PROXY_BYPASS_LIST = ";".join(
    [
        "*.gov",
        "*.rentalcars.com",
        "*.macys.com",
        "*.google.com",
        "*.gvt1.com",
        "*.gvt2.com",
        "*.gvt3.com",
        "optimizationguide-pa.googleapis.com",
        "safebrowsing.googleapis.com",
        "update.googleapis.com",
        "clients2.google.com",
        "clients4.google.com",
        "accounts.google.com",
        "content-autofill.googleapis.com",
        "translate.googleapis.com",
        "fonts.googleapis.com",
        "fonts.gstatic.com",
        "*.crashlytics.com",
        "*.ooklaserver.net",
        "*.speedtest.net",
        "*.ookla.com",
        "*.lura.live",
        "*.steamstatic.com",
        "m.media-amazon.com",
        "static.www.nfl.com",
        "*.fsy.nfl.com",
        "logr-data.nfl.com",
        "www.nba.com",
        "storyteller-assets.nba.com",
        "*.united.com",
        "*.2mdn.net",
        "*.innovid.com",
        "*.flashtalking.com",
        "*.apple.com",
        "*.huggingface.co",
        "*.hf.co",
        "*.pypi.org",
        "*.pythonhosted.org",
        "*.github.com",
        "*.github.io",
        "*.githubusercontent.com",
        "*.pytorch.org",
    ]
)
CHROME_PROXY_BYPASS_FLAG = f"--proxy-bypass-list={CHROME_PROXY_BYPASS_LIST}"


def task_uses_full_chrome_proxy(task_id: Optional[str]) -> bool:
    return str(task_id or "") in CHROME_FULL_PROXY_TASK_IDS


def task_uses_scholar_chrome_proxy(task_id: Optional[str]) -> bool:
    return str(task_id or "") in CHROME_SCHOLAR_PROXY_TASK_IDS


def task_uses_chrome_block_recovery(task_id: Optional[str]) -> bool:
    """Return whether post-navigation blocked-tab recovery is enabled.

    Scholar tasks use a narrower PAC policy than full-proxy tasks, but they
    still need the CDP-free challenge detection and sticky-session rotation
    path.  Keep this predicate separate from ``task_uses_full_chrome_proxy``
    so PAC routing and cost accounting remain unchanged for Scholar.
    """
    return task_uses_full_chrome_proxy(task_id) or task_uses_scholar_chrome_proxy(
        task_id
    )


# Background-suppression flags applied to ALL Chrome launches to minimize proxy cost.
# Every background request through DataImpulse costs money — suppress all of them.
# NOTE: --disable-blink-features=AutomationControlled and --test-type REMOVED 2026-04-11.
#   The infobar from the flag is itself a bot fingerprint signal for TripAdvisor/Akamai.
CHROME_ANTI_BOT_FLAGS = (
    "--simulate-outdated-no-au",
    "--remote-allow-origins=*",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--disable-sync",
    "--metrics-recording-only",
    "--no-first-run",
    "--disable-default-apps",
    "--safebrowsing-disable-auto-update",
    # Additional background traffic suppression (proxy cost savings).
    "--disable-breakpad",  # crash reporting
    "--disable-client-side-phishing-detection",  # phishing model downloads
    "--disable-features=OptimizationHints,MediaRouter,Translate,AutofillServerCommunication",
    "--disable-hang-monitor",
    "--no-pings",  # suppress <a ping=> beacon requests
    # Prevent WebRTC from leaking the real egress IP via STUN (UDP bypasses PAC).
    # TripAdvisor/Akamai correlate WebRTC IP vs HTTP IP — mismatch → "Access
    # temporarily restricted" even when HTTP traffic goes through DataImpulse.
    # Verified 2026-04-09: tripadvisor error page reported the host IP (campus)
    # while HTTP was correctly proxied.
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
)
CHROME_PROXY_PAC_FLAGS = (
    f"--proxy-pac-url={PROXY_PAC_HTTP_URL}",
    *CHROME_ANTI_BOT_FLAGS,
)
# Default is PAC mode: serves the PAC over HTTP (port 18889) so Chrome actually loads it.
# The PAC routes task-site traffic through tinyproxy → DataImpulse and keeps Chrome
# background traffic DIRECT. This is critical because some sites (e.g. .gov, kohls)
# work DIRECT but FAIL through DataImpulse, while others (tripadvisor, Google Search)
# need the residential proxy.
# Set OSWORLD_CHROME_PAC_PROXY_MODE=0 to route ALL traffic through proxy-server mode.
USE_CHROME_PAC_PROXY_MODE = os.getenv("OSWORLD_CHROME_PAC_PROXY_MODE", "1").lower() in (
    "1",
    "true",
    "yes",
)
CHROME_COMMAND_NAMES = {
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
}
HF_DIRECT_BYPASS_HOSTS = (
    "localhost",
    "127.0.0.1",
    "::1",
    "huggingface.co",
    ".huggingface.co",
    "hf.co",
    ".hf.co",
)

# No-proxy dict for requests.get() on the host when downloading from HuggingFace.
_DIRECT_CONNECTION_PROXIES = {"http": None, "https": None}


def _proxies_for_url(url: str) -> dict:
    """Return proxy dict for *requests*: bypass proxy for HuggingFace hosts."""
    hostname = urlparse(url).hostname or ""
    for pattern in HF_DIRECT_BYPASS_HOSTS:
        if pattern.startswith(".") and hostname.endswith(pattern):
            return _DIRECT_CONNECTION_PROXIES
        if hostname == pattern:
            return _DIRECT_CONNECTION_PROXIES
    return {}


PROXY_PAC_CONTENT = r"""function FindProxyForURL(url, host) {
  // DEFAULT DIRECT — most sites work better via campus NAT than through
  // DataImpulse's residential pool. Only route specific domains that are
  // known to block campus IPs through the residential proxy.
  //
  // This cost-saving PAC is used for ordinary proxy tasks. Bot-protected
  // task IDs use FULL_PROXY_PAC_CONTENT instead.
  //
  // Ad/analytics domains (doubleclick, googlesyndication, googleadservices,
  // google-analytics, googletagmanager, facebook.*) and generic Akamai CDNs
  // (akamaihd/akamaized) were REMOVED 2026-07-11: for ordinary tasks the main
  // page loads DIRECT, so proxying only the ad sub-resources created the very
  // page-IP/sub-resource-IP mismatch those rules were meant to avoid — and
  // billed every ordinary task's ad traffic to DataImpulse. TripAdvisor tasks
  // (the reason those rules existed) use FULL_PROXY_PAC_CONTENT.

  // --- TripAdvisor + its own sub-resource domains (incidental visits) ---
  // Akamai correlates page-load IP with sub-resource IPs; all TA domains must
  // share the proxy exit.
  if (shExpMatch(host, "*.tripadvisor.com") || host == "tripadvisor.com") return "PROXY 127.0.0.1:18888";
  if (shExpMatch(host, "*.tacdn.com")) return "PROXY 127.0.0.1:18888";
  if (shExpMatch(host, "*.tripadvisor.co.uk")) return "PROXY 127.0.0.1:18888";
  if (shExpMatch(host, "*.akstat.io")) return "PROXY 127.0.0.1:18888";

  // Incidental Scholar visits use the residential exit. The dedicated Scholar
  // task uses SCHOLAR_PROXY_PAC_CONTENT so challenge redirects share this exit.
  if (host == "scholar.google.com") return "PROXY 127.0.0.1:18888";
  if (host == "www.gstatic.com") return "PROXY 127.0.0.1:18888";

  // NBA store (task 9f3f70fc): Akamai blocks campus IPs under load (0/30 in
  // sensitive_urls.txt stress test); www.nba.com itself is fine DIRECT.
  if (host == "store.nba.com") return "PROXY 127.0.0.1:18888";

  return "DIRECT";
}
"""

SCHOLAR_PROXY_PAC_CONTENT = r"""function FindProxyForURL(url, host) {
  // Exact Scholar task: keep Scholar, its assets, and any google.com/sorry
  // challenge redirect on one sticky exit. Google currently redirects Scholar
  // challenges to www.google.com/sorry, while the omnibox hides the www prefix.
  // Chrome strips HTTPS paths before PAC evaluation, so routing must be
  // host-only. A task-specific managed default-search policy uses DuckDuckGo,
  // avoiding ordinary residential google.com/search requests.
  if (
    host == "google.com" ||
    host == "www.google.com" ||
    host == "scholar.google.com" ||
    host == "gstatic.com" ||
    shExpMatch(host, "*.gstatic.com")
  ) {
    return "PROXY 127.0.0.1:18888";
  }
  return "DIRECT";
}
"""

FULL_PROXY_PAC_CONTENT = r"""function FindProxyForURL(url, host) {
  // Full-proxy mode for external traffic. Keep loopback and plain local hosts
  // DIRECT so Chrome can fetch this PAC from 127.0.0.1 and use local services
  // without routing those requests back through tinyproxy.
  if (
    host == "localhost" ||
    host == "127.0.0.1" ||
    host == "::1" ||
    shExpMatch(host, "127.*") ||
    isPlainHostName(host)
  ) {
    return "DIRECT";
  }
  return "PROXY 127.0.0.1:18888";
}
"""


def chrome_proxy_pac_content_for_task(task_id: Optional[str]) -> str:
    """Return the stateless PAC policy required by one task."""
    if task_uses_full_chrome_proxy(task_id):
        return FULL_PROXY_PAC_CONTENT
    if task_uses_scholar_chrome_proxy(task_id):
        return SCHOLAR_PROXY_PAC_CONTENT
    return PROXY_PAC_CONTENT


logger = logging.getLogger("desktopenv.setup")
CTRL_S_HOTKEY_PATTERN = re.compile(
    r"""hotkey\(\s*['"](?:ctrl|control)['"]\s*,\s*['"]s['"]\s*\)""",
    flags=re.IGNORECASE,
)
EVAL_SAVE_EXTRA_WAIT_SECONDS = float(os.getenv("EVAL_SAVE_EXTRA_WAIT_SECONDS", "1.0"))

FILE_PATH = os.path.dirname(os.path.abspath(__file__))

init_proxy_pool(PROXY_CONFIG_FILE)  # initialize the global proxy pool

MAX_RETRIES = int(os.getenv("SETUP_CONNECT_MAX_RETRIES", "20"))
# Seconds between retries when connecting to VM port 5000.
SETUP_CONNECT_RETRY_INTERVAL = float(os.getenv("SETUP_CONNECT_RETRY_INTERVAL", "8"))
# Timeout (seconds) for each connection attempt to port 5000. Prevents each try from hanging 2+ min (OS default).
SETUP_CONNECT_TRY_TIMEOUT = float(os.getenv("SETUP_CONNECT_TRY_TIMEOUT", "15"))
# Delay (seconds) before the first connection attempt. VMs often need 60–120s after boot for the OSWorld
# server on port 5000 to be ready. In debug mode default to 5; otherwise 90. Increase to 90 or 120 if you see connection errors.
_setup_initial_delay_default = (
    "5" if os.getenv("OSWORLD_DEBUG_MODE", "0") == "1" else "60"
)
SETUP_CONNECT_INITIAL_DELAY = float(
    os.getenv("SETUP_CONNECT_INITIAL_DELAY", _setup_initial_delay_default)
)
# Extra delay after all setup steps complete (seconds). Useful to let apps/desktop settle
# before the first agent step (and thus first LLM action) begins. When
# SETUP_POST_SETUP_DELAY is unset, the delay is chosen per-task via
# post_setup_delays.post_setup_delay_for() (heavy tasks get 60s, others 10s).
_SETUP_POST_SETUP_DELAY_ENV = os.getenv("SETUP_POST_SETUP_DELAY")
from desktop_env.controllers.post_setup_delays import post_setup_delay_for  # noqa: E402

# Max total time (seconds) for connection retries; give up after this to avoid hanging.
# Reduced from 600 to 180: NIC reset post-loadvm prevents most hangs, so 3 min is
# enough for legitimate cold boots (60s initial + 120s retries). Override via env if needed.
SETUP_CONNECT_MAX_TIME_SEC = float(os.getenv("SETUP_CONNECT_MAX_TIME_SEC", "180"))

# CDP connection timeout (ms). Increase if remote Chrome is slow (e.g. high-latency or loaded VM).
CHROME_CDP_TIMEOUT_MS = int(os.getenv("CHROME_CDP_TIMEOUT_MS", "60000"))  # 60s
# First attempt can use a shorter timeout so we retry sooner when Chrome was just started (debug reuse).
# Set to 0 to use CHROME_CDP_TIMEOUT_MS for all attempts.
CHROME_CDP_FIRST_ATTEMPT_TIMEOUT_MS = int(
    os.getenv("CHROME_CDP_FIRST_ATTEMPT_TIMEOUT_MS", "45000")
)

# If set (e.g. "1", "true"), run Chrome cleanup (kill processes, clear locks) before CDP connect.
# Helps when Chrome is stuck or CDP times out; set when you see connect_over_cdp timeouts.
# Do NOT set to "1" in normal runs: cleanup kills Chrome and nothing restarts it in this setup, so CDP will always fail (socket hang up).
RUN_CHROME_CLEANUP_BEFORE_CDP = os.getenv(
    "RUN_CHROME_CLEANUP_BEFORE_CDP", ""
).lower() in ("1", "true", "yes")

# Wait for CDP HTTP endpoint to respond before calling Playwright (avoids "socket hang up" when Chrome is slow to bind).
CHROME_CDP_WAIT_ATTEMPTS = int(os.getenv("CHROME_CDP_WAIT_ATTEMPTS", "20"))
CHROME_CDP_WAIT_INTERVAL = float(os.getenv("CHROME_CDP_WAIT_INTERVAL", "5"))

# Extra seconds to wait after /json/version responds, before calling connect_over_cdp. Use 10–20 when
# Chrome was just restarted (e.g. debug reuse after kill) so it can finish profile/GPU init.
# In debug mode we default to 10s when unset; if still stuck, set to 15 or 20.
_chrome_post_ready_default = "5" if os.getenv("OSWORLD_DEBUG_MODE", "0") == "1" else "0"
CHROME_CDP_POST_READY_WAIT = float(
    os.getenv("CHROME_CDP_POST_READY_WAIT", _chrome_post_ready_default)
)

# Seconds to wait before the second CDP connect (close_tabs). Task 06fe7178 runs open_tabs (3 heavy sites)
# then close_tabs; Chrome is often still busy, so the second connect times out without a longer delay.
CHROME_CDP_DELAY_BEFORE_CLOSE_TABS = float(
    os.getenv("CHROME_CDP_DELAY_BEFORE_CLOSE_TABS", "2")
)

# Seconds to wait after opening each tab (before opening the next). Helps Chrome stay responsive when
# opening several heavy sites (e.g. task 06fe7178: lonelyplanet, airbnb, tripadvisor). Set to 5–15
# if the second CDP connect (close_tabs) often times out.
CHROME_OPEN_TABS_DELAY_SECONDS = float(os.getenv("CHROME_OPEN_TABS_DELAY_SECONDS", "2"))

# When opening these hosts we want the US version. If the site redirects to a regional domain
# (e.g. airbnb.com -> airbnb.ie), we force-navigate back to the US URL. Use the exact URL the
# evaluator expects (no query) so the address bar matches (e.g. https://www.airbnb.com).
# Map: requested netloc (lower) -> US canonical URL to use when we detect a different host.
CHROME_FORCE_US_DOMAIN_MAP = {
    "www.airbnb.com": "https://www.airbnb.com",
}

# Command to kill Chrome processes and remove lock files (used by _cleanup_chrome).
CHROME_CLEANUP_CMD = (
    "pkill -TERM -f 'chrome' 2>/dev/null; sleep 2; pkill -9 -f 'chrome' 2>/dev/null; "
    "rm -rf ~/.config/google-chrome/Singleton* 2>/dev/null; "
    "rm -rf ~/.config/chromium/Singleton* 2>/dev/null; "
    "rm -f ~/.config/google-chrome/Default/Session* 2>/dev/null; "
    "rm -f ~/.config/google-chrome/Default/Current* 2>/dev/null; "
    "rm -f ~/.config/chromium/Default/Session* 2>/dev/null; "
    "rm -f ~/.config/chromium/Default/Current* 2>/dev/null; "
    "rm -f ~/.config/google-chrome/Default/Last\\ Session 2>/dev/null; "
    "rm -f ~/.config/google-chrome/Default/Last\\ Tabs 2>/dev/null; "
    "rm -f ~/.config/chromium/Default/Last\\ Session 2>/dev/null; "
    "rm -f ~/.config/chromium/Default/Last\\ Tabs 2>/dev/null; "
    "rm -f ~/.config/google-chrome/Local\\ State 2>/dev/null; "
    "rm -f ~/.config/chromium/Local\\ State 2>/dev/null; "
    "true"
)


from contextlib import contextmanager


@contextmanager
def _safe_sync_playwright(max_retries: int = 3, retry_delay: float = 2.0):
    """Context manager wrapping sync_playwright() with retry on startup failure.

    Playwright 1.57+ declares ``self._playwright`` as a type annotation in
    ``__init__`` but only assigns it inside ``__enter__``.  If the greenlet
    handshake fails (transient subprocess/event-loop race), ``__exit__``
    crashes with ``'PlaywrightContextManager' object has no attribute
    '_playwright'``, masking the real error.  This wrapper retries the startup
    and surfaces the original exception when all attempts are exhausted.
    """
    for attempt in range(1, max_retries + 1):
        cm = sync_playwright()
        try:
            pw = cm.__enter__()
            break
        except Exception as exc:
            # Suppress the misleading __exit__ AttributeError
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


def _is_benign_recording_start_response(response_text: str) -> bool:
    """Treat reused in-VM recorders as a benign setup state, not a warning."""
    text = (response_text or "").strip()
    if not text:
        return False
    try:
        payload = json.loads(text)
    except Exception:
        payload = None
    if isinstance(payload, dict):
        message = str(payload.get("message") or "").strip().lower()
        if "already in progress" in message:
            return True
    return "recording is already in progress" in text.lower()


def _is_benign_setup_returncode(
    return_code: Optional[int], command_for_log: str
) -> bool:
    """Best-effort pkill cleanup can self-match the shell and report SIGTERM."""
    command = (command_for_log or "").strip()
    return return_code == -15 and "pkill -f" in command and "|| true" in command


def _chrome_force_us_url_if_redirected(
    requested_url: str, final_url: str
) -> Optional[str]:
    """If we requested a US canonical host but landed on a different host, return the US URL to use."""
    try:
        req = urlparse(requested_url)
        fin = urlparse(final_url)
        req_host = (req.hostname or "").lower()
        fin_host = (fin.hostname or "").lower()
        if req_host not in CHROME_FORCE_US_DOMAIN_MAP:
            return None
        if req_host == fin_host:
            return None
        # Same "site" but different TLD (e.g. airbnb.com requested, got airbnb.co.uk).
        # Use tldextract so multi-part suffixes (co.uk, com.au) are handled correctly.
        req_domain = tldextract.extract(req_host).domain
        fin_domain = tldextract.extract(fin_host).domain
        if req_domain != fin_domain:
            return None
        return CHROME_FORCE_US_DOMAIN_MAP[req_host]
    except Exception:
        return None


def _resolve_host_for_cdp(host: str) -> str:
    """
    Chrome DevTools may return HTTP 500 when the Host header is a hostname
    (e.g. "vmhost1") instead of an IP/localhost. Playwright uses the URL host
    for the Host header, so resolve hostnames to an IP for CDP.
    """
    h = (host or "").strip()
    if not h:
        return host
    if h in ("localhost", "127.0.0.1", "::1"):
        return h
    try:
        socket.inet_aton(h)
        return h  # already IPv4
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(h)
        # Some environments set HTTP(S)_PROXY but only whitelist hostnames in NO_PROXY.
        # Ensure the resolved IP bypasses proxies for CDP connects.
        for var in ("NO_PROXY", "no_proxy"):
            cur = (os.environ.get(var) or "").strip()
            parts = [p.strip() for p in cur.split(",") if p.strip()]
            if ip not in parts:
                parts.append(ip)
                os.environ[var] = ",".join(parts)
        return ip
    except Exception:
        return host


def _wait_for_chrome_cdp_ready(
    host: str,
    port: int,
    max_attempts: Optional[int] = None,
    retry_interval: Optional[float] = None,
    request_timeout: Optional[float] = None,
) -> None:
    """Wait for Chrome CDP endpoint before connecting with Playwright.

    Callers that need the normal startup behavior leave the optional bounds
    unset. Post-step recovery supplies a single short probe so a task whose
    Chrome has not launched yet does not pay the full startup wait.
    """
    cdp_host = _resolve_host_for_cdp(host)
    cdp_ready_url = f"http://{cdp_host}:{port}/json/version"
    last_error = "no response"
    attempts = (
        CHROME_CDP_WAIT_ATTEMPTS if max_attempts is None else max(1, int(max_attempts))
    )
    interval = (
        CHROME_CDP_WAIT_INTERVAL
        if retry_interval is None
        else max(0.0, float(retry_interval))
    )
    timeout = 10 if request_timeout is None else max(0.01, float(request_timeout))
    for wait_attempt in range(attempts):
        try:
            r = requests.get(
                cdp_ready_url,
                timeout=timeout,
                # Avoid proxy interference when connecting to VM-local CDP endpoints.
                proxies={"http": None, "https": None},
            )
            if r.status_code == 200:
                logger.info("CDP endpoint responded at attempt %d", wait_attempt + 1)
                return
            last_error = f"HTTP {r.status_code}"
        except requests.exceptions.RequestException as exc:
            last_error = str(exc)
        if wait_attempt < attempts - 1:
            logger.debug(
                "CDP not ready (attempt %d/%d), waiting %ss",
                wait_attempt + 1,
                attempts,
                interval,
            )
            time.sleep(interval)
    raise RuntimeError(
        f"Chrome CDP endpoint did not become ready at {cdp_ready_url} "
        f"after {attempts} attempts: {last_error}"
    )


def _connect_chrome_cdp(
    playwright,
    remote_debugging_url: str,
    first_attempt_timeout_ms: int,
    subsequent_timeout_ms: int,
    max_attempts: int = 15,
):
    """Connect to Chrome over CDP with retries. Returns browser or raises."""
    for attempt in range(max_attempts):
        timeout_ms = first_attempt_timeout_ms if attempt == 0 else subsequent_timeout_ms
        try:
            return playwright.chromium.connect_over_cdp(
                remote_debugging_url, timeout=timeout_ms
            )
        except Exception as e:
            if attempt < max_attempts - 1:
                logger.error(
                    "Attempt %d: Failed to connect, retrying. Error: %s",
                    attempt + 1,
                    e,
                )
                time.sleep(5)
            else:
                logger.error("Failed to connect after multiple attempts: %s", e)
                raise
    return None


def _setup_adaptive_settle(
    http_server: str,
    max_s: float = 60.0,
    interval: float = 5.0,
    consecutive: int = 3,
) -> Tuple[float, int]:
    """Post-setup adaptive settle: poll screenshots until `consecutive` in a row
    have identical dhash, or `max_s` elapses (hard cap).

    Slower interval (5s) than gt_rollout's 1s because setup-time UI changes
    (Chrome loads, GIMP splash, heavy animations) can briefly pause before
    continuing — a 1s lull would cause a false-positive stable reading.

    Returns (elapsed_s, checks).
    """
    _log = logging.getLogger("desktopenv.setup")
    t0 = time.monotonic()
    checks = 0
    stable_run: list = []  # rolling window of recent dhashes

    def _screenshot() -> Optional[bytes]:
        try:
            r = requests.get(http_server + "/screenshot", timeout=10)
            if r.status_code == 200 and r.content:
                return r.content
        except Exception:
            pass
        return None

    while (time.monotonic() - t0) < max_s:
        remaining = max_s - (time.monotonic() - t0)
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        ss = _screenshot()
        checks += 1
        if ss is None:
            stable_run.clear()
            continue
        h = _compute_dhash(ss)
        if h is None:
            stable_run.clear()
            continue
        if stable_run and stable_run[-1] != h:
            stable_run.clear()
        stable_run.append(h)
        _log.debug(
            "setup adaptive settle: check=%d stable_run=%d/%d hash=%s elapsed=%.1fs",
            checks,
            len(stable_run),
            consecutive,
            hex(h),
            time.monotonic() - t0,
        )
        if len(stable_run) >= consecutive:
            break

    elapsed = time.monotonic() - t0
    _log.info(
        "setup adaptive settle: done elapsed=%.1fs checks=%d stable_run=%d/%d",
        elapsed,
        checks,
        len(stable_run),
        consecutive,
    )
    return elapsed, checks


from desktop_env.controllers.setup_boot_methods import (
    reset_cache_dir as reset_cache_dir_impl,
    _wait_for_vm_connection as _wait_for_vm_connection_impl,
    _run_debug_reuse_cleanup as _run_debug_reuse_cleanup_impl,
    _ensure_vm_packages as _ensure_vm_packages_impl,
    _start_setup_recorder as _start_setup_recorder_impl,
    _save_setup_failure_recording as _save_setup_failure_recording_impl,
    setup as setup_impl,
)
from desktop_env.controllers.setup_file_methods import (
    _download_setup as _download_setup_impl,
    _upload_file_setup as _upload_file_setup_impl,
    _change_wallpaper_setup as _change_wallpaper_setup_impl,
    _tidy_desktop_setup as _tidy_desktop_setup_impl,
    _open_setup as _open_setup_impl,
    _cleanup_chrome as _cleanup_chrome_impl,
)
from desktop_env.controllers.setup_exec_methods import (
    _launch_setup as _launch_setup_impl,
    _configure_chrome_proxy_policy as _configure_chrome_proxy_policy_impl,
    _replace_screen_env_in_command as _replace_screen_env_in_command_impl,
    _command_to_log_string as _command_to_log_string_impl,
    _looks_like_ctrl_s_hotkey as _looks_like_ctrl_s_hotkey_impl,
    _stabilize_terminal_hotkey_in_setup_command as _stabilize_terminal_hotkey_in_setup_command_impl,
    _window_focus_matches_expected as _window_focus_matches_expected_impl,
    _get_focused_window_class as _get_focused_window_class_impl,
    _get_focused_window_title_for_logging as _get_focused_window_title_for_logging_impl,
    _list_vm_windows as _list_vm_windows_impl,
    _wmctrl_window_matches as _wmctrl_window_matches_impl,
    _execute_setup as _execute_setup_impl,
    _execute_with_verification_setup as _execute_with_verification_setup_impl,
    _command_setup as _command_setup_impl,
    _sleep_setup as _sleep_setup_impl,
    _act_setup as _act_setup_impl,
    _replay_setup as _replay_setup_impl,
)
from desktop_env.controllers.setup_window_methods import (
    _activate_window_setup as _activate_window_setup_impl,
    _close_window_setup as _close_window_setup_impl,
)
from desktop_env.controllers.setup_proxy_methods import (
    _proxy_teardown as _proxy_teardown_impl,
    _proxy_setup as _proxy_setup_impl,
)
from desktop_env.controllers.setup_tab_methods import (
    _chrome_open_tabs_setup as _chrome_open_tabs_setup_impl,
    _chrome_close_tabs_setup as _chrome_close_tabs_setup_impl,
    _chrome_inject_js_setup as _chrome_inject_js_setup_impl,
)
from desktop_env.controllers.setup_google_methods import (
    _googledrive_setup as _googledrive_setup_impl,
    _inject_google_cookies_via_oauth as _inject_google_cookies_via_oauth_impl,
    _auto_resolve_google_verification as _auto_resolve_google_verification_impl,
    _wait_for_human_google_login as _wait_for_human_google_login_impl,
    _login_setup as _login_setup_impl,
)
from desktop_env.controllers.setup_history_methods import (
    _update_browse_history_setup as _update_browse_history_setup_impl,
)


class SetupController:
    def __init__(
        self,
        vm_ip: str,
        server_port: int = 5000,
        chromium_port: int = 9222,
        vlc_port: int = 8080,
        vnc_port: int = 8006,
        cache_dir: str = "cache",
        client_password: str = "",
        screen_width: int = 1920,
        screen_height: int = 1080,
        provider_name: str = "",
        vm_tunnel_host: str = "",
        vm_host: Optional[str] = None,
    ):
        self.vm_ip: str = vm_ip
        self.server_port: int = server_port
        self.chromium_port: int = chromium_port
        self.vlc_port: int = vlc_port
        self.vnc_port: int = vnc_port
        self.vm_tunnel_host: str = vm_tunnel_host
        self.http_server: str = f"http://{vm_ip}:{server_port}"
        self.http_server_setup_root: str = f"http://{vm_ip}:{server_port}/setup"
        self.cache_dir: str = cache_dir
        self.use_proxy: bool = False
        self.client_password: str = client_password
        self.screen_width: int = screen_width
        self.screen_height: int = screen_height
        self.provider_name: str = provider_name
        self.task_id: Optional[str] = None  # set by DesktopEnv before setup()
        self._last_activate_window_name: Optional[str] = None
        self._last_activate_window_strict: bool = False
        self._last_activate_window_by_class: bool = False
        self._qga_client = None
        # _ensure_vm_packages costs 16-42s per task on cold VMs but the snapshot
        # already has xdotool/xclip/msttcorefonts baked in. Cache the first
        # successful check so we only pay it once per VM lifetime, not per task.
        self._vm_packages_checked: bool = False
        self._vm_host: Optional[str] = vm_host
        self._host_recorder: "Optional[HostRecorder]" = None

    def set_qga_client(self, qga_client) -> None:
        if not qga_allowed_for_current_mode():
            close = getattr(qga_client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            logger.info("Ignoring setup QGA client because GT rollout is not active.")
            return
        self._qga_client = qga_client

    # Setup action methods split from the previous monolithic controller.
    reset_cache_dir = reset_cache_dir_impl
    _wait_for_vm_connection = _wait_for_vm_connection_impl
    _run_debug_reuse_cleanup = _run_debug_reuse_cleanup_impl
    _ensure_vm_packages = _ensure_vm_packages_impl
    _start_setup_recorder = _start_setup_recorder_impl
    _save_setup_failure_recording = _save_setup_failure_recording_impl
    setup = setup_impl
    _download_setup = _download_setup_impl
    _upload_file_setup = _upload_file_setup_impl
    _change_wallpaper_setup = _change_wallpaper_setup_impl
    _tidy_desktop_setup = _tidy_desktop_setup_impl
    _open_setup = _open_setup_impl
    _cleanup_chrome = _cleanup_chrome_impl
    _launch_setup = _launch_setup_impl
    _configure_chrome_proxy_policy = _configure_chrome_proxy_policy_impl
    _replace_screen_env_in_command = _replace_screen_env_in_command_impl
    _command_to_log_string = _command_to_log_string_impl
    _looks_like_ctrl_s_hotkey = _looks_like_ctrl_s_hotkey_impl
    _stabilize_terminal_hotkey_in_setup_command = (
        _stabilize_terminal_hotkey_in_setup_command_impl
    )
    _window_focus_matches_expected = _window_focus_matches_expected_impl
    _get_focused_window_class = _get_focused_window_class_impl
    _get_focused_window_title_for_logging = _get_focused_window_title_for_logging_impl
    _list_vm_windows = _list_vm_windows_impl
    _wmctrl_window_matches = _wmctrl_window_matches_impl
    _execute_setup = _execute_setup_impl
    _execute_with_verification_setup = _execute_with_verification_setup_impl
    _command_setup = _command_setup_impl
    _sleep_setup = _sleep_setup_impl
    _act_setup = _act_setup_impl
    _replay_setup = _replay_setup_impl
    _activate_window_setup = _activate_window_setup_impl
    _close_window_setup = _close_window_setup_impl
    _proxy_teardown = _proxy_teardown_impl
    _proxy_setup = _proxy_setup_impl
    _chrome_open_tabs_setup = _chrome_open_tabs_setup_impl
    _chrome_close_tabs_setup = _chrome_close_tabs_setup_impl
    _chrome_inject_js_setup = _chrome_inject_js_setup_impl
    _googledrive_setup = _googledrive_setup_impl
    _inject_google_cookies_via_oauth = _inject_google_cookies_via_oauth_impl
    _auto_resolve_google_verification = _auto_resolve_google_verification_impl
    _wait_for_human_google_login = _wait_for_human_google_login_impl
    _login_setup = _login_setup_impl
    _update_browse_history_setup = _update_browse_history_setup_impl
