"""Session path and browser URL helpers for DesktopEnv."""

from __future__ import annotations

import os
import re
import time
import uuid
from typing import Optional, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse


def _sanitize_cache_namespace(raw: str) -> str:
    """Keep cache namespace path-safe and readable."""
    ns = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip())
    return ns.strip("._") or "default"


def _resolve_cache_dir_base(
    cache_dir: str, cache_namespace: Optional[str]
) -> Tuple[str, str]:
    """
    Resolve an isolated cache root for one DesktopEnv instance.

    Priority:
    1) explicit cache_namespace argument
    2) OSWORLD_CACHE_NAMESPACE env var
    3) auto-generated per-session namespace
    """
    base = os.path.abspath(cache_dir)
    raw_ns = (
        cache_namespace
        if cache_namespace is not None
        else os.getenv("OSWORLD_CACHE_NAMESPACE")
    )
    if raw_ns is None:
        raw_ns = f"session_{int(time.time())}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        # Nest auto-generated sessions under a sessions/ subdirectory
        # to keep cache/ clean (download caches live at the top level).
        base = os.path.join(base, "sessions")
    ns = _sanitize_cache_namespace(raw_ns)
    return os.path.join(base, ns), ns


def _resolve_result_dir_base(result_dir: str, run_id: Optional[str]) -> Tuple[str, str]:
    """
    Resolve a per-run result root for VM-fetched artifacts.

    Priority:
    1) explicit run_id argument
    2) OSWORLD_RUN_ID env var
    3) auto-generated per-session run id

    Unlike the cache directory, this directory is never shared across runs -
    each invocation writes into its own subdir so concurrent workers running
    the same task_id do not clobber each other's VM-fetched files.
    """
    base = os.path.abspath(result_dir)
    # Treat an empty-string OSWORLD_RUN_ID the same as unset (e.g. `VAR= python ...`)
    # so we fall through to auto-generate rather than sanitizing "" to "default".
    raw = run_id if run_id is not None else (os.getenv("OSWORLD_RUN_ID") or None)
    if raw is None:
        raw = f"{time.strftime('%Y_%m_%d@%H%M%S')}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        # Mirror the cache resolver: nest auto-generated runs under sessions/
        # so explicit-run_id directories stay at the top level of tmp/.
        base = os.path.join(base, "sessions")
    safe = _sanitize_cache_namespace(raw)
    return os.path.join(base, safe), safe


def with_novnc_defaults(url: str, password: Optional[str]) -> str:
    """
    Ensure noVNC starts with Local Scaling by default.

    noVNC uses `resize=scale` for local scaling (vs `resize=remote`).
    Existing query values win so provider-specific URLs can override defaults.
    """
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.setdefault("resize", "scale")
    query.setdefault("reconnect", "true")
    query.setdefault("autoconnect", "true")
    if password:
        query.setdefault("password", quote(password, safe=""))
    new_q = urlencode(query, doseq=True)
    return urlunparse(parsed._replace(query=new_q))
