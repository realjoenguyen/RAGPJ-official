from __future__ import annotations

import re
import uuid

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
from desktop_env.controllers.proxy_verify import parse_proxy_verify_output
from desktop_env.providers.proxy_pool import host_side_proxy_host


_SCHOLAR_PROXY_PREFLIGHT_URL = (
    "https://scholar.google.com/scholar?q=World+of+Bits%3A+An+"
    "Open-Domain+Platform+for+Web-Based+Agents+google.com"
)
_SCHOLAR_PROXY_PREFLIGHT_URLS = (_SCHOLAR_PROXY_PREFLIGHT_URL,)
_SCHOLAR_PROXY_BLOCK_MARKERS = (
    "our systems have detected unusual traffic",
    "please show you're not a robot",
    "automated queries",
    "recaptcha",
)
_DATAIMPULSE_SESSION_QUALIFIER_RE = re.compile(
    r";(?:sessid|sid)(?:\.|-)[^;]*", re.IGNORECASE
)
_DATAIMPULSE_DOCUMENTED_SESSION_RE = re.compile(r";sessid\.([^;]*)", re.IGNORECASE)
_DATAIMPULSE_COUNTRY_QUALIFIER_RE = re.compile(r"__cr\.[^;]+", re.IGNORECASE)


def _dataimpulse_upstream_username(proxy, session_id: str | None = None) -> str:
    """Return a country-pinned, sticky DataImpulse upstream username."""
    username = proxy.username
    country = getattr(proxy, "country", None)
    provider = (getattr(proxy, "provider", None) or "").lower()
    if not country or provider != "dataimpulse":
        return username

    existing_session_match = _DATAIMPULSE_DOCUMENTED_SESSION_RE.search(username)
    existing_session = (
        existing_session_match.group(1) if existing_session_match else None
    )
    username = _DATAIMPULSE_SESSION_QUALIFIER_RE.sub("", username)
    country_qualifier = f"__cr.{country.lower()}"
    if _DATAIMPULSE_COUNTRY_QUALIFIER_RE.search(username):
        username = _DATAIMPULSE_COUNTRY_QUALIFIER_RE.sub(
            country_qualifier, username, count=1
        )
    else:
        username = f"{username}{country_qualifier}"
    session_id = session_id or existing_session or uuid.uuid4().hex[:12]
    return f"{username};sessid.{session_id}"


def _scholar_proxy_response_is_usable(response) -> bool:
    final_url = str(getattr(response, "url", "") or "").lower()
    body = str(getattr(response, "text", "") or "").lower()
    final_host = urlparse(final_url).hostname or ""
    try:
        status_code = int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return False
    has_expected_content = (
        'id="gs_res_ccl"' in body and 'class="gs_r ' in body
    ) or 'id="gsc_prf"' in body
    return (
        status_code == 200
        and final_host == "scholar.google.com"
        and "/sorry/" not in final_url
        and has_expected_content
        and all(marker not in body for marker in _SCHOLAR_PROXY_BLOCK_MARKERS)
    )


def _select_upstream_proxy_username(proxy, task_id: str | None) -> str:
    """Choose one healthy sticky exit for Scholar; format other proxies once."""
    provider = (getattr(proxy, "provider", None) or "").lower()
    if not task_uses_scholar_chrome_proxy(task_id) or provider != "dataimpulse":
        return _dataimpulse_upstream_username(proxy)

    try:
        max_attempts = max(
            1, int(os.getenv("OSWORLD_SCHOLAR_PROXY_SESSION_ATTEMPTS", "5"))
        )
    except ValueError:
        max_attempts = 5

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    # The preflight runs on the host, not in the VM.
    preflight_host = host_side_proxy_host(proxy.host)
    for attempt in range(1, max_attempts + 1):
        username = _dataimpulse_upstream_username(
            proxy, session_id=uuid.uuid4().hex[:12]
        )
        proxy_url = (
            f"{proxy.protocol}://{username}:{proxy.password}@{preflight_host}:{proxy.port}"
        )
        session_usable = True
        for query_index, preflight_url in enumerate(
            _SCHOLAR_PROXY_PREFLIGHT_URLS, start=1
        ):
            try:
                response = requests.get(
                    preflight_url,
                    headers=headers,
                    proxies={"http": proxy_url, "https": proxy_url},
                    timeout=30,
                )
            except Exception as exc:
                logger.warning(
                    "Scholar proxy preflight attempt %d/%d query %d/%d failed: %s",
                    attempt,
                    max_attempts,
                    query_index,
                    len(_SCHOLAR_PROXY_PREFLIGHT_URLS),
                    type(exc).__name__,
                )
                session_usable = False
                break
            if not _scholar_proxy_response_is_usable(response):
                logger.warning(
                    "Scholar proxy preflight rejected challenged session on "
                    "attempt %d/%d query %d/%d (status=%s)",
                    attempt,
                    max_attempts,
                    query_index,
                    len(_SCHOLAR_PROXY_PREFLIGHT_URLS),
                    getattr(response, "status_code", "?"),
                )
                session_usable = False
                break
        if session_usable:
            logger.info(
                "Scholar proxy preflight selected a clean sticky session on attempt "
                "%d/%d after %d task queries",
                attempt,
                max_attempts,
                len(_SCHOLAR_PROXY_PREFLIGHT_URLS),
            )
            return username

    raise RuntimeError(
        f"Scholar proxy preflight found no clean sticky session after {max_attempts} attempts"
    )


def _raise_if_proxy_setup_failed(stage: str, error: Exception) -> None:
    """Fail closed when mandatory PAC routing cannot be installed."""
    raise RuntimeError(f"Proxy {stage} failed: {error}") from error


def _tinyproxy_config_commands(client_password: str, proxy, upstream_user: str):
    """Build commands that replace tinyproxy's upstream configuration."""
    return [
        f"echo '{client_password}' | sudo -S bash -c \"rm -f /tmp/tinyproxy.conf && umask 077 && echo 'Port 18888' > /tmp/tinyproxy.conf\"",
        f"echo '{client_password}' | sudo -S bash -c \"echo 'Allow 127.0.0.1' >> /tmp/tinyproxy.conf\"",
        f"echo '{client_password}' | sudo -S bash -c \"echo 'DisableViaHeader Yes' >> /tmp/tinyproxy.conf\"",
        f"echo '{client_password}' | sudo -S bash -c \"echo 'Upstream http {upstream_user}:{proxy.password}@{proxy.host}:{proxy.port}' >> /tmp/tinyproxy.conf\"",
        f"echo '{client_password}' | sudo -S chown user:user /tmp/tinyproxy.conf && chmod 600 /tmp/tinyproxy.conf",
    ]


def _run_checked_proxy_command(self, command: str) -> None:
    result = self._execute_setup([command], shell=True)
    if not isinstance(result, dict) or "returncode" not in result:
        raise RuntimeError("proxy setup command returned no status")
    if int(result["returncode"] or 0) != 0:
        output = f"{result.get('output', '')}{result.get('error', '')}"
        raise RuntimeError(
            f"proxy setup command returned {result['returncode']}: {output[-300:]}"
        )


def _restart_tinyproxy(self, client_password: str) -> None:
    """Stop the task listener and start it with the current configuration."""
    stop_command = (
        f"echo '{client_password}' | sudo -S fuser -k 18888/tcp "
        "2>/dev/null || true; sleep 0.5; "
        "if ss -ltn '( sport = :18888 )' | grep -q LISTEN; then exit 1; fi"
    )
    _run_checked_proxy_command(self, stop_command)
    start_command = (
        "rm -f /tmp/osworld_tinyproxy.pid; "
        "nohup tinyproxy -d -c /tmp/tinyproxy.conf "
        ">/tmp/tinyproxy.log 2>&1 & echo $! > /tmp/osworld_tinyproxy.pid; "
        "sleep 1; _pid=$(cat /tmp/osworld_tinyproxy.pid); "
        'kill -0 "$_pid" 2>/dev/null && '
        'test "$(ps -p "$_pid" -o comm= | tr -d \' \')" = tinyproxy'
    )
    try:
        _run_checked_proxy_command(self, start_command)
    except RuntimeError as exc:
        raise RuntimeError(f"new tinyproxy process failed to start: {exc}") from exc


def _rotate_proxy_session(self, client_password: str, proxy) -> None:
    """Install a fresh DataImpulse sticky session and restart tinyproxy."""
    task_id = getattr(self, "task_id", None)
    if task_uses_scholar_chrome_proxy(task_id):
        # Scholar sessions need the same challenge preflight as initial setup.
        upstream_user = _select_upstream_proxy_username(proxy, task_id)
    else:
        upstream_user = _dataimpulse_upstream_username(
            proxy, session_id=uuid.uuid4().hex[:12]
        )
    for command in _tinyproxy_config_commands(client_password, proxy, upstream_user):
        _run_checked_proxy_command(self, command)
    _restart_tinyproxy(self, client_password)


def _proxy_teardown(self, client_password: str = ""):
    """Best-effort cleanup when current task does not need proxy."""
    # Teardown invalidates any session state even when guest cleanup cannot
    # run; never let a later task reuse stale rotation/exhaustion state.
    self._active_proxy = None
    setattr(self, "_chrome_block_recovery_exhausted", None)
    setattr(self, "_chrome_scholar_rotations_used", 0)
    setattr(self, "_chrome_scholar_rotation_task_id", None)
    if not (self.vm_ip or "").strip():
        logger.warning(
            "VM has no IP (instance may be terminated or not ready). Skipping proxy teardown."
        )
        return False
    # /terminal invokes pyatspi and regularly consumes its full timeout while
    # the VM is otherwise healthy. Cleanup only needs Flask liveness. Give the
    # cheap /platform probe one bounded retry so host pressure does not leave a
    # stale PAC/policy behind on debug or pinned-instance reuse.
    last_liveness_error = None
    for liveness_attempt in range(2):
        try:
            _ = requests.get(self.http_server + "/platform", timeout=(2, 5))
            break
        except Exception as e:
            last_liveness_error = e
            if liveness_attempt == 0:
                time.sleep(0.25)
    else:
        logger.warning(
            "Proxy teardown skipped; VM server not ready after 2 probes: %s",
            last_liveness_error,
        )
        return False

    try:
        self._execute_setup(
            [
                f"echo '{client_password}' | sudo -S fuser -k 18888/tcp "
                "2>/dev/null || true; rm -f /tmp/osworld_tinyproxy.pid"
            ],
            shell=True,
        )
    except Exception as e:
        logger.debug("Tinyproxy kill during teardown (non-fatal): %s", e)
    try:
        self._execute_setup(
            [
                f"pkill -f '[p]ython3 -m http[.]server {PROXY_PAC_HTTP_PORT}( |$)' "
                "2>/dev/null || true"
            ],
            shell=True,
        )
    except Exception as e:
        logger.debug("PAC HTTP server kill during teardown (non-fatal): %s", e)
    try:
        self._execute_setup(
            [
                f"echo '{client_password}' | sudo -S rm -f /tmp/tinyproxy.conf "
                "/tmp/osworld_tinyproxy.pid /tmp/pac_http_server.log "
                "2>/dev/null || true; "
                f"echo '{client_password}' | sudo -S rm -rf "
                f"{os.path.dirname(PROXY_PAC_VM_PATH)} 2>/dev/null || true"
            ],
            shell=True,
        )
    except Exception as e:
        logger.debug("tinyproxy.conf cleanup (non-fatal): %s", e)
    try:
        self._configure_chrome_proxy_policy(
            client_password=client_password, enable=False
        )
    except Exception as e:
        logger.debug("Chrome proxy policy teardown (non-fatal): %s", e)
    return True


def _proxy_setup(self, client_password: str = ""):
    """Setup system-wide proxy configuration using proxy pool

    Args:
        client_password (str): Password for sudo operations, defaults to "password"
    """
    # A new setup starts a fresh task-scoped recovery budget, even when the VM
    # is not ready far enough to acquire a proxy below.
    setattr(self, "_chrome_block_recovery_exhausted", None)
    setattr(self, "_chrome_scholar_rotations_used", 0)
    setattr(
        self,
        "_chrome_scholar_rotation_task_id",
        str(getattr(self, "task_id", None) or ""),
    )
    if not (self.vm_ip or "").strip():
        logger.error(
            "VM has no IP (instance may be terminated or not ready). Cannot run proxy setup."
        )
        return False
    retry = 0
    last_exc = None
    while retry < MAX_RETRIES:
        try:
            _ = requests.get(self.http_server + "/terminal")
            break
        except Exception as e:
            last_exc = e
            time.sleep(SETUP_CONNECT_RETRY_INTERVAL)
            retry += 1
            logger.info(f"retry: {retry}/{MAX_RETRIES}")

        if retry == MAX_RETRIES:
            logger.error(
                "Proxy setup: could not connect to %s after %d attempts. Last error: %s. "
                "Ensure the OSWorld server is running on the VM and port 5000 is open.",
                self.http_server,
                MAX_RETRIES,
                last_exc,
            )
            return False

    # Get proxy from global proxy pool
    proxy_pool = get_global_proxy_pool()
    current_proxy = proxy_pool.get_next_proxy()

    if not current_proxy:
        logger.error("No proxy available from proxy pool")
        raise Exception("No proxy available from proxy pool")
    # Remember the active proxy so post-open recovery (blocked-tab session
    # rotation in _chrome_open_tabs_setup) can re-run _rotate_proxy_session.
    self._active_proxy = current_proxy
    setattr(self, "_chrome_block_recovery_exhausted", None)

    # Format proxy URL (tinyproxy and jq are preinstalled in the base VM image).
    proxy_url = proxy_pool._format_proxy_url(current_proxy)
    # Compose the upstream username with the same country-pin logic
    # `_format_proxy_url` applies. Without this the tinyproxy Upstream line
    # goes out as a bare `user:pass` and DataImpulse's LB rotates across
    # the global residential pool — landing on EU/SA/AS exits that get
    # blocked on US-only sites (tripadvisor, kohls, macys). Verified
    # 2026-04-09: task b7895e80 hit tripadvisor's "Access temporarily
    # restricted" page with campus IP the host IP showing through.
    # DataImpulse's documented ``sessid.<value>`` parameter pins all upstream
    # connections to one residential exit for about 30 minutes. A malformed
    # session parameter silently falls back to per-request IP rotation, which
    # makes Google reject Scholar -> /sorry redirect chains with an IP mismatch.
    upstream_user = _select_upstream_proxy_username(
        current_proxy, getattr(self, "task_id", None)
    )
    logger.info(f"Setting up proxy: {current_proxy.host}:{current_proxy.port}")

    # Configure tinyproxy to forward EVERYTHING to the residential upstream.
    # No "upstream none" bypass list — those carve-outs only matter for
    # non-Chrome traffic from the VM (apt/pip), which the agent doesn't
    # use during Chrome tasks. Chrome's own routing is controlled by the
    # PAC file, not tinyproxy. Bypass list was the cause of the kohls
    # regression introduced in 5dd81110 (verified 2026-04-07 bisect).
    proxy_commands = _tinyproxy_config_commands(
        client_password, current_proxy, upstream_user
    )
    proxy_commands.extend(
        [
            f"echo 'export http_proxy={proxy_url}' >> ~/.bashrc",
            f"echo 'export https_proxy={proxy_url}' >> ~/.bashrc",
            f"echo 'export HTTP_PROXY={proxy_url}' >> ~/.bashrc",
            f"echo 'export HTTPS_PROXY={proxy_url}' >> ~/.bashrc",
        ]
    )

    # Execute all proxy configuration commands
    for cmd in proxy_commands:
        try:
            _run_checked_proxy_command(self, cmd)
        except Exception as e:
            logger.error(f"Failed to execute proxy setup command: {e}")
            proxy_pool.mark_proxy_failed(current_proxy)
            raise

    # Require the previous task listener to be gone. The base image may run an
    # unrelated tinyproxy on another port, so guard the task's port rather than
    # every process named tinyproxy.
    _restart_tinyproxy(self, client_password)

    # Verify tinyproxy is running and proxy actually works.
    # VM server's /execute endpoint doesn't reliably return stdout in the
    # response dict, so we write results to a file and read them back via
    # the stdout parameter (which saves output to cache_dir).
    # Retry verification up to 3 times since upstream proxy can be transiently slow.
    PROXY_VERIFY_RETRIES = 3
    time.sleep(1)  # Listener PID is already alive; allow upstream startup to settle.
    proxy_ok = False
    verify_output = ""
    last_verify_result = None
    cache_path = os.path.join(self.cache_dir, "proxy_verify_output.txt")
    try:
        if os.path.exists(cache_path):
            os.remove(cache_path)
    except OSError:
        pass
    for verify_attempt in range(PROXY_VERIFY_RETRIES):
        try:
            self._execute_setup(
                [
                    "{"
                    " echo '=== TINYPROXY ===' && "
                    "if _pid=$(cat /tmp/osworld_tinyproxy.pid 2>/dev/null) "
                    '&& kill -0 "$_pid" 2>/dev/null; '
                    "then ps -p \"$_pid\" -o pid=,args=; else echo 'NOT_RUNNING'; fi;"
                    " echo '=== PROXY_IP ===' && curl -s --max-time 15 --retry 2 --retry-delay 3 -x http://127.0.0.1:18888 http://httpbin.org/ip 2>&1;"
                    " echo '=== PROXY_IP_FALLBACK ===' && curl -s --max-time 15 --retry 2 --retry-delay 3 -x http://127.0.0.1:18888 'https://api.ipify.org?format=json' 2>&1;"
                    " echo '=== PROXY_IP_FALLBACK_2 ===' && curl -s --max-time 15 --retry 2 --retry-delay 3 -x http://127.0.0.1:18888 'https://ipv4.icanhazip.com' 2>&1;"
                    " echo '=== DIRECT_IP ===' && curl -s --max-time 5 http://httpbin.org/ip 2>&1;"
                    " echo '=== DIRECT_IP_FALLBACK ===' && curl -s --max-time 5 'https://api.ipify.org?format=json' 2>&1;"
                    " echo '=== TINYPROXY_LOG ===' && tail -n 50 /tmp/tinyproxy.log 2>&1;"
                    "} > /tmp/proxy_verify.txt 2>&1"
                ],
                shell=True,
            )
            self._execute_setup(
                ["cat /tmp/proxy_verify.txt"],
                stdout="proxy_verify_output.txt",
                shell=True,
            )
            verify_output = ""
            if os.path.exists(cache_path):
                with open(cache_path) as f:
                    verify_output = f.read()

            verify_result = parse_proxy_verify_output(verify_output)
            last_verify_result = verify_result
            if verify_result.reason == "not_running":
                logger.error(
                    "Proxy verification FAILED: tinyproxy is NOT running inside VM.\n%s",
                    verify_output[:500],
                )
                break  # Not a transient issue, no point retrying
            elif verify_result.ok:
                logger.info(
                    "Proxy verification OK. proxy_ip=%s, direct_ip=%s",
                    verify_result.proxy_ip,
                    verify_result.direct_ip,
                )
                proxy_ok = True
                break
            elif verify_result.reason == "upstream_unreachable":
                logger.warning(
                    "Proxy verification attempt %d/%d: tinyproxy running but upstream unreachable.\n%s",
                    verify_attempt + 1,
                    PROXY_VERIFY_RETRIES,
                    verify_output[:500],
                )
            elif verify_result.reason == "proxy_bypassed":
                logger.warning(
                    "Proxy verification attempt %d/%d: proxy egress matched direct egress (%s); "
                    "rejecting direct-fallback false positive.\n%s",
                    verify_attempt + 1,
                    PROXY_VERIFY_RETRIES,
                    verify_result.proxy_ip,
                    verify_output[:500],
                )
            else:
                logger.warning(
                    "Proxy verification attempt %d/%d rejected "
                    "(reason=%s, proxy_ip=%s, direct_ip=%s): %s",
                    verify_attempt + 1,
                    PROXY_VERIFY_RETRIES,
                    verify_result.reason,
                    verify_result.proxy_ip,
                    verify_result.direct_ip,
                    verify_output[:500],
                )

            if verify_attempt < PROXY_VERIFY_RETRIES - 1:
                provider = (getattr(current_proxy, "provider", None) or "").lower()
                if provider == "dataimpulse" and verify_result.reason in {
                    "proxy_insufficient_samples",
                    "proxy_unstable",
                    "upstream_unreachable",
                }:
                    logger.warning(
                        "Rotating DataImpulse sticky session after proxy verification "
                        "failure (reason=%s)",
                        verify_result.reason,
                    )
                    _rotate_proxy_session(self, client_password, current_proxy)
                    time.sleep(1)
                else:
                    time.sleep(5)  # Retry the current session for other failures.
        except RuntimeError:
            raise
        except Exception as e:
            if verify_attempt == PROXY_VERIFY_RETRIES - 1:
                raise RuntimeError(f"Proxy verification error: {e}") from e
            logger.warning(
                "Proxy verification attempt %d/%d error: %s",
                verify_attempt + 1,
                PROXY_VERIFY_RETRIES,
                e,
            )
            time.sleep(5)

    if not proxy_ok:
        verify_summary = (
            ""
            if last_verify_result is None
            else (
                " Last verification: "
                f"reason={last_verify_result.reason}, "
                f"proxy_ip={last_verify_result.proxy_ip}, "
                f"direct_ip={last_verify_result.direct_ip}."
            )
        )
        raise RuntimeError(
            f"Proxy setup failed: tinyproxy not functional after {PROXY_VERIFY_RETRIES} verification attempts. "
            f"{verify_summary} "
            f"Last output: {verify_output[:300]}"
        )

    if USE_CHROME_PAC_PROXY_MODE:
        # Write PAC file on VM so Chrome uses proxy only for task traffic; background
        # (optimizationguide-pa.googleapis.com, edgedl.me.gvt1.com, etc.) goes DIRECT.
        pac_local = None
        try:
            task_id = getattr(self, "task_id", None)
            full_proxy_task = task_uses_full_chrome_proxy(task_id)
            scholar_proxy_task = task_uses_scholar_chrome_proxy(task_id)
            pac_content = chrome_proxy_pac_content_for_task(task_id)
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".pac", delete=False, encoding="utf-8"
            ) as f:
                f.write(pac_content)
                pac_local = f.name
            uploads = [{"local_path": pac_local, "path": PROXY_PAC_VM_PATH}]
            mkdir_result = self._execute_setup(
                [f"mkdir -p {os.path.dirname(PROXY_PAC_VM_PATH)}"], shell=True
            )
            if (
                not isinstance(mkdir_result, dict)
                or mkdir_result.get("returncode") != 0
            ):
                raise RuntimeError("failed to create PAC directory")
            self._upload_file_setup(uploads)
            logger.info(
                "Uploaded proxy PAC to VM (%s)",
                "full external proxy for task"
                if full_proxy_task
                else (
                    "Scholar and Google challenge hosts share one sticky exit"
                    if scholar_proxy_task
                    else "Chrome background traffic excluded"
                ),
            )
        except Exception as e:
            _raise_if_proxy_setup_failed("PAC upload", e)
        finally:
            if pac_local and os.path.exists(pac_local):
                try:
                    os.unlink(pac_local)
                except Exception:
                    pass

        # Serve the PAC file over HTTP — Chrome on Linux silently ignores
        # file:// PAC URLs, so we need an HTTP server for the PAC to work.
        pac_dir = os.path.dirname(PROXY_PAC_VM_PATH)
        try:
            self._execute_setup(
                [
                    f"pkill -f '[p]ython3 -m http[.]server {PROXY_PAC_HTTP_PORT}( |$)' "
                    "2>/dev/null || true"
                ],
                shell=True,
            )
            self._execute_setup(
                [
                    f"nohup python3 -m http.server {PROXY_PAC_HTTP_PORT}"
                    f" --directory {pac_dir}"
                    f" --bind 127.0.0.1"
                    f" >/tmp/pac_http_server.log 2>&1 &"
                ],
                shell=True,
            )
            # Verify PAC HTTP server is reachable. Poll inside the VM: on a
            # loaded host python3 can take several seconds to bind the port.
            pac_check = (
                self._execute_setup(
                    [
                        "for _i in $(seq 20); do "
                        f"curl -sf http://127.0.0.1:{PROXY_PAC_HTTP_PORT}/proxy_exclude_background.pac -o /dev/null"
                        " && echo PAC_HTTP_OK && exit 0; sleep 0.5; done; "
                        "tail -c 300 /tmp/pac_http_server.log; exit 1"
                    ],
                    shell=True,
                )
                or {}
            )
            pac_check_output = (
                f"{pac_check.get('output', '')}{pac_check.get('error', '')}"
            )
            if (
                "returncode" not in pac_check
                or int(pac_check["returncode"] or 0) != 0
                or "PAC_HTTP_OK" not in pac_check_output
            ):
                raise RuntimeError(
                    "PAC HTTP reachability check failed "
                    f"(returncode={pac_check.get('returncode', 'no response')}): "
                    f"{pac_check_output[-300:]}"
                )
            logger.info(
                "PAC HTTP server running on VM port %d — Chrome will load PAC via HTTP",
                PROXY_PAC_HTTP_PORT,
            )
        except Exception as e:
            _raise_if_proxy_setup_failed("PAC HTTP server", e)

    try:
        logger.info(
            f"Proxy setup completed successfully for {current_proxy.host}:{current_proxy.port}"
        )
        try:
            if USE_CHROME_PAC_PROXY_MODE:
                self._configure_chrome_proxy_policy(
                    client_password=client_password, enable=True
                )
            else:
                # Ensure no stale PAC policy overrides proxy-server behavior.
                self._configure_chrome_proxy_policy(
                    client_password=client_password, enable=False
                )
        except Exception as e:
            _raise_if_proxy_setup_failed("managed policy", e)
        proxy_pool.mark_proxy_success(current_proxy)
    except Exception as e:
        logger.error(f"Failed to reload environment variables: {e}")
        proxy_pool.mark_proxy_failed(current_proxy)
        raise
