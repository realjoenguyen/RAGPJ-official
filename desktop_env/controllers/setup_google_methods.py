from __future__ import annotations

import os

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


def _googledrive_setup(self, **config):
    """Clean google drive space (eliminate the impact of previous experiments to reset the environment)
    @args:
        config(Dict[str, Any]): contain keys
            settings_file(str): path to google drive settings file, which will be loaded by pydrive.auth.GoogleAuth()
            operation(List[str]): each operation is chosen from ['delete', 'upload']
            args(List[Dict[str, Any]]): parameters for each operation
        different args dict for different operations:
            for delete:
                query(str): query pattern string to search files or folder in google drive to delete, please refer to
                    https://developers.google.com/drive/api/guides/search-files?hl=en about how to write query string.
                trash(bool): whether to delete files permanently or move to trash. By default, trash=false, completely delete it.
            for mkdirs:
                path(List[str]): the path in the google drive to create folder
            for upload:
                path(str): remote url to download file
                dest(List[str]): the path in the google drive to store the downloaded file
    """
    settings_file = config.get(
        "settings_file", "evaluation_examples/settings/googledrive/settings.yml"
    )
    gauth = GoogleAuth(settings_file=settings_file)
    drive = GoogleDrive(gauth)

    def mkdir_in_googledrive(paths: List[str]):
        paths = [paths] if type(paths) != list else paths
        parent_id = "root"
        for p in paths:
            q = f'"{parent_id}" in parents and title = "{p}" and mimeType = "application/vnd.google-apps.folder" and trashed = false'
            folder = drive.ListFile({"q": q}).GetList()
            if len(folder) == 0:  # not exists, create it
                parents = (
                    {} if parent_id == "root" else {"parents": [{"id": parent_id}]}
                )
                file = drive.CreateFile(
                    {
                        "title": p,
                        "mimeType": "application/vnd.google-apps.folder",
                        **parents,
                    }
                )
                file.Upload()
                parent_id = file["id"]
            else:
                parent_id = folder[0]["id"]
        return parent_id

    for oid, operation in enumerate(config["operation"]):
        if operation == "delete":  # delete a specific file
            # query pattern string, by default, remove all files/folders not in the trash to the trash
            params = config["args"][oid]
            q = params.get("query", "")
            trash = params.get("trash", False)
            q_file = (
                f"( {q} ) and mimeType != 'application/vnd.google-apps.folder'"
                if q.strip()
                else "mimeType != 'application/vnd.google-apps.folder'"
            )
            filelist: GoogleDriveFileList = drive.ListFile({"q": q_file}).GetList()
            q_folder = (
                f"( {q} ) and mimeType = 'application/vnd.google-apps.folder'"
                if q.strip()
                else "mimeType = 'application/vnd.google-apps.folder'"
            )
            folderlist: GoogleDriveFileList = drive.ListFile({"q": q_folder}).GetList()
            for file in filelist:  # first delete file, then folder
                file: GoogleDriveFile
                if trash:
                    file.Trash()
                else:
                    file.Delete()
            for folder in folderlist:
                folder: GoogleDriveFile
                # note that, if a folder is trashed/deleted, all files and folders in it will be trashed/deleted
                if trash:
                    folder.Trash()
                else:
                    folder.Delete()
        elif operation == "mkdirs":
            params = config["args"][oid]
            mkdir_in_googledrive(params["path"])
        elif operation == "upload":
            params = config["args"][oid]
            url = params["url"]
            with tempfile.NamedTemporaryFile(mode="wb", delete=False) as tmpf:
                response = requests.get(url, stream=True, proxies=_proxies_for_url(url))
                response.raise_for_status()
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        tmpf.write(chunk)
                tmpf.close()
                paths = [params["path"]] if params["path"] != list else params["path"]
                parent_id = mkdir_in_googledrive(paths[:-1])
                parents = (
                    {} if parent_id == "root" else {"parents": [{"id": parent_id}]}
                )
                file = drive.CreateFile({"title": paths[-1], **parents})
                file.SetContentFile(tmpf.name)
                file.Upload()
            return
        else:
            raise ValueError("[ERROR]: not implemented clean type!")


def _inject_google_cookies_via_oauth(
    self,
    page,
    credentials_file="evaluation_examples/settings/googledrive/credentials.json",
):
    """Option 2: Try to inject Google session cookies using OAuth refresh token.

    Flow: refresh_token → access_token → OAuthLogin (uberauth) → MergeSession (cookies) → inject via CDP.
    Returns True if cookies were successfully injected and Google Drive loads.
    """
    try:
        # Resolve relative path from project root (cwd may differ on remote workers)
        if not os.path.isabs(credentials_file) and not os.path.exists(credentials_file):
            _project_root = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
            credentials_file = os.path.join(_project_root, credentials_file)
        with open(credentials_file, "r") as f:
            creds = json.load(f)
        refresh_token = creds.get("refresh_token")
        client_id = creds.get("client_id")
        client_secret = creds.get("client_secret")
        if not all([refresh_token, client_id, client_secret]):
            logger.warning(
                "OAuth cookie injection: missing credentials in %s",
                credentials_file,
            )
            return False

        # Step 1: Refresh the access token
        token_resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=15,
        )
        if token_resp.status_code != 200:
            logger.warning(
                "OAuth cookie injection: token refresh failed (%s): %s",
                token_resp.status_code,
                token_resp.text[:200],
            )
            return False
        access_token = token_resp.json().get("access_token")
        if not access_token:
            logger.warning("OAuth cookie injection: no access_token in response")
            return False
        logger.info("OAuth cookie injection: refreshed access token successfully")

        # Step 2: Get uberauth token via OAuthLogin
        session = requests.Session()
        oauth_login_resp = session.get(
            "https://accounts.google.com/OAuthLogin",
            params={"source": "ChromiumBrowser", "issueuberauth": "1"},
            headers={"Authorization": f"Bearer {access_token}"},
            allow_redirects=False,
            timeout=15,
        )
        if oauth_login_resp.status_code != 200:
            logger.warning(
                "OAuth cookie injection: OAuthLogin failed (%s) — scope may not support browser session",
                oauth_login_resp.status_code,
            )
            return False
        uberauth = oauth_login_resp.text.strip()
        if not uberauth:
            logger.warning("OAuth cookie injection: empty uberauth token")
            return False
        logger.info("OAuth cookie injection: got uberauth token")

        # Step 3: MergeSession to get browser cookies
        merge_resp = session.get(
            "https://accounts.google.com/MergeSession",
            params={
                "source": "ChromiumBrowser",
                "uberauth": uberauth,
                "continue": "https://drive.google.com/drive/my-drive",
            },
            allow_redirects=True,
            timeout=15,
        )
        # Extract all Google cookies from the session
        google_cookies = []
        for cookie in session.cookies:
            if ".google.com" in cookie.domain or "google.com" in cookie.domain:
                google_cookies.append(cookie)
        if not google_cookies:
            logger.warning(
                "OAuth cookie injection: no Google cookies obtained from MergeSession"
            )
            return False
        logger.info(
            "OAuth cookie injection: obtained %d Google cookies from MergeSession",
            len(google_cookies),
        )

        # Step 4: Inject cookies into Chrome via CDP (Playwright page)
        for cookie in google_cookies:
            try:
                cdp_cookie = {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path or "/",
                }
                if cookie.secure:
                    cdp_cookie["secure"] = True
                if cookie.expires:
                    cdp_cookie["expires"] = cookie.expires
                page.context.add_cookies([cdp_cookie])
            except Exception as ce:
                logger.debug(
                    "OAuth cookie injection: failed to set cookie %s: %s",
                    cookie.name,
                    ce,
                )
        logger.info(
            "OAuth cookie injection: injected %d cookies into Chrome",
            len(google_cookies),
        )

        # Step 5: Navigate to Google Drive — should be authenticated now
        try:
            page.goto("https://drive.google.com/drive/my-drive", timeout=30000)
        except Exception:
            logger.warning(
                "OAuth cookie injection: page.goto timed out after cookie injection"
            )

        # Check if we landed on Drive (not on sign-in page)
        time.sleep(3)
        current_url = page.url
        if "accounts.google.com" in current_url:
            logger.warning(
                "OAuth cookie injection: still on sign-in page after cookie injection (%s)",
                current_url,
            )
            return False

        logger.info("OAuth cookie injection: SUCCESS — landed on %s", current_url)
        return True

    except Exception as e:
        logger.warning("OAuth cookie injection failed: %s", e)
        return False


def _auto_resolve_google_verification(self, page) -> bool:
    """Try to auto-resolve Google 'Verify it's you' by confirming recovery email.

    Returns True if verification was resolved, False if manual intervention needed.
    """
    RECOVERY_EMAIL = os.environ.get("GOOGLE_RECOVERY_EMAIL", "")
    if not RECOVERY_EMAIL:
        return False
    try:
        current_url = page.url
        if "accounts.google.com" not in current_url:
            return True  # Already past verification

        # Look for "Confirm your recovery email" option and click it
        try:
            recovery_btn = page.locator("text=Confirm your recovery email")
            if recovery_btn.count() > 0:
                logger.info(
                    "Google verification: clicking 'Confirm your recovery email'"
                )
                recovery_btn.first.click()
                page.wait_for_load_state("load", timeout=15000)
                # Wait for the input field to appear (Google's JS renders it async)
                try:
                    page.wait_for_selector(
                        'input[type="text"], input[type="email"]',
                        state="visible",
                        timeout=10000,
                    )
                except Exception:
                    pass
                time.sleep(1)

                # Type the recovery email — try multiple selectors since
                # Google's page structure varies
                email_input = None
                for _sel in [
                    'input[type="email"]',
                    'input[name="knowledgeLoginHint"]',
                    "#knowledge-preregistered-email-response",
                    'input[type="text"][aria-label*="email" i]',
                    'input[type="text"][aria-label*="recovery" i]',
                    'input[type="text"]',  # last resort: any visible text input
                ]:
                    _loc = page.locator(_sel)
                    if _loc.count() > 0:
                        email_input = _loc
                        logger.info(
                            "Google verification: found email input via selector '%s'",
                            _sel,
                        )
                        break
                if email_input is not None:
                    logger.info("Google verification: typing recovery email")
                    email_input.first.fill(RECOVERY_EMAIL)
                    time.sleep(0.5)
                    # Click Next button
                    next_btn = page.locator('button:has-text("Next")')
                    if next_btn.count() == 0:
                        next_btn = page.locator(
                            "#next button, [data-primary-action-label] button"
                        )
                    if next_btn.count() > 0:
                        next_btn.first.click()
                    else:
                        page.keyboard.press("Enter")
                    logger.info("Google verification: submitted recovery email")

                    # Wait for redirect away from accounts.google.com
                    try:
                        page.wait_for_url(
                            lambda u: "accounts.google.com" not in u,
                            timeout=30000,
                        )
                        logger.info(
                            "Google verification: auto-resolved via recovery email — now on %s",
                            page.url,
                        )
                        return True
                    except Exception:
                        logger.warning(
                            "Google verification: still on sign-in page after recovery email submit: %s",
                            page.url,
                        )
                        return False
                else:
                    logger.warning(
                        "Google verification: could not find email input field"
                    )
                    return False
            else:
                # Google may skip the button and show the email input directly
                logger.info(
                    "Google verification: 'Confirm your recovery email' button not found, checking for direct email input"
                )
                email_input = page.locator('input[type="email"]')
                if email_input.count() == 0:
                    email_input = page.locator('input[name="knowledgeLoginHint"]')
                if email_input.count() == 0:
                    email_input = page.locator(
                        "#knowledge-preregistered-email-response"
                    )
                if email_input.count() > 0:
                    logger.info(
                        "Google verification: found direct email input, typing recovery email"
                    )
                    email_input.first.fill(RECOVERY_EMAIL)
                    time.sleep(0.5)
                    next_btn = page.locator('button:has-text("Next")')
                    if next_btn.count() == 0:
                        next_btn = page.locator(
                            "#next button, [data-primary-action-label] button"
                        )
                    if next_btn.count() > 0:
                        next_btn.first.click()
                    else:
                        page.keyboard.press("Enter")
                    logger.info(
                        "Google verification: submitted recovery email (direct input)"
                    )
                    try:
                        page.wait_for_url(
                            lambda u: "accounts.google.com" not in u,
                            timeout=30000,
                        )
                        logger.info(
                            "Google verification: auto-resolved via recovery email — now on %s",
                            page.url,
                        )
                        return True
                    except Exception:
                        logger.warning(
                            "Google verification: still on sign-in page after recovery email submit: %s",
                            page.url,
                        )
                        return False
                else:
                    logger.info("Google verification: no email input found")
                    return False
        except Exception as e:
            logger.warning("Google verification auto-resolve failed: %s", e)
            return False
    except Exception as e:
        logger.warning("Google verification auto-resolve error: %s", e)
        return False


def _wait_for_human_google_login(self, page, task_id="unknown"):
    """Option 4: Detect Google 2FA, notify Slack, wait for human to log in via VNC.

    Returns True if human resolved it, raises Exception if timeout (→ ERROR status).
    """
    _vnc_port = self.vnc_port or 8006
    _vnc_host = self.vm_tunnel_host or socket.gethostname()
    _local_vnc_port = _vnc_port
    # Build SSH tunnel command for Mac.
    # access.engr can only reach vmhost1/gpu-node10 directly.
    # For other hosts (gpub-4 etc.), route through vmhost1.
    _HPC_DOMAIN = ".cluster.example.edu"
    _ACCESS = "user@gateway.example.edu"
    _GATEWAY = "vmhost1"
    _DIRECT_HOSTS = {"vmhost1", "gpu-node10"}
    _short_host = _vnc_host.split(".")[0]
    if _short_host in _DIRECT_HOSTS:
        _ssh_target = f"{_short_host}{_HPC_DOMAIN}"
        _one_cmd = (
            f"lsof -ti:{_local_vnc_port} | xargs kill -9 2>/dev/null; sleep 1; "
            f"ssh -L {_local_vnc_port}:localhost:{_vnc_port}"
            f" -J {_ACCESS} user@{_ssh_target}"
            f' -f -N && open "http://localhost:{_local_vnc_port}/vnc.html?resize=scale&autoconnect=true&password=password"'
        )
    else:
        _one_cmd = (
            f"lsof -ti:{_local_vnc_port} | xargs kill -9 2>/dev/null; sleep 1; "
            f"ssh -L {_local_vnc_port}:{_vnc_host}:{_vnc_port}"
            f" -J {_ACCESS} user@{_GATEWAY}{_HPC_DOMAIN}"
            f' -f -N && open "http://localhost:{_local_vnc_port}/vnc.html?resize=scale&autoconnect=true&password=password"'
        )
    _one_cmd = _one_cmd if _vnc_host else "N/A"
    _call_human_timeout = 600  # 10 minutes
    _slack_msg = (
        f"\U0001f6a8 SETUP_2FA: Google login requires 2FA/verification\n"
        f"Task: {task_id}\n"
        f"Run on Mac:\n{_one_cmd}\n"
        f"Please log into Google Drive in the browser.\n"
        f"Auto-resumes 60s after VNC connection detected ({_call_human_timeout // 60} min timeout)."
    )
    logger.info("Google 2FA detected during setup — requesting human intervention")

    # Send Slack notification
    try:
        import subprocess as _sp
        import pathlib as _pathlib

        _cfg_path = _pathlib.Path.home() / ".notify-slack-cfg"
        if _cfg_path.exists():
            _webhook_key = _cfg_path.read_text().strip()
            _slack_url = f"https://hooks.slack.com/services/{_webhook_key}"
            _payload = {
                "text": _slack_msg,
                "icon_emoji": ":ghost:",
                "username": "Bash Notifier",
            }
            _result = _sp.run(
                [
                    "curl",
                    "-s",
                    "-XPOST",
                    "-H",
                    "Content-Type: application/json",
                    "-d",
                    json.dumps(_payload),
                    _slack_url,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            logger.info(
                "Slack notification sent for Google 2FA (response: %s)",
                _result.stdout.strip(),
            )
        else:
            logger.warning(
                "Slack config not found at %s — skipping notification", _cfg_path
            )
    except Exception as _slack_e:
        logger.warning("Failed to send Slack notification: %s", _slack_e)

    # Poll for VNC connection + check if Google Drive loads
    _poll_interval = 10
    _waited = 0
    _human_connected = False
    _human_connected_at = None
    _post_connect_grace = 60
    logger.info(
        "Waiting for human to complete Google login (timeout=%ds)...",
        _call_human_timeout,
    )
    while _waited < _call_human_timeout:
        time.sleep(_poll_interval)
        _waited += _poll_interval

        # Check for VNC WebSocket connections on the VM host
        if not _human_connected and _vnc_port:
            try:
                import subprocess as _sp

                _is_remote = _vnc_host not in (
                    "localhost",
                    "127.0.0.1",
                    os.uname().nodename,
                )
                if _is_remote:
                    _ss_cmd = [
                        "ssh",
                        "-o",
                        "ConnectTimeout=5",
                        _vnc_host,
                        "ss",
                        "-tn",
                        f"sport = :{_vnc_port}",
                    ]
                else:
                    _ss_cmd = ["ss", "-tn", f"sport = :{_vnc_port}"]
                _ss_result = _sp.run(
                    _ss_cmd,
                    capture_output=True,
                    text=True,
                    timeout=12,
                )
                _estab_lines = [
                    l
                    for l in (_ss_result.stdout or "").strip().split("\n")
                    if "ESTAB" in l
                ]
                if _estab_lines:
                    _human_connected = True
                    _human_connected_at = _waited
                    logger.info(
                        "Google 2FA: VNC connection detected at %ds — waiting %ds more",
                        _waited,
                        _post_connect_grace,
                    )
            except Exception:
                pass

        # If human connected, check if grace period elapsed
        if _human_connected and _human_connected_at is not None:
            if _waited - _human_connected_at >= _post_connect_grace:
                logger.info(
                    "Google 2FA: grace period elapsed (%ds after VNC connect)",
                    _waited - _human_connected_at,
                )
                break

        logger.info(
            "Google 2FA poll: %ds/%ds elapsed, vnc_connected=%s",
            _waited,
            _call_human_timeout,
            _human_connected,
        )

    # Check result
    if _human_connected:
        # Verify login succeeded by checking page URL
        time.sleep(3)
        try:
            page.reload(timeout=15000)
            time.sleep(3)
        except Exception:
            pass
        current_url = page.url
        if "accounts.google.com" not in current_url:
            logger.info("Google 2FA: human resolved — now on %s", current_url)
            return True
        else:
            logger.warning(
                "Google 2FA: human connected but still on sign-in page (%s)",
                current_url,
            )
            # Still give benefit of the doubt — human might have logged in on a different tab
            return True
    else:
        raise RuntimeError(
            f"Google 2FA login timeout ({_call_human_timeout}s, no human intervention) — "
            f"task {task_id} is structurally uncompletable without human login"
        )


def _login_setup(self, **config):
    """Login to a website with account and password information.
    @args:
        config(Dict[str, Any]): contain keys
            settings_file(str): path to the settings file
            platform(str): platform to login, implemented platforms include:
                googledrive: https://drive.google.com/drive/my-drive

    """
    host = self.vm_ip
    port = self.chromium_port

    cdp_host = _resolve_host_for_cdp(host)
    remote_debugging_url = f"http://{cdp_host}:{port}"
    with _safe_sync_playwright() as p:
        browser = None
        for attempt in range(15):
            try:
                browser = p.chromium.connect_over_cdp(
                    remote_debugging_url, timeout=CHROME_CDP_TIMEOUT_MS
                )
                break
            except Exception as e:
                if attempt < 14:
                    logger.error(
                        f"Attempt {attempt + 1}: Failed to connect, retrying. Error: {e}"
                    )
                    time.sleep(5)
                else:
                    logger.error(f"Failed to connect after multiple attempts: {e}")
                    raise e
        if not browser:
            return

        context = browser.contexts[0]
        platform = config["platform"]

        if platform == "googledrive":
            url = "https://drive.google.com/drive/my-drive"
            page = context.new_page()
            try:
                page.goto(url, timeout=60000)
            except Exception:
                logger.warning("Opening %s exceeds time limit", url)
            logger.info(f"Opened new page: {url}")

            # Check if already logged in (page loaded Drive directly)
            time.sleep(3)
            if "accounts.google.com" not in page.url:
                logger.info(
                    "Google Drive already authenticated — no login needed (%s)",
                    page.url,
                )
                return browser, context

            # --- Option 2: Try OAuth cookie injection first ---
            logger.info(
                "Google Drive requires login — trying OAuth cookie injection..."
            )
            if self._inject_google_cookies_via_oauth(page):
                logger.info(
                    "OAuth cookie injection succeeded — Google Drive authenticated"
                )
                return browser, context
            logger.info(
                "OAuth cookie injection did not work — falling back to email/password login"
            )

            # --- Existing: Playwright email/password login ---
            # Navigate back to Drive (cookie injection may have changed the page)
            try:
                page.goto(url, timeout=60000)
            except Exception:
                logger.warning("Opening %s exceeds time limit after OAuth attempt", url)

            settings = json.load(open(config["settings_file"]))
            email, password = settings["email"], settings["password"]

            try:
                page.wait_for_selector(
                    'input[type="email"]', state="visible", timeout=5000
                )
                page.fill('input[type="email"]', email)
                page.click("#identifierNext > div > button")
                page.wait_for_selector(
                    'input[type="password"]', state="visible", timeout=10000
                )
                page.fill('input[type="password"]', password)
                page.click("#passwordNext > div > button")
                page.wait_for_load_state("load", timeout=10000)
            except TimeoutError:
                logger.warning("Timeout during Google email/password login flow")

            # --- Option 4: Wait for login to complete (up to 2 min) ---
            # Poll instead of wait_for_url so we can detect Google's
            # verification challenge early and resolve it immediately
            # rather than blocking for the full timeout.
            _login_deadline = time.time() + 120
            _login_ok = False
            while time.time() < _login_deadline:
                current_url = page.url
                if "accounts.google.com" not in current_url:
                    logger.info("Google Drive login succeeded — now on %s", current_url)
                    _login_ok = True
                    break
                # Detect verification challenge early (e.g. "Verify it's you")
                # by checking for challenge/selection in the URL or recovery text on page.
                if "challenge" in current_url or "signin/rejected" in current_url:
                    logger.info(
                        "Google verification challenge detected early — attempting auto-resolve"
                    )
                    if self._auto_resolve_google_verification(page):
                        # After resolution, wait a bit for redirect
                        try:
                            page.wait_for_url(
                                lambda u: "accounts.google.com" not in u,
                                timeout=30_000,
                            )
                        except Exception:
                            pass
                        if "accounts.google.com" not in page.url:
                            logger.info(
                                "Google verification resolved — now on %s", page.url
                            )
                            _login_ok = True
                        break
                    else:
                        break  # Auto-resolve failed, fall through to human login
                time.sleep(3)
            if not _login_ok:
                current_url = page.url
                if "accounts.google.com" in current_url:
                    logger.warning(
                        "Google login failed — still on sign-in/2FA page after timeout: %s",
                        current_url,
                    )
                    # Last resort: try auto-resolve if we haven't already
                    if "challenge" not in current_url:
                        if not self._auto_resolve_google_verification(page):
                            self._wait_for_human_google_login(
                                page, task_id=self.task_id or "unknown"
                            )
                    else:
                        self._wait_for_human_google_login(
                            page, task_id=self.task_id or "unknown"
                        )

        else:
            raise NotImplementedError

        return browser, context
