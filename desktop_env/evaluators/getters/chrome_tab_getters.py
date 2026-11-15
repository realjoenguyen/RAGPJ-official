import json
import logging
import os
import platform
import re
import sqlite3
import time
from typing import Any, Dict, List
from urllib.parse import parse_qs, unquote, urlparse

import lxml.etree
import requests
from lxml.cssselect import CSSSelector
from lxml.etree import _Element
from playwright.sync_api import TimeoutError, expect
from pydrive.auth import GoogleAuth
from pydrive.drive import GoogleDrive, GoogleDriveFile, GoogleDriveFileList

from desktop_env.evaluators.getters.chrome_common import (
    CHROME_PROXY_FLAGS,
    USE_CHROME_PAC_PROXY_MODE,
    _accessibility_ns_map,
    _build_chrome_launch_command,
    _resolve_cdp_host,
    _safe_sync_playwright,
    logger,
)


def get_bookmarks(env, config: Dict[str, str]):
    os_type = env.vm_platform
    if os_type == "Windows":
        preference_file_path = env.controller.execute_python_command("""import os; print(os.path.join(os.getenv('LOCALAPPDATA'),
                                            'Google\\Chrome\\User Data\\Default\\Bookmarks'))""")[
            "output"
        ].strip()
    elif os_type == "Darwin":
        preference_file_path = env.controller.execute_python_command(
            "import os; print(os.path.join(os.getenv('HOME'), 'Library/Application Support/Google/Chrome/Default/Bookmarks'))"
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Default/Bookmarks'))"
            )["output"].strip()
        else:
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), '.config/google-chrome/Default/Bookmarks'))"
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    content = env.controller.get_file(preference_file_path)
    if not content:
        return []
    data = json.loads(content)
    bookmarks = data.get("roots", {})
    return bookmarks


# todo: move this to the main.py
def get_extensions_installed_from_shop(env, config: Dict[str, str]):
    """Find the Chrome extensions directory based on the operating system."""
    os_type = env.vm_platform
    if os_type == "Windows":
        chrome_extension_dir = env.controller.execute_python_command(
            """os.path.expanduser('~') + '\\AppData\\Local\\Google\\Chrome\\User Data\\Default\\Extensions\\'"""
        )["output"].strip()
    elif os_type == "Darwin":  # macOS
        chrome_extension_dir = env.controller.execute_python_command(
            """os.path.expanduser('~') + '/Library/Application Support/Google/Chrome/Default/Extensions/'"""
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Default/Extensions/'))"
            )["output"].strip()
        else:
            chrome_extension_dir = env.controller.execute_python_command(
                """os.path.expanduser('~') + '/.config/google-chrome/Default/Extensions/'"""
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    manifests = []
    for extension_id in os.listdir(chrome_extension_dir):
        extension_path = os.path.join(chrome_extension_dir, extension_id)
        if os.path.isdir(extension_path):
            # Iterate through version-named subdirectories
            for version_dir in os.listdir(extension_path):
                version_path = os.path.join(extension_path, version_dir)
                manifest_path = os.path.join(version_path, "manifest.json")
                if os.path.isfile(manifest_path):
                    with open(manifest_path, "r") as file:
                        try:
                            manifest = json.load(file)
                            manifests.append(manifest)
                        except json.JSONDecodeError:
                            logger.error(f"Error reading {manifest_path}")
    return manifests


# The following ones require Playwright to be installed on the target machine, and the chrome needs to be pre-config on
# port info to allow remote debugging, see README.md for details
def get_page_info(env, config: Dict[str, str]):
    host = env.vm_ip
    cdp_host = _resolve_cdp_host(host)
    port = (
        env.chromium_port
    )  # fixme: this port is hard-coded, need to be changed from config file
    server_port = env.server_port
    target_url = config["url"]

    remote_debugging_url = f"http://{cdp_host}:{port}"

    # Configuration for retry and timeout
    max_retries = 2
    timeout_ms = 60000  # Increase timeout to 60 seconds

    for attempt in range(max_retries):
        try:
            logger.info(
                f"[PAGE_INFO] Attempt {attempt + 1}/{max_retries} for URL: {target_url}"
            )

            with _safe_sync_playwright() as p:
                # connect to remote Chrome instance
                try:
                    browser = p.chromium.connect_over_cdp(remote_debugging_url)
                    logger.info(
                        "[PAGE_INFO] Successfully connected to existing Chrome instance"
                    )
                except Exception as e:
                    logger.warning(
                        f"[PAGE_INFO] Failed to connect to existing Chrome instance: {e}"
                    )

                    # IMPORTANT: detect platform/machine from VM, not local
                    try:
                        vm_machine = (env.controller.get_vm_machine() or "").lower()
                    except Exception as e2:
                        logger.warning(
                            f"[PAGE_INFO] Failed to get VM machine type: {e2}"
                        )
                        vm_machine = ""

                    is_arm = ("arm" in vm_machine) or ("aarch" in vm_machine)
                    logger.info(
                        f"[PAGE_INFO] VM machine='{vm_machine}', is_arm={is_arm}"
                    )

                    cmd = _build_chrome_launch_command(
                        env, is_arm=is_arm, log_prefix="[PAGE_INFO]"
                    )
                    payload = json.dumps({"command": cmd, "shell": False})

                    headers = {"Content-Type": "application/json"}
                    requests.post(
                        f"http://{host}:{server_port}/setup/launch",
                        headers=headers,
                        data=payload,
                        timeout=30,
                    )
                    time.sleep(5)

                    browser = p.chromium.connect_over_cdp(remote_debugging_url)
                    logger.info(
                        "[PAGE_INFO] Successfully connected to new Chrome instance"
                    )

                # Create page using existing CDP context (per feedback)
                try:
                    if getattr(browser, "contexts", None) and len(browser.contexts) > 0:
                        context = browser.contexts[0]
                        page = context.new_page()
                    else:
                        # Fallback: create a new context if none exists
                        context = browser.new_context()
                        page = context.new_page()
                except Exception as e:
                    logger.error(f"[PAGE_INFO] Failed to create page from context: {e}")
                    browser.close()
                    raise

                # Set longer timeout for navigation
                page.set_default_timeout(timeout_ms)

                logger.info(f"[PAGE_INFO] Navigating to URL: {target_url}")
                page.goto(target_url, wait_until="networkidle", timeout=timeout_ms)

                try:
                    # Wait for the page to finish loading to avoid "execution context was destroyed"
                    page.wait_for_load_state("networkidle", timeout=timeout_ms)
                    title = page.title()
                    final_url = page.url
                    page_info = {
                        "title": title,
                        "url": final_url,
                        "content": page.content(),
                    }
                    logger.info(
                        f"[PAGE_INFO] Successfully loaded page. Title: '{title}'"
                    )
                except TimeoutError:
                    logger.warning(
                        f"[PAGE_INFO] Page load timeout for URL: {target_url}"
                    )
                    page_info = {
                        "title": "Load timeout",
                        "url": page.url,
                        "content": page.content(),
                    }
                except Exception as e:
                    logger.error(f"[PAGE_INFO] Error while reading page info: {e}")
                    page_info = {
                        "title": "Error encountered",
                        "url": page.url,
                        "content": page.content(),
                    }

                # Best-effort cleanup (CDP disconnect)
                try:
                    page.close()
                except Exception:
                    pass
                try:
                    # Only close context if we created it (heuristic: no pre-existing contexts)
                    # If you want to be strict, track a flag `created_context = True/False`.
                    pass
                except Exception:
                    pass

                browser.close()
                return page_info

        except Exception as e:
            logger.error(f"[PAGE_INFO] Attempt {attempt + 1} failed: {str(e)}")
            logger.error(f"[PAGE_INFO] Exception type: {type(e).__name__}")

            if attempt < max_retries - 1:
                logger.info("[PAGE_INFO] Retrying in 3 seconds...")
                time.sleep(3)
            else:
                logger.error(
                    f"[PAGE_INFO] All {max_retries} attempts failed. Returning error info."
                )
                return {"title": "Connection failed", "url": target_url, "content": ""}

    return {"title": "Unknown error", "url": target_url, "content": ""}


def get_open_tabs_info(env, config: Dict[str, str]):
    host = env.vm_ip
    cdp_host = _resolve_cdp_host(host)
    port = (
        env.chromium_port
    )  # fixme: this port is hard-coded, need to be changed from config file
    server_port = env.server_port

    remote_debugging_url = f"http://{cdp_host}:{port}"

    # Configuration for retry and timeout
    max_retries = 2
    timeout_ms = 30000  # 30 seconds for tab info

    for attempt in range(max_retries):
        try:
            logger.info(f"[OPEN_TABS_INFO] Attempt {attempt + 1}/{max_retries}")
            logger.info(
                "[OPEN_TABS_INFO] CDP endpoint host resolved: %s -> %s",
                host,
                cdp_host,
            )

            with _safe_sync_playwright() as p:
                # connect to remote Chrome instance
                try:
                    browser = p.chromium.connect_over_cdp(remote_debugging_url)
                    logger.info(
                        f"[OPEN_TABS_INFO] Successfully connected to existing Chrome instance"
                    )
                except Exception as e:
                    logger.warning(
                        f"[OPEN_TABS_INFO] Failed to connect to existing Chrome instance: {e}"
                    )
                    # If the connection fails, start a new browser instance
                    is_arm = "arm" in platform.machine()
                    launch_cmd = _build_chrome_launch_command(
                        env, is_arm=is_arm, log_prefix="[OPEN_TABS_INFO]"
                    )
                    payload = json.dumps({"command": launch_cmd, "shell": False})

                    headers = {"Content-Type": "application/json"}
                    requests.post(
                        f"http://{host}:{server_port}/setup/launch",
                        headers=headers,
                        data=payload,
                    )
                    time.sleep(5)
                    try:
                        browser = p.chromium.connect_over_cdp(remote_debugging_url)
                        logger.info(
                            f"[OPEN_TABS_INFO] Successfully connected to new Chrome instance"
                        )
                    except Exception as e:
                        logger.error(
                            f"[OPEN_TABS_INFO] Failed to connect to new Chrome instance: {e}"
                        )
                        return []

                tabs_info = []
                # Use "load" not "networkidle" so heavy sites (e.g. tripadvisor, airbnb) don't timeout
                load_timeout_ms = min(15000, timeout_ms)
                for context in browser.contexts:
                    for page in context.pages:
                        url = None
                        try:
                            url = page.url
                        except Exception:
                            pass
                        try:
                            page.set_default_timeout(load_timeout_ms)
                            page.wait_for_load_state("load", timeout=load_timeout_ms)
                            title = page.title()
                            if url is None:
                                url = page.url
                            tabs_info.append({"title": title, "url": url or ""})
                            logger.info(
                                f"[OPEN_TABS_INFO] Tab info: '{title}' -> {url}"
                            )
                        except TimeoutError:
                            try:
                                u = page.url
                            except Exception:
                                u = url or ""
                            tabs_info.append(
                                {"title": "Load timeout", "url": u or url or ""}
                            )
                            logger.warning(
                                f"[OPEN_TABS_INFO] Tab load timeout for URL: {u or url}"
                            )
                        except Exception as e:
                            logger.error(
                                f"[OPEN_TABS_INFO] Error reading tab info: {e}"
                            )
                            try:
                                u = page.url if url is None else url
                            except Exception:
                                u = url or ""
                            tabs_info.append({"title": "Error encountered", "url": u})
                if not tabs_info and browser.contexts:
                    logger.warning(
                        "[OPEN_TABS_INFO] No pages in any context; contexts=%d",
                        len(browser.contexts),
                    )
                elif not tabs_info:
                    logger.warning("[OPEN_TABS_INFO] No browser contexts (no tabs).")

                browser.close()
                logger.info(
                    f"[OPEN_TABS_INFO] Successfully retrieved info for {len(tabs_info)} tabs"
                )
                return tabs_info

        except Exception as e:
            logger.error(f"[OPEN_TABS_INFO] Attempt {attempt + 1} failed: {str(e)}")
            logger.error(f"[OPEN_TABS_INFO] Exception type: {type(e).__name__}")

            if attempt < max_retries - 1:
                logger.info(f"[OPEN_TABS_INFO] Retrying in 3 seconds...")
                time.sleep(3)
            else:
                logger.error(
                    f"[OPEN_TABS_INFO] All {max_retries} attempts failed. Returning empty list."
                )
                return []

    # This should never be reached, but just in case
    return []


def _access_tree_element_is_focused(element: _Element) -> bool:
    return (
        element.get("focused") == "true"
        or element.get(f"{{{_accessibility_ns_map['st']}}}focused") == "true"
    )


def _normalize_access_tree_url_text(raw_text: str, goto_prefix: str) -> str:
    text = raw_text.strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+\-.]*:", text):
        return text
    if goto_prefix.endswith("www.") and text.lower().startswith("www."):
        text = text[4:]
    return f"{goto_prefix}{text}"


def get_active_url_from_accessTree(env, config):
    """
    Playwright cannot get the url of active tab directly,
    so we need to use accessibility tree to get the active tab info.
    This function is used to get the active tab url from the accessibility tree.
    config:
        Dict[str, str]{
            # we no longer need to specify the xpath or selectors, since we will use defalut value
            # 'xpath':
            #     the same as in metrics.general.accessibility_tree.
            # 'selectors':
            #     the same as in metrics.general.accessibility_tree.
            'goto_prefix':
                the prefix you want to add to the beginning of the url to be opened, default is "https://",
                (the url we get from accTree does not have prefix)
            ...(other keys, not used in this function)
    }
    Return
        url: str
    """

    def _fallback_from_cdp(reason: str):
        logger.warning(
            "[ACCESS_TREE_URL] %s; falling back to CDP /json for active tab URL",
            reason,
        )
        return _get_active_url_from_cdp(env, config)

    # Ensure the controller and its method are accessible and return a valid result
    if hasattr(env, "controller") and callable(
        getattr(env.controller, "get_accessibility_tree", None)
    ):
        accessibility_tree = env.controller.get_accessibility_tree()
        if accessibility_tree is None:
            print("Failed to get the accessibility tree.")
            return _fallback_from_cdp("accessibility tree is None")
    else:
        print("Controller or method 'get_accessibility_tree' not found.")
        return _fallback_from_cdp("controller or get_accessibility_tree missing")

    logger.debug("AT@eval: %s", accessibility_tree)

    at = None
    try:
        at = lxml.etree.fromstring(accessibility_tree)
    except ValueError as e:
        logger.error(f"Error parsing accessibility tree: {e}")
        return _fallback_from_cdp("failed to parse accessibility tree")

    # Try multiple selectors: Chrome/Chromium name can vary by OS/arch
    arch = platform.machine()
    selector_strings = [
        "application[name=Google\\ Chrome] entry[name=Address\\ and\\ search\\ bar]",
        "application[name=Chromium] entry[name=Address\\ and\\ search\\ bar]",
    ]
    if "arm" in arch:
        selector_strings = [
            "application[name=Chromium] entry[name=Address\\ and\\ search\\ bar]",
            "application[name=Google\\ Chrome] entry[name=Address\\ and\\ search\\ bar]",
        ]

    elements = []
    for selector_string in selector_strings:
        try:
            sel = CSSSelector(selector_string, namespaces=_accessibility_ns_map)
            elements = sel(at) if sel else []
            if elements:
                break
        except Exception as e:
            logger.debug("Selector %s failed: %s", selector_string, e)
            continue

    if not elements:
        print("No elements found for address bar (tried Chrome and Chromium).")
        return _fallback_from_cdp("address bar element not found in accessibility tree")

    elements_with_text = [
        element for element in elements if element.text and element.text.strip()
    ]
    if not elements_with_text:
        print("No text found in address bar element(s).")
        return _fallback_from_cdp("address bar element had no text")

    # Use a default prefix if 'goto_prefix' is not specified in the config
    goto_prefix = config.get("goto_prefix", "https://") or ""

    focused_elements = [
        element
        for element in elements_with_text
        if _access_tree_element_is_focused(element)
    ]
    active_entry = focused_elements[-1] if focused_elements else elements_with_text[-1]
    active_tab_url = _normalize_access_tree_url_text(active_entry.text, goto_prefix)
    print(f"Active tab url now: {active_tab_url}")
    return active_tab_url


def _get_active_url_from_cdp(env, config):
    """Fallback: get the active tab URL directly from the CDP /json endpoint.

    When the accessibility tree is unavailable or the address-bar element
    cannot be found, we can still ask the Chrome DevTools Protocol for the
    list of open targets and pick the first ``page`` target (the active tab).
    """
    host = env.vm_ip
    cdp_host = _resolve_cdp_host(host)
    port = env.chromium_port
    goto_prefix = config.get("goto_prefix", "https://")

    url = f"http://{cdp_host}:{port}/json"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        targets = resp.json()
    except Exception as e:
        logger.error("[CDP_FALLBACK] Failed to query %s: %s", url, e)
        return None

    # Filter to page targets only and pick the first one (active tab)
    pages = [t for t in targets if t.get("type") == "page"]
    if not pages:
        logger.error("[CDP_FALLBACK] No page targets found from CDP /json")
        return None

    tab_url = pages[0].get("url", "")
    logger.info("[CDP_FALLBACK] Got active tab URL from CDP: %s", tab_url)

    if not tab_url or tab_url in ("about:blank", "chrome://newtab/"):
        logger.warning("[CDP_FALLBACK] Active tab URL is empty/blank: %s", tab_url)
        return None

    return tab_url


def _active_tab_url_only_info(active_tab_url: str) -> Dict[str, str]:
    return {
        "title": "",
        "url": active_tab_url,
        "content": "",
    }


def get_active_tab_info(env, config: Dict[str, str]):
    """
    This function is used to get all info about active tab.
    Warning! This function will reload the target-url page
    If the tartget url has cache or cookie, this function may reload to another page.
    If you have tested the url will not pop up to another page (check in incongnito mode yourself first),
    you can use this function.
    config: Dict[str, str]{
        # Keys used in get_active_url_from_accessTree: "xpath", "selectors"
    }
    """
    active_tab_url = get_active_url_from_accessTree(env, config)
    if active_tab_url is None:
        logger.warning(
            "Failed to get the url of active tab from accessTree, trying CDP fallback"
        )
        active_tab_url = _get_active_url_from_cdp(env, config)
    if active_tab_url is None:
        logger.error("Failed to get the url of active tab from both accessTree and CDP")
        return None

    logger.info(f"[ACTIVE_TAB_INFO] Active tab URL: {active_tab_url}")

    host = env.vm_ip
    cdp_host = _resolve_cdp_host(host)
    port = (
        env.chromium_port
    )  # fixme: this port is hard-coded, need to be changed from config file

    remote_debugging_url = f"http://{cdp_host}:{port}"
    logger.info(
        "[ACTIVE_TAB_INFO] CDP endpoint host resolved: %s -> %s",
        host,
        cdp_host,
    )

    # Configuration for retry and timeout
    max_retries = 2
    timeout_ms = 60000  # 60 seconds for active tab

    for attempt in range(max_retries):
        try:
            logger.info(f"[ACTIVE_TAB_INFO] Attempt {attempt + 1}/{max_retries}")

            with _safe_sync_playwright() as p:
                # connect to remote Chrome instance, since it is supposed to be the active one, we won't start a new one if failed
                try:
                    browser = p.chromium.connect_over_cdp(remote_debugging_url)
                    logger.info(
                        f"[ACTIVE_TAB_INFO] Successfully connected to Chrome instance"
                    )
                except Exception as e:
                    logger.error(
                        f"[ACTIVE_TAB_INFO] Failed to connect to Chrome instance: {e}"
                    )
                    if attempt < max_retries - 1:
                        logger.info(f"[ACTIVE_TAB_INFO] Retrying in 3 seconds...")
                        time.sleep(3)
                        continue
                    logger.error(
                        "[ACTIVE_TAB_INFO] CDP enrichment unavailable after %d attempts; returning active URL only.",
                        max_retries,
                    )
                    return _active_tab_url_only_info(active_tab_url)

                active_tab_info = {}
                # go to the target URL page
                page = browser.new_page()

                # Set longer timeout for navigation
                page.set_default_timeout(timeout_ms)

                try:
                    logger.info(
                        f"[ACTIVE_TAB_INFO] Navigating to URL: {active_tab_url}"
                    )
                    page.goto(active_tab_url, wait_until="load", timeout=timeout_ms)
                    page.wait_for_load_state(
                        "load", timeout=timeout_ms
                    )  # Wait for the 'load' event to complete

                    active_tab_info = {
                        "title": page.title(),
                        "url": page.url,
                        "content": page.content(),  # get the HTML content of the page
                    }

                    logger.info(
                        f"[ACTIVE_TAB_INFO] Successfully loaded page. Title: '{active_tab_info['title']}'"
                    )
                    logger.info(
                        f"[ACTIVE_TAB_INFO] Current URL: '{active_tab_info['url']}'"
                    )

                except TimeoutError:
                    logger.warning(
                        f"[ACTIVE_TAB_INFO] Page load timeout for URL: {active_tab_url}"
                    )
                    active_tab_info = {
                        "title": "Load timeout",
                        "url": page.url,
                        "content": page.content(),
                    }
                except Exception as e:
                    logger.error(
                        f"[ACTIVE_TAB_INFO] Failed to go to the target URL page: {e}"
                    )
                    return None

                browser.close()
                return active_tab_info

        except Exception as e:
            logger.error(f"[ACTIVE_TAB_INFO] Attempt {attempt + 1} failed: {str(e)}")
            logger.error(f"[ACTIVE_TAB_INFO] Exception type: {type(e).__name__}")

            if attempt < max_retries - 1:
                logger.info(f"[ACTIVE_TAB_INFO] Retrying in 3 seconds...")
                time.sleep(3)
            else:
                logger.error(f"[ACTIVE_TAB_INFO] All {max_retries} attempts failed.")
                logger.error(
                    "[ACTIVE_TAB_INFO] Returning active URL only after CDP enrichment failures."
                )
                return _active_tab_url_only_info(active_tab_url)

    # This should never be reached, but just in case
    return _active_tab_url_only_info(active_tab_url)


def get_active_tab_url_and_body_text(env, config: Dict[str, Any]):
    """Return {"url": <active tab url>, "body": <body innerText>} for the active
    tab without navigating away (ported from upstream #540).

    The URL comes from the accessibility tree, and the body from
    the open tab whose URL matches, so the page is not reloaded. If no open tab
    matches, the URL is opened in a new page. Used by check_url_and_content_include.
    config: keys of get_active_url_from_accessTree, e.g. "goto_prefix".
    """
    # No CDP fallback: /json lists tabs, not which one is active, so it could
    # score the wrong page.
    active_tab_url = get_active_url_from_accessTree(env, config)
    if not isinstance(active_tab_url, str):
        logger.error("[ACTIVE_TAB_BODY] Failed to get the url of active tab")
        return {"url": "", "body": ""}

    logger.info(f"[ACTIVE_TAB_BODY] Active tab URL: {active_tab_url}")
    remote_debugging_url = f"http://{_resolve_cdp_host(env.vm_ip)}:{env.chromium_port}"

    def _normalize(url: str) -> str:
        return unquote(url or "").rstrip("/")

    body_js = "document.body ? document.body.innerText : ''"
    max_retries = 2
    timeout_ms = 60000
    for attempt in range(max_retries):
        try:
            with _safe_sync_playwright() as p:
                try:
                    browser = p.chromium.connect_over_cdp(remote_debugging_url)
                except Exception as e:
                    logger.error(
                        f"[ACTIVE_TAB_BODY] Failed to connect to Chrome instance: {e}"
                    )
                    return {"url": active_tab_url, "body": ""}

                # Prefer the already-open tab so cookies/state are not lost to a reload.
                target_page = next(
                    (
                        page
                        for context in browser.contexts
                        for page in context.pages
                        if _normalize(page.url) == _normalize(active_tab_url)
                    ),
                    None,
                )
                body = ""
                try:
                    if target_page is not None:
                        body = target_page.evaluate(body_js) or ""
                    else:
                        logger.warning(
                            f"[ACTIVE_TAB_BODY] No open tab matched {active_tab_url}; opening a new page"
                        )
                        page = browser.new_page()
                        page.set_default_timeout(timeout_ms)
                        page.goto(active_tab_url, wait_until="load", timeout=timeout_ms)
                        body = page.evaluate(body_js) or ""
                        page.close()
                except Exception as e:
                    logger.error(f"[ACTIVE_TAB_BODY] Failed to read body text: {e}")
                finally:
                    browser.close()
                return {"url": active_tab_url, "body": body}
        except Exception as e:
            logger.error(f"[ACTIVE_TAB_BODY] Attempt {attempt + 1} failed: {e}")
            if attempt < max_retries - 1:
                time.sleep(3)

    return {"url": active_tab_url, "body": ""}
