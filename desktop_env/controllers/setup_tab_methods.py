from __future__ import annotations

from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

from desktop_env.controllers.setup import *
from desktop_env.controllers.setup import (
    _DIRECT_CONNECTION_PROXIES,
    _chrome_force_us_url_if_redirected,
    _compute_dhash,
    _connect_chrome_cdp,
    _is_benign_recording_start_response,
    _is_benign_setup_returncode,
    _proxies_for_url,
    _resolve_host_for_cdp,
    _safe_sync_playwright,
    _setup_adaptive_settle,
    _stabilize_terminal_hotkey_command,
    _wait_for_chrome_cdp_ready,
)


# Bot-block page titles (Akamai family) rendered when the residential exit the
# DataImpulse sticky session landed on is flagged. Which exit a session draws is
# a lottery — rotation redraws it. Checked only for full-proxy tasks after the
# CDP-free tab open and after step settlement.
_CHROME_BLOCKED_TAB_TITLE_MARKERS = (
    "access denied",
    "access temporarily restricted",
    "pardon our interruption",
)
_CHROME_BLOCK_ROTATE_ATTEMPTS = int(
    os.getenv("OSWORLD_CHROME_BLOCK_ROTATE_ATTEMPTS", "3")
)
try:
    _CHROME_SCHOLAR_ROTATE_ATTEMPTS = min(
        3, max(1, int(os.getenv("OSWORLD_SCHOLAR_CHROME_ROTATE_ATTEMPTS", "2")))
    )
except (TypeError, ValueError):
    _CHROME_SCHOLAR_ROTATE_ATTEMPTS = 2
_CHROME_BLOCK_RELOAD_WAIT_S = float(
    os.getenv("OSWORLD_CHROME_BLOCK_RELOAD_WAIT_S", "12")
)
_CHROME_BLOCK_REPLACEMENT_WAIT_S = float(
    os.getenv("OSWORLD_CHROME_BLOCK_REPLACEMENT_WAIT_S", "15")
)
_CHROME_BLOCK_REPLACEMENT_POLL_S = float(
    os.getenv("OSWORLD_CHROME_BLOCK_REPLACEMENT_POLL_S", "0.5")
)
_CHROME_BLOCK_RECOVERY_STATE_ATTR = "_chrome_block_recovery_exhausted"
_CHROME_SCHOLAR_ROTATIONS_USED_ATTR = "_chrome_scholar_rotations_used"
_CHROME_SCHOLAR_ROTATION_TASK_ATTR = "_chrome_scholar_rotation_task_id"
_CHROME_SCHOLAR_CHALLENGE_HOSTS = frozenset(
    {"google.com", "www.google.com", "scholar.google.com"}
)
_CHROME_SCHOLAR_DESTINATION_HOST = "scholar.google.com"
_CHROME_SCHOLAR_TITLE_MARKERS = (
    "unusual traffic",
    "automated queries",
    "recaptcha",
    "not a robot",
)


def _chrome_list_page_targets(self):
    """List Chrome page targets via the raw /json/list endpoint.

    Deliberately avoids a Playwright CDP attach: attaching runs Runtime.enable,
    which Akamai/Cloudflare fingerprints detect. Reading the target list over
    plain HTTP leaves no in-page artifacts.

    Returns None when the listing itself failed — callers must NOT treat that
    as "no tabs" (a transient CDP disconnect right after a reload would
    otherwise read as recovery success while the tab is still blocked).
    """
    cdp_host = _resolve_host_for_cdp(self.vm_ip)
    try:
        response = requests.get(
            f"http://{cdp_host}:{self.chromium_port}/json/list",
            timeout=10,
            proxies={"http": None, "https": None},
        )
        if response.status_code != 200:
            logger.warning(
                "Blocked-tab check: /json/list returned status %s",
                response.status_code,
            )
            return None
        targets = response.json()
    except Exception as err:
        logger.warning("Blocked-tab check: could not list targets: %s", err)
        return None
    if not isinstance(targets, list):
        return None
    return [t for t in targets if isinstance(t, dict) and t.get("type") == "page"]


def _url_has_control_chars(url: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in str(url or ""))


def _scholar_challenge_url_parts(url: str):
    """Parse a Google/Scholar challenge URL without accepting bad authorities."""
    text = str(url or "")
    if not text or _url_has_control_chars(text):
        return None
    try:
        parsed = urlparse(text)
        # Accessing .port is validation: malformed values raise ValueError.
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if parsed.scheme.casefold() != "https":
        return None
    host = (parsed.hostname or "").casefold()
    if host not in _CHROME_SCHOLAR_CHALLENGE_HOSTS:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if port not in (None, 443):
        return None
    return parsed


def _is_scholar_sorry_url(url: str) -> bool:
    """Recognize a Scholar/Google sorry path even when its query is unsafe."""
    try:
        parsed = urlparse(str(url or ""))
        host = (parsed.hostname or "").casefold()
    except (TypeError, ValueError):
        return False
    return (
        host in _CHROME_SCHOLAR_CHALLENGE_HOSTS
        and "/sorry/" in (parsed.path or "").casefold()
    )


def _scholar_continue_destination(url: str) -> str | None:
    """Return a validated decoded Scholar destination from a ``/sorry/`` URL.

    ``parse_qsl`` performs exactly one percent-decoding pass.  The decoded
    destination is restricted to HTTPS ``scholar.google.com`` and cannot carry
    credentials, control characters, or a malformed/non-default port.
    """
    parsed = _scholar_challenge_url_parts(url)
    if parsed is None:
        return None
    if "/sorry/" not in (parsed.path or "").casefold():
        return None
    try:
        continue_values = [
            value
            for key, value in parse_qsl(
                parsed.query, keep_blank_values=True, strict_parsing=True
            )
            if key == "continue"
        ]
    except ValueError:
        return None
    if len(continue_values) != 1:
        return None
    destination = continue_values[0]
    if not destination or _url_has_control_chars(destination):
        return None
    try:
        destination_parts = urlparse(destination)
        destination_port = destination_parts.port
    except (TypeError, ValueError):
        return None
    destination_host = (destination_parts.hostname or "").casefold()
    if (
        destination_parts.scheme.casefold() != "https"
        or destination_host != _CHROME_SCHOLAR_DESTINATION_HOST
        or destination_parts.username is not None
        or destination_parts.password is not None
        or destination_port not in (None, 443)
    ):
        return None
    if (
        _url_has_control_chars(destination_parts.path)
        or _url_has_control_chars(destination_parts.query)
        or _url_has_control_chars(destination_parts.fragment)
    ):
        return None
    netloc = destination_host
    if destination_port == 443:
        netloc += ":443"
    return urlunparse(
        (
            "https",
            netloc,
            destination_parts.path or "/",
            destination_parts.params,
            destination_parts.query,
            destination_parts.fragment,
        )
    )


def _canonical_scholar_destination(url: str) -> str | None:
    """Canonicalize a Scholar destination for circuit identity.

    The outer challenge URL may contain volatile parameters, but the decoded
    ``continue`` destination is the requested navigation. Preserve every
    legitimate destination query parameter, including Scholar's ``q``.
    """
    destination = _scholar_continue_destination(url) or str(url or "")
    if _url_has_control_chars(destination):
        return None
    try:
        parsed = urlparse(destination)
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme.casefold() != "https"
        or (parsed.hostname or "").casefold() != _CHROME_SCHOLAR_DESTINATION_HOST
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        return None
    try:
        query = [
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        ]
    except ValueError:
        return None
    query.sort()
    netloc = _CHROME_SCHOLAR_DESTINATION_HOST
    if port == 443:
        netloc += ":443"
    return urlunparse(
        (
            "https",
            netloc,
            parsed.path or "/",
            parsed.params,
            urlencode(query, doseq=True),
            parsed.fragment,
        )
    )


def _scholar_target_destination_identity(url: str) -> str | None:
    """Return canonical identity for a direct or challenge Scholar target."""
    if _scholar_continue_destination(url):
        return _canonical_scholar_destination(url)
    return _canonical_scholar_destination(url)


def _chrome_target_is_blocked(self, target: dict) -> bool:
    title = str(target.get("title") or "").casefold()
    task_id = getattr(self, "task_id", None)
    if task_uses_full_chrome_proxy(task_id) and any(
        marker in title for marker in _CHROME_BLOCKED_TAB_TITLE_MARKERS
    ):
        return True
    if not task_uses_scholar_chrome_proxy(task_id):
        return False
    url = str(target.get("url") or "")
    challenge = _scholar_challenge_url_parts(url)
    if challenge is None:
        return False
    if "/sorry/" in (challenge.path or "").casefold():
        # An unsafe or missing continue must not enter the rotation path. In
        # particular, do not let a title marker fall through and consume the
        # Scholar task-wide budget while another valid target is recoverable.
        return _scholar_continue_destination(url) is not None
    # Title-only challenge signals are accepted only on Google/Scholar hosts.
    return any(marker in title for marker in _CHROME_SCHOLAR_TITLE_MARKERS)


def _chrome_blocked_page_targets(self, retries: int = 3, retry_delay: float = 3.0):
    """Return blocked page targets, or None if Chrome's target list stayed
    unreadable across all retries."""
    for attempt in range(retries):
        targets = _chrome_list_page_targets(self)
        if targets is not None:
            return [t for t in targets if _chrome_target_is_blocked(self, t)]
        if attempt < retries - 1:
            time.sleep(retry_delay)
    return None


def _normalize_blocked_target_url(url: str) -> str:
    """Normalize URL enough for circuit identity across title/reload changes."""
    text = unquote(str(url or "")).strip()
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.scheme and parsed.netloc:
        path = parsed.path.rstrip("/") or "/"
        return urlunparse(
            (
                parsed.scheme.casefold(),
                parsed.netloc.casefold(),
                path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        )
    return text.rstrip("/")


def _chrome_blocked_target_identity(target: dict) -> str:
    """Return stable identity for one blocked target."""
    if not isinstance(target, dict):
        return ""
    raw_url = str(target.get("url") or "")
    normalized_url = _scholar_target_destination_identity(raw_url)
    if normalized_url is None:
        normalized_url = _normalize_blocked_target_url(raw_url)
    if normalized_url:
        return f"url:{normalized_url}"
    title = " ".join(str(target.get("title") or "").casefold().split())
    return f"title:{title}" if title else ""


def _chrome_blocked_tab_signature(targets):
    """Return stable identity from unique URLs; title only fills URL gaps."""
    return tuple(
        sorted(
            {
                identity
                for target in targets
                if (identity := _chrome_blocked_target_identity(target))
            }
        )
    )


def _chrome_failed_blocked_target_ids(self, task_id: str):
    """Load per-task blocked identities that must not rotate again."""
    state = getattr(self, _CHROME_BLOCK_RECOVERY_STATE_ATTR, None)
    if not state:
        return set()
    try:
        state_task_id, failed_ids = state
    except (TypeError, ValueError):
        setattr(self, _CHROME_BLOCK_RECOVERY_STATE_ATTR, None)
        return set()
    if str(state_task_id) != task_id:
        setattr(self, _CHROME_BLOCK_RECOVERY_STATE_ATTR, None)
        return set()
    if isinstance(failed_ids, str):
        return {failed_ids} if failed_ids else set()
    return {str(identity) for identity in failed_ids if str(identity)}


def _chrome_record_failed_blocked_target_ids(self, task_id: str, failed_ids):
    """Persist failed identities while retaining existing same-task failures."""
    current = _chrome_failed_blocked_target_ids(self, task_id)
    current.update(str(identity) for identity in failed_ids if str(identity))
    _chrome_replace_failed_blocked_target_ids(self, task_id, current)


def _chrome_replace_failed_blocked_target_ids(self, task_id: str, failed_ids):
    """Replace same-task failure state after pruning stale targets."""
    normalized = {str(identity) for identity in failed_ids if str(identity)}
    setattr(
        self,
        _CHROME_BLOCK_RECOVERY_STATE_ATTR,
        (task_id, tuple(sorted(normalized))) if normalized else None,
    )


def _chrome_block_recovery_result(status: str, blocked=()):
    """Small status payload for callers; setup-time callers ignore return value."""
    return {"status": status, "blocked": tuple(blocked)}


def _chrome_prepare_scholar_rotation_state(self, task_id: str) -> None:
    """Reset Scholar's task-wide rotation budget when the task changes."""
    previous_task = getattr(self, _CHROME_SCHOLAR_ROTATION_TASK_ATTR, None)
    if str(previous_task or "") != task_id:
        setattr(self, _CHROME_SCHOLAR_ROTATIONS_USED_ATTR, 0)
        setattr(self, _CHROME_SCHOLAR_ROTATION_TASK_ATTR, task_id)
        # A task change also invalidates the per-target circuit from the old
        # task; proxy setup/teardown performs the same reset at task boundaries.
        setattr(self, _CHROME_BLOCK_RECOVERY_STATE_ATTR, None)
    else:
        try:
            used = int(getattr(self, _CHROME_SCHOLAR_ROTATIONS_USED_ATTR, 0) or 0)
        except (TypeError, ValueError):
            used = 0
        setattr(
            self,
            _CHROME_SCHOLAR_ROTATIONS_USED_ATTR,
            min(_CHROME_SCHOLAR_ROTATE_ATTEMPTS, max(0, used)),
        )


def _chrome_scholar_budget_exhausted(self) -> bool:
    try:
        used = int(getattr(self, _CHROME_SCHOLAR_ROTATIONS_USED_ATTR, 0) or 0)
    except (TypeError, ValueError):
        used = 0
    return used >= _CHROME_SCHOLAR_ROTATE_ATTEMPTS


def _chrome_count_scholar_rotation(self) -> None:
    try:
        used = int(getattr(self, _CHROME_SCHOLAR_ROTATIONS_USED_ATTR, 0) or 0)
    except (TypeError, ValueError):
        used = 0
    setattr(
        self,
        _CHROME_SCHOLAR_ROTATIONS_USED_ATTR,
        min(_CHROME_SCHOLAR_ROTATE_ATTEMPTS, max(0, used) + 1),
    )


def _chrome_close_target_by_id(self, target_id: str) -> bool:
    cdp_host = _resolve_host_for_cdp(self.vm_ip)
    try:
        close_url = (
            f"http://{cdp_host}:{self.chromium_port}/json/close/"
            f"{requests.utils.quote(str(target_id), safe='')}"
        )
        response = requests.get(
            close_url, timeout=10, proxies={"http": None, "https": None}
        )
        return response.status_code == 200
    except Exception as err:
        logger.warning("Blocked-tab recovery: could not close %s: %s", target_id, err)
        return False


def _chrome_wait_for_replacement_target(
    self, existing_target_ids, expected_url: str, *, timeout_s=None, poll_s=None
):
    """Wait for new page target matching relaunch URL after relaunch."""
    timeout_s = (
        _CHROME_BLOCK_REPLACEMENT_WAIT_S if timeout_s is None else max(0, timeout_s)
    )
    poll_s = _CHROME_BLOCK_REPLACEMENT_POLL_S if poll_s is None else max(0, poll_s)
    deadline = time.monotonic() + timeout_s
    existing_target_ids = {str(target_id) for target_id in existing_target_ids}
    expected_url = _normalize_blocked_target_url(expected_url)
    expected_scholar_identity = _canonical_scholar_destination(expected_url)
    while True:
        targets = _chrome_list_page_targets(self)
        if targets is not None:
            for target in targets:
                target_id = str(target.get("id") or "")
                raw_target_url = str(target.get("url") or "")
                target_url = _normalize_blocked_target_url(raw_target_url)
                if (
                    target_id
                    and target_id not in existing_target_ids
                    and target_url == expected_url
                ):
                    return target
                if (
                    target_id
                    and target_id not in existing_target_ids
                    and expected_scholar_identity
                    and _scholar_continue_destination(raw_target_url)
                    and _canonical_scholar_destination(raw_target_url)
                    == expected_scholar_identity
                ):
                    return target
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(poll_s, remaining) if poll_s else remaining)


def _reopen_url_for_blocked_target(self, target: dict, urls_to_open: List[str]) -> str:
    """Pick the originally requested URL matching a blocked tab (by registered
    domain); fall back to the tab's own URL."""
    blocked_url = str(target.get("url") or "")
    if _is_scholar_sorry_url(blocked_url):
        # Never relaunch the challenge URL itself.  A malformed/malicious
        # continue parameter leaves the old target open and opens its circuit.
        return _scholar_continue_destination(blocked_url) or ""
    blocked_domain = tldextract.extract(urlparse(blocked_url).hostname or "").domain
    for url in urls_to_open:
        requested_domain = tldextract.extract(urlparse(url).hostname or "").domain
        if requested_domain and requested_domain == blocked_domain:
            return url
    return blocked_url


def _chrome_recover_blocked_tabs(
    self,
    urls_to_open: List[str],
    *,
    cdp_wait_attempts: int | None = None,
    cdp_wait_interval: float | None = None,
    cdp_request_timeout: float | None = None,
):
    """Full-proxy tasks: if a just-opened tab landed on a bot-block page,
    rotate the DataImpulse sticky session and reload through the new exit.

    A curl/requests preflight cannot stand in for this check — Akamai
    fingerprints non-browser TLS and 403s it even on clean exits — so the only
    trustworthy signal is what the real Chrome tab rendered (see
    feedback_proxy_test_trust). Detection therefore runs after the tabs open.
    Returns a small status mapping for post-step callers; setup-time callers
    may ignore it.
    """
    task_id = str(getattr(self, "task_id", None) or "")
    if not task_uses_chrome_block_recovery(task_id):
        return _chrome_block_recovery_result("skipped")
    scholar_task = task_uses_scholar_chrome_proxy(task_id)
    if scholar_task:
        _chrome_prepare_scholar_rotation_state(self, task_id)
    failed_target_ids = _chrome_failed_blocked_target_ids(self, task_id)
    try:
        if (
            cdp_wait_attempts is None
            and cdp_wait_interval is None
            and cdp_request_timeout is None
        ):
            _wait_for_chrome_cdp_ready(self.vm_ip, self.chromium_port)
        else:
            _wait_for_chrome_cdp_ready(
                self.vm_ip,
                self.chromium_port,
                cdp_wait_attempts,
                cdp_wait_interval,
                cdp_request_timeout,
            )
    except Exception as err:
        logger.warning("Blocked-tab check skipped: CDP endpoint not ready: %s", err)
        return _chrome_block_recovery_result("inconclusive")

    last_rotated_failed_ids = set()
    for attempt in range(1, _CHROME_BLOCK_ROTATE_ATTEMPTS + 1):
        blocked = _chrome_blocked_page_targets(self)
        if blocked is None:
            if last_rotated_failed_ids:
                _chrome_record_failed_blocked_target_ids(
                    self, task_id, last_rotated_failed_ids
                )
            logger.warning(
                "Blocked-tab check inconclusive: Chrome target list unreadable; "
                "leaving tabs as-is."
            )
            return _chrome_block_recovery_result("inconclusive")
        blocked_signature = _chrome_blocked_tab_signature(blocked)
        if not blocked:
            setattr(self, _CHROME_BLOCK_RECOVERY_STATE_ATTR, None)
            if attempt > 1:
                logger.info(
                    "Blocked-tab recovery succeeded after %d rotation(s).", attempt - 1
                )
            return _chrome_block_recovery_result("clean")

        blocked_target_ids = {
            identity
            for target in blocked
            if (identity := _chrome_blocked_target_identity(target))
        }
        failed_target_ids.intersection_update(blocked_target_ids)
        if failed_target_ids:
            _chrome_replace_failed_blocked_target_ids(self, task_id, failed_target_ids)
        else:
            setattr(self, _CHROME_BLOCK_RECOVERY_STATE_ATTR, None)
        recoverable_blocked = [
            target
            for target in blocked
            if _chrome_blocked_target_identity(target) not in failed_target_ids
        ]
        if not recoverable_blocked:
            logger.warning(
                "Blocked-tab recovery circuit open: failed blocked target(s) "
                "skipping further proxy rotations until navigation/task changes."
            )
            return _chrome_block_recovery_result("circuit_open", blocked_signature)

        titles = [str(t.get("title") or "")[:60] for t in blocked]
        proxy = getattr(self, "_active_proxy", None)
        provider = (getattr(proxy, "provider", None) or "").lower()
        if proxy is None or provider != "dataimpulse":
            logger.warning(
                "Tab(s) blocked (%s) but no rotatable DataImpulse session "
                "(provider=%r); leaving as-is.",
                titles,
                provider,
            )
            return _chrome_block_recovery_result("blocked", blocked_signature)

        if scholar_task and _chrome_scholar_budget_exhausted(self):
            _chrome_record_failed_blocked_target_ids(
                self,
                task_id,
                {
                    _chrome_blocked_target_identity(target)
                    for target in recoverable_blocked
                },
            )
            logger.warning(
                "Scholar blocked-tab recovery rotation budget exhausted (%d); "
                "leaving challenge tabs as-is.",
                _CHROME_SCHOLAR_ROTATE_ATTEMPTS,
            )
            return _chrome_block_recovery_result("budget_exhausted", blocked_signature)

        logger.warning(
            "Blocked tab(s) detected after open (attempt %d/%d): %s — rotating "
            "proxy session and reloading.",
            attempt,
            _CHROME_BLOCK_ROTATE_ATTEMPTS,
            titles,
        )
        try:
            from desktop_env.controllers.setup_proxy_methods import (
                _rotate_proxy_session,
            )

            # Count the attempt before invoking rotation so failures consume
            # the same task-wide budget as successful session changes.
            if scholar_task:
                _chrome_count_scholar_rotation(self)
            _rotate_proxy_session(self, self.client_password or "password", proxy)
        except Exception as err:
            logger.error("Blocked-tab recovery: session rotation failed: %s", err)
            _chrome_record_failed_blocked_target_ids(
                self,
                task_id,
                {
                    _chrome_blocked_target_identity(target)
                    for target in recoverable_blocked
                },
            )
            return _chrome_block_recovery_result("rotation_failed", blocked_signature)

        last_rotated_failed_ids = {
            _chrome_blocked_target_identity(target)
            for target in recoverable_blocked
            if _chrome_blocked_target_identity(target)
        }
        for target in recoverable_blocked:
            target_identity = _chrome_blocked_target_identity(target)
            reopen_url = _reopen_url_for_blocked_target(self, target, urls_to_open)
            if not reopen_url:
                logger.warning(
                    "Blocked-tab recovery: no URL available for target %s; "
                    "leaving old target open.",
                    target.get("id"),
                )
                _chrome_record_failed_blocked_target_ids(
                    self, task_id, {target_identity}
                )
                return _chrome_block_recovery_result(
                    "replacement_unconfirmed", blocked_signature
                )
            try:
                current_targets = _chrome_list_page_targets(self)
                if current_targets is None:
                    raise RuntimeError("could not snapshot current Chrome targets")
                observed_target_ids = {
                    str(item.get("id") or "")
                    for item in current_targets
                    if isinstance(item, dict)
                }
                safe_url = reopen_url.replace("'", "'\\''")
                self._execute_setup(
                    [
                        f"DISPLAY=:0 google-chrome '{safe_url}' "
                        "</dev/null >/dev/null 2>&1 &"
                    ],
                    shell=True,
                )
                logger.info(
                    "Blocked-tab recovery: launched replacement for %s", reopen_url
                )
                replacement = _chrome_wait_for_replacement_target(
                    self,
                    observed_target_ids,
                    reopen_url,
                )
            except Exception as err:
                logger.error(
                    "Blocked-tab recovery: replacement launch/wait failed for %s: %s",
                    reopen_url,
                    err,
                )
                _chrome_record_failed_blocked_target_ids(
                    self, task_id, {target_identity}
                )
                return _chrome_block_recovery_result(
                    "replacement_failed", blocked_signature
                )
            if replacement is None:
                logger.error(
                    "Blocked-tab recovery: replacement target for %s was not "
                    "observed; leaving old target open.",
                    reopen_url,
                )
                _chrome_record_failed_blocked_target_ids(
                    self, task_id, {target_identity}
                )
                return _chrome_block_recovery_result(
                    "replacement_unconfirmed", blocked_signature
                )
            old_target_id = str(target.get("id") or "")
            if not old_target_id or not _chrome_close_target_by_id(self, old_target_id):
                logger.error(
                    "Blocked-tab recovery: failed to close old target %s; "
                    "leaving circuit open.",
                    old_target_id or "<missing-id>",
                )
                _chrome_record_failed_blocked_target_ids(
                    self, task_id, {target_identity}
                )
                return _chrome_block_recovery_result("close_failed", blocked_signature)
            logger.info(
                "Blocked-tab recovery: replacement target %s observed for %s; "
                "closed old target %s.",
                replacement.get("id"),
                reopen_url,
                old_target_id,
            )
        time.sleep(_CHROME_BLOCK_RELOAD_WAIT_S)

    blocked = _chrome_blocked_page_targets(self)
    if blocked:
        blocked_signature = _chrome_blocked_tab_signature(blocked)
        _chrome_record_failed_blocked_target_ids(
            self,
            task_id,
            {_chrome_blocked_target_identity(target) for target in blocked},
        )
        logger.error(
            "Tab(s) still blocked after %d proxy session rotations: %s",
            _CHROME_BLOCK_ROTATE_ATTEMPTS,
            [str(t.get("title") or "")[:60] for t in blocked],
        )
        return _chrome_block_recovery_result("exhausted", blocked_signature)
    elif blocked is None:
        if last_rotated_failed_ids:
            _chrome_record_failed_blocked_target_ids(
                self, task_id, last_rotated_failed_ids
            )
        logger.warning(
            "Blocked-tab final check inconclusive: Chrome target list unreadable."
        )
        return _chrome_block_recovery_result("inconclusive")
    setattr(self, _CHROME_BLOCK_RECOVERY_STATE_ATTR, None)
    return _chrome_block_recovery_result("clean")


def _chrome_close_launch_created_new_tab(self) -> bool:
    """Close Chrome's initial New Tab via raw target endpoints, avoiding Playwright CDP."""
    host = self.vm_ip
    port = self.chromium_port
    cdp_host = _resolve_host_for_cdp(host)
    base_url = f"http://{cdp_host}:{port}"
    try:
        _wait_for_chrome_cdp_ready(host, port)
        response = requests.get(
            f"{base_url}/json/list",
            timeout=10,
            proxies={"http": None, "https": None},
        )
        if response.status_code != 200:
            logger.warning(
                "CDP-free new-tab cleanup: /json/list returned status %s",
                response.status_code,
            )
            return False
        targets = response.json()
    except Exception as err:
        logger.warning("CDP-free new-tab cleanup: could not list targets: %s", err)
        return False

    if not isinstance(targets, list):
        logger.warning("CDP-free new-tab cleanup: unexpected /json/list payload")
        return False

    for target in targets:
        if not isinstance(target, dict):
            continue
        if target.get("type") != "page":
            continue
        if target.get("url") not in {"chrome://new-tab-page/", "chrome://newtab/"}:
            continue
        target_id = target.get("id")
        if not target_id:
            continue
        try:
            close_url = (
                f"{base_url}/json/close/{requests.utils.quote(str(target_id), safe='')}"
            )
            close_response = requests.get(
                close_url,
                timeout=10,
                proxies={"http": None, "https": None},
            )
            if close_response.status_code == 200:
                logger.info("CDP-free new-tab cleanup: closed %s", target_id)
                return True
            logger.warning(
                "CDP-free new-tab cleanup: close returned status %s for %s",
                close_response.status_code,
                target_id,
            )
        except Exception as err:
            logger.warning(
                "CDP-free new-tab cleanup: could not close %s: %s",
                target_id,
                err,
            )
    return False


def _chrome_open_tabs_setup(self, urls_to_open: List[str]):
    # When proxy is active, avoid Playwright CDP connection which leaves
    # detectable artifacts (Runtime.enable, injected JS bindings) that
    # Cloudflare and similar bot-detection systems use to block access.
    # Instead, open URLs via the Chrome CLI which opens tabs natively.
    if getattr(self, "use_proxy", False) and os.getenv(
        "OSWORLD_CHROME_CDP_FREE_OPEN", "1"
    ).strip().lower() not in ("0", "false", "no"):
        logger.info(
            "Proxy active: opening %d tab(s) via Chrome CLI (CDP-free) to avoid bot detection.",
            len(urls_to_open),
        )
        for i, url in enumerate(urls_to_open):
            # Running `google-chrome <url>` when Chrome is already running
            # opens the URL in a new tab in the existing instance.
            safe_url = url.replace("'", "'\\''")
            # Redirect stdio to /dev/null + </dev/null so the backgrounded
            # chrome process does not keep bash's inherited pipes open.
            # Without this, the in-VM /execute handler's subprocess.run
            # (stdout=PIPE, stderr=PIPE) blocks on pipe EOF until its 120s
            # timeout, even though chrome launches in milliseconds.
            self._execute_setup(
                [f"DISPLAY=:0 google-chrome '{safe_url}' </dev/null >/dev/null 2>&1 &"],
                shell=True,
            )
            logger.info("CDP-free: opened tab %d: %s", i + 1, url)
            time.sleep(3)  # Let the page start loading
        # Give Cloudflare challenge time to resolve (typically 3-5s)
        logger.info(
            "CDP-free: waiting 10s for pages to settle / Cloudflare challenges to resolve..."
        )
        time.sleep(10)
        _chrome_close_launch_created_new_tab(self)
        _chrome_recover_blocked_tabs(self, urls_to_open)
        return

    host = self.vm_ip
    port = (
        self.chromium_port
    )  # fixme: this port is hard-coded, need to be changed from config file

    cdp_host = _resolve_host_for_cdp(host)
    remote_debugging_url = f"http://{cdp_host}:{port}"
    logger.info("Connect to Chrome @: %s", remote_debugging_url)
    logger.debug("PLAYWRIGHT ENV: %s", repr(os.environ))

    # Do NOT run cleanup here when Chrome was just launched in step 1: cleanup kills Chrome and nothing restarts it, so CDP always fails (socket hang up).
    time.sleep(2)  # Brief delay so Chrome (if just launched) can bind to CDP port

    _wait_for_chrome_cdp_ready(host, port)
    if CHROME_CDP_POST_READY_WAIT > 0:
        logger.info(
            "Waiting %.1fs after CDP endpoint ready (CHROME_CDP_POST_READY_WAIT) before connect...",
            CHROME_CDP_POST_READY_WAIT,
        )
        time.sleep(CHROME_CDP_POST_READY_WAIT)

    first_timeout = (
        CHROME_CDP_FIRST_ATTEMPT_TIMEOUT_MS
        if CHROME_CDP_FIRST_ATTEMPT_TIMEOUT_MS > 0
        else CHROME_CDP_TIMEOUT_MS
    )
    logger.info(
        "Connecting to Chrome for open_tabs @ %s (timeout=%dms first, then %dms; up to 15 attempts)",
        remote_debugging_url,
        first_timeout,
        CHROME_CDP_TIMEOUT_MS,
    )
    with _safe_sync_playwright() as p:
        browser = _connect_chrome_cdp(
            p,
            remote_debugging_url,
            first_timeout,
            CHROME_CDP_TIMEOUT_MS,
            max_attempts=15,
        )
        if not browser:
            return

        logger.info("CDP connected for open_tabs, opening tabs...")
        logger.info("Opening %s...", urls_to_open)
        tab_delay = CHROME_OPEN_TABS_DELAY_SECONDS
        for i, url in enumerate(urls_to_open):
            # Use the first context (which should be the only one if using default profile)
            if i == 0:
                context = browser.contexts[0]
                # Prefer US English to reduce geo/locale redirects (e.g. airbnb.com -> airbnb.co.za)
                try:
                    context.set_extra_http_headers(
                        {"Accept-Language": "en-US,en;q=0.9"}
                    )
                except Exception as header_err:
                    logger.debug(
                        "Could not set Accept-Language on context: %s",
                        header_err,
                    )
            page = (
                context.new_page()
            )  # Create a new page (tab) within the existing context
            try:
                # Reinforce US locale on this page to reduce geo redirects (e.g. airbnb.com)
                try:
                    page.set_extra_http_headers({"Accept-Language": "en-US,en;q=0.9"})
                except Exception:
                    pass
                page.goto(url, timeout=60000, wait_until="domcontentloaded")
                # Wait a moment for page to fully load (or crash) before checking
                time.sleep(2)

                # If site geo-redirected to a regional domain (e.g. airbnb.com -> airbnb.ie), force US URL
                try:
                    final_url = page.url
                    us_url = _chrome_force_us_url_if_redirected(url, final_url)
                    if us_url:
                        logger.info(
                            "Tab %d: geo-redirect detected (%s -> %s), forcing US URL: %s",
                            i + 1,
                            url,
                            final_url[:80],
                            us_url,
                        )
                        page.goto(us_url, timeout=60000, wait_until="domcontentloaded")
                        time.sleep(2)
                        # If Airbnb still geo-redirected (IP-based), force the URL bar
                        # back to the canonical US URL so evaluation sees the expected domain.
                        try:
                            still_redirected = page.url
                            still_req_domain = tldextract.extract(
                                urlparse(us_url).hostname or ""
                            ).domain
                            still_fin_domain = tldextract.extract(
                                urlparse(still_redirected).hostname or ""
                            ).domain
                            if (
                                still_req_domain == still_fin_domain
                                and (urlparse(us_url).hostname or "").lower()
                                != (urlparse(still_redirected).hostname or "").lower()
                            ):
                                page.evaluate(
                                    f"window.history.replaceState(null, '', '{us_url}')"
                                )
                                logger.info(
                                    "Tab %d: forced URL bar from %s to %s via replaceState",
                                    i + 1,
                                    still_redirected[:80],
                                    us_url,
                                )
                        except Exception as replace_err:
                            logger.debug(
                                "replaceState fallback failed: %s", replace_err
                            )
                except Exception as redirect_err:
                    logger.debug(
                        "Force US URL check or re-navigate failed: %s",
                        redirect_err,
                    )

                # Quick initial check - if page is immediately crashed, catch it early
                try:
                    initial_url = page.url
                    if (
                        initial_url.startswith("chrome-error://")
                        or "err_" in initial_url.lower()
                    ):
                        logger.warning(
                            f"Tab {i + 1} immediately crashed after goto to {url}. "
                            f"Error URL: {initial_url}"
                        )
                except Exception:
                    # Page might be crashed - will be caught in main detection loop
                    pass

                # NOTE: previous versions had a ~400-line crash-detection /
                # reload-then-new-page-then-new-context recovery maze here.
                # It was removed because the underlying cause was Chrome
                # OOM in 6G VMs; raising VM RAM to 7G (DEFAULT_RAM_SIZE)
                # eliminated the crashes. If a tab still fails to load,
                # log it and let the task fail visibly.
            except Exception as goto_error:
                logger.warning(
                    f"Opening {url} failed or exceeded time limit: {goto_error}"
                )
            logger.info(f"Opened tab {i + 1}: {url}")

            if i == 0:
                # Clear the default tab if it still exists (some runs may have none due to crashes).
                try:
                    if context.pages:
                        default_page = context.pages[0]
                        default_page.close()
                    else:
                        logger.info(
                            "No default page to close when opening first tab (context.pages is empty)."
                        )
                except Exception as close_err:
                    logger.warning(
                        "Failed to close default page after opening first tab: %s",
                        close_err,
                    )

            # Delay between tabs so Chrome can settle (helps later CDP connect for close_tabs)
            if tab_delay > 0 and i < len(urls_to_open) - 1:
                logger.info("Waiting %.1fs before opening next tab...", tab_delay)
                time.sleep(tab_delay)

        # Do not close the context or browser; they will remain open after script ends
        return browser, context


def _chrome_close_tabs_setup(self, urls_to_close: List[str]):
    # Wait so Chrome is responsive for the second CDP connect (after open_tabs with heavy URLs).
    delay = CHROME_CDP_DELAY_BEFORE_CLOSE_TABS
    if delay > 0:
        logger.info(
            "Waiting %.1fs before CDP connect for close_tabs (Chrome settling after open_tabs) ...",
            delay,
        )
        time.sleep(delay)

    host = self.vm_ip
    port = self.chromium_port
    cdp_host = _resolve_host_for_cdp(host)
    remote_debugging_url = f"http://{cdp_host}:{port}"

    _wait_for_chrome_cdp_ready(host, port)
    if CHROME_CDP_POST_READY_WAIT > 0:
        time.sleep(CHROME_CDP_POST_READY_WAIT)

    timeout_ms_first = (
        CHROME_CDP_FIRST_ATTEMPT_TIMEOUT_MS
        if CHROME_CDP_FIRST_ATTEMPT_TIMEOUT_MS > 0
        else CHROME_CDP_TIMEOUT_MS
    )
    logger.info(
        "Connecting to Chrome for close_tabs @ %s (timeout=%dms first, then %dms; up to 15 attempts)",
        remote_debugging_url,
        timeout_ms_first,
        CHROME_CDP_TIMEOUT_MS,
    )
    with _safe_sync_playwright() as p:
        browser = _connect_chrome_cdp(
            p,
            remote_debugging_url,
            timeout_ms_first,
            CHROME_CDP_TIMEOUT_MS,
            max_attempts=15,
        )
        if not browser:
            return

        context = browser.contexts[0]
        for i, url in enumerate(urls_to_close):
            closed = False
            # Iterate over a copy so we don't mutate the list while iterating
            for page in list(context.pages):
                if compare_urls(page.url, url):
                    page.close()
                    logger.info("Closed tab %d (urls_to_close[%d]): %s", i + 1, i, url)
                    closed = True
                    break
            if not closed:
                logger.warning(
                    "close_tabs: no tab matched url %s (current pages: %s)",
                    url,
                    [p.url for p in context.pages],
                )

        # Do not close the context or browser; they will remain open after script ends
        return browser, context


def _chrome_inject_js_setup(
    self,
    js: str,
    wait_for_load: bool = True,
    target_index: int = 0,
    timeout: int = 60,
    **kwargs,
):
    """Evaluate JavaScript in an open Chrome tab over CDP (ported from upstream #540).

    Selects page ``target_index`` (default the first tab), optionally waits for it
    to load, then evaluates ``js``. Evaluator postconfigs use it, e.g. to blur the
    active element before Chrome is restarted for settings checks.
    """
    host = self.vm_ip
    port = self.chromium_port
    remote_debugging_url = f"http://{_resolve_host_for_cdp(host)}:{port}"
    # Same readiness steps as close_tabs: /json/version can answer before CDP
    # accepts connections.
    _wait_for_chrome_cdp_ready(host, port)
    if CHROME_CDP_POST_READY_WAIT > 0:
        time.sleep(CHROME_CDP_POST_READY_WAIT)
    timeout_ms_first = (
        CHROME_CDP_FIRST_ATTEMPT_TIMEOUT_MS
        if CHROME_CDP_FIRST_ATTEMPT_TIMEOUT_MS > 0
        else CHROME_CDP_TIMEOUT_MS
    )
    with _safe_sync_playwright() as p:
        browser = _connect_chrome_cdp(
            p,
            remote_debugging_url,
            timeout_ms_first,
            CHROME_CDP_TIMEOUT_MS,
            max_attempts=15,
        )
        if not browser:
            return

        pages = [page for context in browser.contexts for page in context.pages]
        if not pages:
            logger.warning("chrome_inject_js: no open tabs to inject into")
            browser.close()
            return

        index = target_index if 0 <= target_index < len(pages) else 0
        page = pages[index]
        if wait_for_load:
            try:
                page.wait_for_load_state("load", timeout=timeout * 1000)
            except Exception as e:
                logger.warning("chrome_inject_js: wait_for_load_state failed: %s", e)
        try:
            page.evaluate(js)
            logger.info("chrome_inject_js: evaluated JS in tab %d", index)
        except Exception as e:
            logger.error("chrome_inject_js: failed to evaluate JS: %s", e)

        # Detach the CDP client; Chrome and its tabs persist.
        browser.close()


# google drive setup
