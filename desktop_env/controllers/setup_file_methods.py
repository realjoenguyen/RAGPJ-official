from __future__ import annotations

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


def _download_setup(self, files: List[Dict[str, str]]):
    """
    Args:
        files (List[Dict[str, str]]): files to download. lisf of dict like
          {
            "url": str, the url to download
            "path": str, the path on the VM to store the downloaded file
          }
    """
    for f in files:
        url: str = f["url"]
        path: str = f["path"]
        cache_path: str = os.path.join(
            self.cache_dir,
            "{:}_{:}".format(
                uuid.uuid5(uuid.NAMESPACE_URL, url), os.path.basename(path)
            ),
        )
        if not url or not path:
            raise Exception(f"Setup Download - Invalid URL ({url}) or path ({path}).")

        if not os.path.exists(cache_path):
            logger.info(f"Cache file not found, downloading from {url} to {cache_path}")
            max_retries = 3
            downloaded = False
            e = None
            for i in range(max_retries):
                try:
                    logger.info(f"Download attempt {i + 1}/{max_retries} for {url}")
                    response = requests.get(
                        url,
                        stream=True,
                        timeout=300,
                        proxies=_proxies_for_url(url),
                    )  # Add 5 minute timeout
                    response.raise_for_status()

                    # Get file size if available
                    total_size = int(response.headers.get("content-length", 0))
                    if total_size > 0:
                        logger.info(f"File size: {total_size / (1024 * 1024):.2f} MB")

                    downloaded_size = 0
                    with open(cache_path, "wb") as f:
                        for chunk in response.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)
                                downloaded_size += len(chunk)
                                if (
                                    total_size > 0
                                    and downloaded_size % (1024 * 1024) == 0
                                ):  # Log every MB
                                    progress = (downloaded_size / total_size) * 100
                                    logger.info(f"Download progress: {progress:.1f}%")

                    logger.info(
                        f"File downloaded successfully to {cache_path} ({downloaded_size / (1024 * 1024):.2f} MB)"
                    )
                    downloaded = True
                    break

                except requests.RequestException as e:
                    logger.error(
                        f"Failed to download {url} caused by {e}. Retrying... ({max_retries - i - 1} attempts left)"
                    )
                    # Clean up partial download
                    if os.path.exists(cache_path):
                        os.remove(cache_path)
            if not downloaded:
                raise requests.RequestException(
                    f"Failed to download {url}. No retries left."
                )

        # Reuse the resilient uploader so transient /setup/upload connection
        # refusals during early setup get retried instead of failing the task.
        self._upload_file_setup([{"local_path": cache_path, "path": path}])


def _upload_file_setup(self, files: List[Dict[str, str]]):
    """
    Args:
        files (List[Dict[str, str]]): files to download. lisf of dict like
          {
            "local_path": str, the local path to the file to upload
            "path": str, the path on the VM to store the downloaded file
          }
    """
    for f in files:
        local_path: str = f["local_path"]
        path: str = f["path"]

        if not os.path.exists(local_path):
            raise Exception(f"Setup Upload - Invalid local path ({local_path}).")

        file_size = None
        try:
            file_size = os.path.getsize(local_path)
        except Exception:
            pass

        max_retries = 3
        last_error: Optional[Exception] = None

        for attempt in range(max_retries):
            try:
                logger.info(
                    f"Uploading {os.path.basename(local_path)}{f' ({file_size} bytes)' if file_size is not None else ''} "
                    f"to VM at {path} (attempt {attempt + 1}/{max_retries})"
                )
                logger.debug(
                    "REQUEST ADDRESS: %s", self.http_server + "/setup" + "/upload"
                )

                # Open the file inside each attempt to ensure fresh stream position
                with open(local_path, "rb") as fp:
                    form = MultipartEncoder(
                        {
                            "file_path": path,
                            "file_data": (os.path.basename(path), fp),
                        }
                    )
                    headers = {"Content-Type": form.content_type}
                    logger.debug(form.content_type)

                    # Explicit connect/read timeout to avoid hanging forever
                    response = requests.post(
                        self.http_server + "/setup" + "/upload",
                        headers=headers,
                        data=form,
                        timeout=(10, 600),
                    )

                    if response.status_code == 200:
                        logger.info(f"File uploaded successfully: {path}")
                        logger.debug("Upload response: %s", response.text)
                        last_error = None
                        break
                    else:
                        msg = f"Failed to upload file {path}. Status code: {response.status_code}, Response: {response.text}"
                        logger.error(msg)
                        last_error = requests.RequestException(msg)

            except requests.exceptions.RequestException as e:
                last_error = e
                logger.error(f"Upload attempt {attempt + 1} failed for {path}: {e}")

            # Exponential backoff between retries
            if attempt < max_retries - 1:
                time.sleep(2**attempt)

        if last_error is not None:
            raise last_error


def _change_wallpaper_setup(self, path: str):
    if not path:
        raise Exception(f"Setup Wallpaper - Invalid path ({path}).")

    payload = json.dumps({"path": path})
    headers = {"Content-Type": "application/json"}

    # send request to server to change wallpaper
    try:
        response = requests.post(
            self.http_server + "/setup" + "/change_wallpaper",
            headers=headers,
            data=payload,
        )
        if response.status_code == 200:
            logger.info("Command executed successfully")
        else:
            logger.error("Failed to change wallpaper. Status code: %s", response.text)
    except requests.exceptions.RequestException as e:
        logger.error("An error occurred while trying to send the request: %s", e)


def _tidy_desktop_setup(self, **config):
    raise NotImplementedError()


def _open_setup(self, path: str, wait_for_window: bool = True):
    if not path:
        raise Exception(f"Setup Open - Invalid path ({path}).")

    headers = {"Content-Type": "application/json"}
    # Always use xdg-open (norestore=False). The VM server's open_file has a
    # Python scoping bug where `import shutil` inside `if not is_file_path`
    # makes shutil unbound when norestore=True triggers shutil.which().
    # The wmctrl loop in open_file already handles LibreOffice Document
    # Recovery dialogs, so norestore=True provides no extra benefit.
    payload = json.dumps(
        {
            "path": path,
            "norestore": False,
            "wait_for_window": bool(wait_for_window),
        }
    )

    # Confirm on the VM that the path exists (file OR directory) before
    # attempting to open it. Use `test -e` over /setup/execute: the
    # /setup/file_exists endpoint on baked VM images uses is_file(), which
    # returns False for directories and rejects legitimate "open a folder"
    # steps (e.g. multi_apps tasks opening Fundings/grf/).
    try:
        check = requests.post(
            self.http_server + "/setup/execute",
            headers=headers,
            data=json.dumps({"command": ["test", "-e", path], "shell": False}),
            timeout=30,
        )
        check.raise_for_status()
        if check.json().get("returncode", 1) != 0:
            raise Exception(
                f"Setup Open - Path does not exist on VM: {path}. Cannot run open step."
            )
    except requests.exceptions.RequestException as e:
        logger.warning(
            "Could not verify path existence on VM (%s), proceeding with open: %s",
            path,
            e,
        )
        # Proceed to open_file; server will return 404 if path is missing

    # send request to server to open file
    try:
        request_timeout = 200 if wait_for_window else 60
        # Server polls wmctrl until the window appears when wait_for_window is
        # true. Launch-only opens are used for tasks that intentionally start a
        # stuck app, where waiting for a normal window is the fragile part.
        response = requests.post(
            self.http_server + "/setup" + "/open_file",
            headers=headers,
            data=payload,
            timeout=request_timeout,
        )
        if response.status_code >= 400:
            logger.error(
                "open_file returned %d for '%s'. Server body: %s",
                response.status_code,
                path,
                response.text[:2000],
            )
        response.raise_for_status()  # This will raise an exception for 4xx and 5xx status codes
        logger.info("Command executed successfully")
    except requests.exceptions.RequestException as e:
        logger.error(
            f"Failed to open file '{path}'. An error occurred while trying to send the request or the server responded with an error: {e}"
        )
        raise Exception(
            f"Failed to open file '{path}'. An error occurred while trying to send the request or the server responded with an error: {e}"
        ) from e


def _cleanup_chrome(self):
    """Kill stuck Chrome processes and remove lock files before connecting over CDP.
    Prevents 'profile in use' and CDP timeout when Chrome didn't exit cleanly."""
    payload = json.dumps({"command": CHROME_CLEANUP_CMD, "shell": True})
    headers = {"Content-Type": "application/json"}
    try:
        logger.info("Chrome cleanup before CDP...")
        response = requests.post(
            self.http_server + "/setup" + "/execute",
            headers=headers,
            data=payload,
            timeout=30,
        )
        if response.status_code == 200:
            logger.info("Chrome cleanup completed")
        else:
            logger.warning("Chrome cleanup returned non-200: %s", response.text)
    except requests.exceptions.RequestException as e:
        logger.warning("Chrome cleanup request failed (non-fatal): %s", e)
