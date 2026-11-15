from __future__ import annotations

from desktop_env.controllers.setup import *
from desktop_env.controllers.setup import (
    _DIRECT_CONNECTION_PROXIES,
    _SETUP_POST_SETUP_DELAY_ENV,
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
from desktop_env.controllers.recording_policy import (
    recording_enabled,
    recording_unavailable_reason,
)
from desktop_env.qga_policy import qga_allowed_for_current_mode


def reset_cache_dir(self, cache_dir: str):
    self.cache_dir = cache_dir


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _qga_setup_hot_path_requested() -> bool:
    if not qga_allowed_for_current_mode():
        return False
    return (
        _env_flag("OSWORLD_QGA_HOT_PATH", False)
        or _env_flag("OSWORLD_QGA_EXECUTE_FIRST", False)
        or _env_flag("OSWORLD_CPLUS_HOST_HEALTH_FIRST", False)
    )


def _config_can_run_via_qga(config: List[Dict[str, Any]]) -> bool:
    qga_safe_types = {
        "execute",
        "command",
        "sleep",
        "activate_window",
        "close_window",
    }
    return all((cfg.get("type") in qga_safe_types) for cfg in config)


def _should_use_qga_setup_hot_path(self, config: List[Dict[str, Any]]) -> bool:
    return bool(
        getattr(self, "_qga_client", None) is not None
        and _qga_setup_hot_path_requested()
        and _config_can_run_via_qga(config)
    )


def _wait_for_vm_connection(self) -> bool:
    """Wait for VM server (port 5000) to be reachable. Returns True if connected, False on failure.

    Checks /platform (Flask liveness) and /setup/upload (registered upload route)
    to ensure the VM is fully ready for setup operations. /platform is preferred
    over /terminal as a liveness probe because /terminal invokes pyatspi and can
    hang past the 15s timeout under heavy VM load (Chrome + GIMP + Terminal +
    VS Code all open) — even after a Flask restart unwedges the HTTP server,
    /terminal can still time out because the AT-SPI bus is independent of Flask.
    """
    if not (self.vm_ip or "").strip():
        logger.error(
            "VM has no IP (instance may be terminated or not ready). Skipping connection retries."
        )
        return False
    # Read at runtime so VM-replace retry can set SETUP_CONNECT_INITIAL_DELAY=120 before creating new env
    initial_delay = float(
        os.getenv("SETUP_CONNECT_INITIAL_DELAY", str(SETUP_CONNECT_INITIAL_DELAY))
    )
    if initial_delay > 0:
        logger.info(
            "Waiting %.0fs before first connection attempt (SETUP_CONNECT_INITIAL_DELAY)...",
            initial_delay,
        )
        time.sleep(initial_delay)
    logger.info("try to connect %s", self.http_server)
    # Endpoints that must respond before we consider the VM ready.
    # /platform — trivial Flask liveness (returns platform.system()); no pyatspi.
    # /setup/upload — needed by _download_setup; GET returns 405 (POST-only) but
    #   that proves the route is registered.
    endpoints_to_check = ["/platform", "/setup/upload"]
    last_exc = None
    last_exc_endpoint: Optional[str] = None
    start_time = time.time()
    max_time_sec = float(
        os.getenv("SETUP_CONNECT_MAX_TIME_SEC", str(SETUP_CONNECT_MAX_TIME_SEC))
    )
    for retry in range(MAX_RETRIES):
        elapsed = time.time() - start_time
        if max_time_sec > 0 and elapsed >= max_time_sec:
            logger.error(
                "Giving up connection to %s after %.0fs (SETUP_CONNECT_MAX_TIME_SEC=%.0f). "
                "Last error on %s: %s",
                self.http_server,
                elapsed,
                max_time_sec,
                last_exc_endpoint or "?",
                last_exc,
            )
            return False
        current_endpoint = None
        try:
            for endpoint in endpoints_to_check:
                current_endpoint = endpoint
                # Accept any HTTP response (even 405/4xx) — it proves the server
                # is listening.  Only connection errors / timeouts mean "not ready".
                requests.get(
                    self.http_server + endpoint,
                    timeout=SETUP_CONNECT_TRY_TIMEOUT,
                )
            logger.info(
                "VM connection verified on all endpoints: %s", endpoints_to_check
            )
            return True
        except Exception as e:
            last_exc = e
            last_exc_endpoint = current_endpoint
            if retry < MAX_RETRIES - 1:
                time.sleep(SETUP_CONNECT_RETRY_INTERVAL)
                logger.info("retry: %d/%d", retry + 1, MAX_RETRIES)
    logger.error(
        "Could not connect to %s after %d attempts. Last error: %s. "
        "Ensure (1) the OSWorld server is running on the VM (it may need 1–2 min after boot; set "
        "SETUP_CONNECT_INITIAL_DELAY=60 or 120), (2) port 5000 is open in the VM's security group "
        "for your client IP (or 0.0.0.0/0 if acceptable). "
        "Tune SETUP_CONNECT_INITIAL_DELAY, SETUP_CONNECT_RETRY_INTERVAL, SETUP_CONNECT_MAX_RETRIES, SETUP_CONNECT_MAX_TIME_SEC.",
        self.http_server,
        MAX_RETRIES,
        last_exc,
    )
    return False


def _run_debug_reuse_cleanup(self) -> None:
    """Kill task-related processes when reusing a debug instance (clean slate for new task).
    Close all programs so the next task starts with a clean desktop (one app per task)."""
    # killall by exact name; then pkill -f to catch variants (soffice.bin, gimp-2.0, code, etc.)
    kill_cmd = (
        "killall -9 google-chrome chrome chromium chromium-browser socat libreoffice soffice vlc "
        "firefox gedit nautilus file-roller evince gimp audacity 2>/dev/null; "
        "pkill -9 -f 'soffice|libreoffice|gimp|vlc|chromium|google-chrome|firefox|code.*--no-sandbox|nautilus|gedit|evince|audacity' 2>/dev/null; "
        "rm -rf ~/.config/google-chrome/Singleton* ~/.config/chromium/Singleton* 2>/dev/null; true"
    )
    logger.info(
        "Debug mode: killing all task-related processes from previous runs (reused instance cleanup)..."
    )
    self._execute_setup([kill_cmd], shell=True)
    logger.info("Debug mode: waiting 2s after kill before running setup steps.")
    time.sleep(2)


def _ensure_vm_packages(self) -> None:
    """Install xdotool/xclip and Microsoft core fonts on the VM if missing.
    xdotool/xclip are needed for typing special characters and clipboard paste.
    MS core fonts (Times New Roman, Arial, etc.) are needed by LibreOffice tasks.

    Cached per controller: a successful check is only performed once per VM
    lifetime. The dpkg query takes 16-42s on cold VMs over HTTP even when
    every package is already installed, so per-task re-checks waste setup time.
    Snapshot reverts produce a fresh DesktopEnv (and a fresh controller) so
    the check still runs once per fresh image.
    """
    if self._vm_packages_checked:
        return
    if os.getenv("SKIP_VM_PACKAGE_CHECK", "1") == "1":
        self._vm_packages_checked = True
        return
    cmd = (
        "dpkg -s xdotool xclip ttf-mscorefonts-installer >/dev/null 2>&1 || "
        "(echo 'password' | sudo -S apt-get update -qq && "
        "echo 'ttf-mscorefonts-installer msttcorefonts/accepted-mscorefonts-eula select true' | sudo debconf-set-selections && "
        "echo 'password' | sudo -S DEBIAN_FRONTEND=noninteractive apt-get install -y -qq xdotool xclip ttf-mscorefonts-installer && "
        "echo 'password' | sudo -S fc-cache -f)"
    )
    try:
        r = requests.post(
            self.http_server + "/setup/execute",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"command": cmd, "shell": True}),
            timeout=120,
        )
        if r.status_code == 200:
            logger.info("VM packages OK (xdotool, xclip, msttcorefonts)")
            self._vm_packages_checked = True
        else:
            logger.warning("VM package install returned status %d", r.status_code)
    except Exception as e:
        logger.warning("Failed to ensure VM packages: %s", e)


def _start_setup_recorder(self) -> None:
    """Start a host-side recorder shared with PythonController via the registry."""
    if not recording_enabled():
        logger.info(
            "Recording disabled via %s; skipping host recorder.",
            recording_unavailable_reason(),
        )
        return
    if not host_recorder.supports_raw_vnc_provider(getattr(self, "provider_name", "")):
        logger.info(
            "Provider %s does not expose a raw host-side VNC stream; skipping host recorder.",
            getattr(self, "provider_name", "") or "?",
        )
        return
    if not self.vnc_port:
        logger.warning("SetupController has no vnc_port; skipping host recorder.")
        return
    if self._host_recorder is not None and self._host_recorder.is_running():
        logger.info("Setup host recorder already running; reusing.")
        return
    try:
        rec = host_recorder.get_or_create(
            self._vm_host,
            self.vnc_port,
            vm_ip=self.vm_ip,
            server_port=self.server_port,
        )
        if rec.is_running():
            self._host_recorder = rec
            self.recording_start_time = datetime.now().strftime("%Y%m%d@%H%M%S")
            logger.info("Reusing existing host recorder for setup.")
            return
        if rec.start():
            self._host_recorder = rec
            self.recording_start_time = datetime.now().strftime("%Y%m%d@%H%M%S")
            logger.info("Started host recorder for setup: %s", rec)
        else:
            logger.warning("Could not start host recorder for setup.")
    except Exception as e:
        logger.warning("Could not start host recorder for setup: %s", e)


def _save_setup_failure_recording(self) -> Optional[str]:
    """Stop the host recorder and save the file under /tmp/osworld-setup-failures.

    Returns the destination path on success, None otherwise.
    """
    if self._host_recorder is None:
        logger.warning("No active host recorder; cannot save setup failure recording.")
        return None
    out_dir = "/tmp/osworld-setup-failures"
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    task_id = self.task_id or "unknown"
    # Sanitize task_id for filenames.
    safe_task = re.sub(r"[^A-Za-z0-9._-]", "_", str(task_id))
    dest = os.path.join(out_dir, f"{safe_task}-{ts}.mp4")
    try:
        ok = self._host_recorder.stop(dest, save=True)
    finally:
        self._host_recorder = None
    if ok:
        return dest
    return None


def setup(
    self,
    config: List[Dict[str, Any]],
    use_proxy: bool = False,
    run_debug_reuse_cleanup: bool = True,
    adaptive_settle_pre_sleep: Optional[float] = 10.0,
) -> bool:
    """
    Args:
        config (List[Dict[str, Any]]): list of dict like {str: Any}. each
          config dict has the structure like
            {
                "type": str, corresponding to the `_{:}_setup` methods of
                  this class
                "parameters": dict like {str, Any} providing the keyword
                  parameters
            }
    """
    self.use_proxy = use_proxy
    qga_only_setup = _should_use_qga_setup_hot_path(self, config)
    if qga_only_setup:
        logger.info(
            "QGA setup hot path: skipping Flask readiness for QGA-safe setup config."
        )
    elif not self._wait_for_vm_connection():
        return False
    if run_debug_reuse_cleanup and os.getenv("OSWORLD_DEBUG_MODE", "0") == "1":
        self._run_debug_reuse_cleanup()

    # Ensure xdotool and xclip are installed (needed for typing special chars and clipboard)
    if qga_only_setup:
        logger.info("QGA setup hot path: skipping Flask package probe.")
    else:
        self._ensure_vm_packages()

    # Start screen recording only after env is ready (SETUP_CONNECT_INITIAL_DELAY + connection). Single place for task recording.
    # RECORDING=0 skips the recorder entirely. ffmpeg eats
    # ~700MB guest RAM which causes OOM under GT-Rollout where the recording
    # is unused anyway.
    self.recording_start_time = None
    self._start_setup_recorder()

    for i, cfg in enumerate(config):
        config_type: str = cfg["type"]
        parameters: Dict[str, Any] = cfg["parameters"]

        # Assumes all the setup the functions should follow this name
        # protocol
        setup_function: str = "_{:}_setup".format(config_type)
        assert hasattr(self, setup_function), (
            f"Setup controller cannot find init function {setup_function}"
        )

        try:
            logger.info(f"Executing setup step {i + 1}/{len(config)}: {setup_function}")
            logger.debug(f"Setup parameters: {parameters}")
            getattr(self, setup_function)(**parameters)
            logger.info(f"SETUP COMPLETED: {setup_function}({str(parameters)})")
        except Exception as e:
            logger.error(
                f"SETUP FAILED at step {i + 1}/{len(config)}: {setup_function}({str(parameters)})"
            )
            logger.error(f"Error details: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            # Save host-side video recording so we can inspect what happened
            try:
                saved_path = self._save_setup_failure_recording()
                if saved_path:
                    logger.error("Setup failure recording saved at: %s", saved_path)
            except Exception as save_err:
                logger.warning("Failed to save setup failure recording: %s", save_err)
            raise Exception(f"Setup step {i + 1} failed: {setup_function} - {e}") from e

    # Post-setup settle time so windows/apps finish rendering before the run starts.
    # Explicit env override wins; otherwise pick per-task (heavy → 60s, else 10s).
    if _SETUP_POST_SETUP_DELAY_ENV is not None:
        post_delay = float(_SETUP_POST_SETUP_DELAY_ENV)
        source = "SETUP_POST_SETUP_DELAY env"
    else:
        post_delay = post_setup_delay_for(getattr(self, "task_id", "") or "")
        source = "per-task default"
    if post_delay > 0:
        if qga_only_setup:
            logger.info("QGA setup hot path: skipping Flask-backed post-setup settle.")
            return True
        if adaptive_settle_pre_sleep is not None:
            _pre_sleep = float(adaptive_settle_pre_sleep)
            _adaptive_cap = max(0.0, post_delay - _pre_sleep)
            logger.info(
                "Post-setup adaptive settle: pre-sleep=%.0fs then cap=%.0fs interval=5s consecutive=3 (%s)...",
                _pre_sleep,
                _adaptive_cap,
                source,
            )
            time.sleep(_pre_sleep)
            if _adaptive_cap > 0:
                _setup_adaptive_settle(
                    self.http_server,
                    max_s=_adaptive_cap,
                    interval=5.0,
                    consecutive=3,
                )
        else:
            logger.info(
                "Post-setup settle wait: sleeping %.0fs (%s)...", post_delay, source
            )
            time.sleep(post_delay)

    return True
