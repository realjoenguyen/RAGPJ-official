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


def get_info_from_website(env, config: Dict[Any, Any]) -> Any:
    """Get information from a website. Especially useful when the information may be updated through time.
    Args:
        env (Any): The environment object.
        config (Dict[Any, Any]): The configuration dictionary.
            - url (str): The URL of the website to visit
            - infos (List[Dict[str, str]]): The list of information to be extracted from the website. Each dictionary contains:
                - action (str): chosen from 'inner_text', 'attribute', 'click_and_inner_text', 'click_and_attribute', etc., concretely,
                    - inner_text: extract the inner text of the element specified by the selector
                    - attribute: extract the attribute of the element specified by the selector
                    - click_and_inner_text: click elements following the selector and then extract the inner text of the last element
                    - click_and_attribute: click elements following the selector and then extract the attribute of the last element
                - selector (Union[str, List[str]]): The CSS selector(s) of the element(s) to be extracted.
                - attribute (str): optional for 'attribute' and 'click_and_attribute', the attribute to be extracted.
            - backups (Any): The backup information to be returned if the extraction fails.
    """
    # 添加函数开始日志
    logger.info(
        f"[INFO_FROM_WEBSITE] Starting to get information from website: {config.get('url', 'N/A')}"
    )
    logger.info(
        f"[INFO_FROM_WEBSITE] Total info operations to perform: {len(config.get('infos', []))}"
    )
    logger.debug(f"[INFO_FROM_WEBSITE] Full config: {config}")

    try:
        backend_host = env.vm_ip
        cdp_host = _resolve_cdp_host(backend_host)
        port = (
            env.chromium_port
        )  # fixme: this port is hard-coded, need to be changed from config file
        server_port = env.server_port
        remote_debugging_url = f"http://{cdp_host}:{port}"
        backend_url = f"http://{backend_host}:{server_port}"
        use_proxy = env.current_use_proxy

        logger.info(
            f"[INFO_FROM_WEBSITE] Connecting to Chrome at {remote_debugging_url}"
        )

        with _safe_sync_playwright() as p:
            # connect to remote Chrome instance
            try:
                browser = p.chromium.connect_over_cdp(remote_debugging_url)
                logger.info(
                    f"[INFO_FROM_WEBSITE] Successfully connected to existing Chrome instance"
                )
            except Exception as e:
                logger.warning(
                    f"[INFO_FROM_WEBSITE] Failed to connect to existing Chrome instance: {e}"
                )
                logger.info(f"[INFO_FROM_WEBSITE] Starting new Chrome instance...")

                # If the connection fails (e.g., the agent close the browser instance), start a new browser instance
                is_arm = "arm" in platform.machine()
                command = _build_chrome_launch_command(
                    env, is_arm=is_arm, log_prefix="[INFO_FROM_WEBSITE]"
                )

                logger.info(
                    f"[INFO_FROM_WEBSITE] Starting browser with command: {' '.join(command)}"
                )
                payload = json.dumps({"command": command, "shell": False})
                headers = {"Content-Type": "application/json"}
                # requests.post("http://" + host + ":" + server_port + "/setup" + "/launch", headers=headers, data=payload)
                requests.post(
                    backend_url + "/setup" + "/launch", headers=headers, data=payload
                )
                time.sleep(5)
                browser = p.chromium.connect_over_cdp(remote_debugging_url)
                logger.info(
                    f"[INFO_FROM_WEBSITE] Successfully connected to new Chrome instance"
                )

            page = browser.contexts[0].new_page()
            logger.info(
                f"[INFO_FROM_WEBSITE] Created new page, navigating to: {config['url']}"
            )

            page.goto(config["url"])
            page.wait_for_load_state("load")

            # 记录页面加载完成后的信息
            logger.info(f"[INFO_FROM_WEBSITE] Page loaded successfully")
            logger.info(f"[INFO_FROM_WEBSITE] Page title: '{page.title()}'")
            logger.info(f"[INFO_FROM_WEBSITE] Current URL: '{page.url}'")

            infos = []
            for idx, info_dict in enumerate(config.get("infos", [])):
                logger.info(
                    f"[INFO_FROM_WEBSITE] Processing info operation {idx + 1}/{len(config.get('infos', []))}"
                )
                logger.debug(f"[INFO_FROM_WEBSITE] Info config: {info_dict}")

                if page.url != config["url"]:
                    logger.info(
                        f"[INFO_FROM_WEBSITE] Page URL changed, navigating back to: {config['url']}"
                    )
                    page.goto(config["url"])
                    page.wait_for_load_state("load")
                    logger.info(f"[INFO_FROM_WEBSITE] Back to original page")

                action = info_dict.get("action", "inner_text")
                selector = info_dict.get("selector")
                logger.info(
                    f"[INFO_FROM_WEBSITE] Action: {action}, Selector: {selector}"
                )

                if action == "inner_text":
                    logger.debug(
                        f"[INFO_FROM_WEBSITE] Waiting for element with selector: {selector}"
                    )
                    ele = page.wait_for_selector(
                        info_dict["selector"], state="attached", timeout=10000
                    )
                    extracted_text = ele.inner_text()
                    logger.info(
                        f"[INFO_FROM_WEBSITE] Successfully extracted inner_text: '{extracted_text}'"
                    )
                    infos.append(extracted_text)

                elif action == "attribute":
                    attribute = info_dict.get("attribute")
                    logger.debug(
                        f"[INFO_FROM_WEBSITE] Waiting for element with selector: {selector}"
                    )
                    logger.debug(
                        f"[INFO_FROM_WEBSITE] Extracting attribute: {attribute}"
                    )
                    ele = page.wait_for_selector(
                        info_dict["selector"], state="attached", timeout=10000
                    )
                    extracted_attr = ele.get_attribute(info_dict["attribute"])
                    logger.info(
                        f"[INFO_FROM_WEBSITE] Successfully extracted attribute '{attribute}': '{extracted_attr}'"
                    )
                    infos.append(extracted_attr)

                elif action == "click_and_inner_text":
                    logger.debug(
                        f"[INFO_FROM_WEBSITE] Performing click_and_inner_text with {len(info_dict['selector'])} selectors"
                    )
                    for idx, sel in enumerate(info_dict["selector"]):
                        logger.debug(
                            f"[INFO_FROM_WEBSITE] Processing selector {idx + 1}/{len(info_dict['selector'])}: {sel}"
                        )
                        if idx != len(info_dict["selector"]) - 1:
                            logger.debug(
                                f"[INFO_FROM_WEBSITE] Clicking element with selector: {sel}"
                            )
                            link = page.wait_for_selector(
                                sel, state="attached", timeout=10000
                            )
                            link.click()
                            page.wait_for_load_state("load")
                            logger.info(
                                f"[INFO_FROM_WEBSITE] Successfully clicked element, page loaded"
                            )
                            logger.debug(
                                f"[INFO_FROM_WEBSITE] New page URL: {page.url}"
                            )
                        else:
                            logger.debug(
                                f"[INFO_FROM_WEBSITE] Extracting inner_text from final element: {sel}"
                            )
                            ele = page.wait_for_selector(
                                sel, state="attached", timeout=10000
                            )
                            extracted_text = ele.inner_text()
                            logger.info(
                                f"[INFO_FROM_WEBSITE] Successfully extracted inner_text after clicks: '{extracted_text}'"
                            )
                            infos.append(extracted_text)

                elif action == "click_and_attribute":
                    attribute = info_dict.get("attribute")
                    logger.debug(
                        f"[INFO_FROM_WEBSITE] Performing click_and_attribute with {len(info_dict['selector'])} selectors"
                    )
                    logger.debug(f"[INFO_FROM_WEBSITE] Target attribute: {attribute}")
                    for idx, sel in enumerate(info_dict["selector"]):
                        logger.debug(
                            f"[INFO_FROM_WEBSITE] Processing selector {idx + 1}/{len(info_dict['selector'])}: {sel}"
                        )
                        if idx != len(info_dict["selector"]) - 1:
                            logger.debug(
                                f"[INFO_FROM_WEBSITE] Clicking element with selector: {sel}"
                            )
                            link = page.wait_for_selector(
                                sel, state="attached", timeout=10000
                            )
                            link.click()
                            page.wait_for_load_state("load")
                            logger.info(
                                f"[INFO_FROM_WEBSITE] Successfully clicked element, page loaded"
                            )
                            logger.debug(
                                f"[INFO_FROM_WEBSITE] New page URL: {page.url}"
                            )
                        else:
                            logger.debug(
                                f"[INFO_FROM_WEBSITE] Extracting attribute from final element: {sel}"
                            )
                            ele = page.wait_for_selector(sel, state="attached")
                            extracted_attr = ele.get_attribute(info_dict["attribute"])
                            logger.info(
                                f"[INFO_FROM_WEBSITE] Successfully extracted attribute '{attribute}' after clicks: '{extracted_attr}'"
                            )
                            infos.append(extracted_attr)
                else:
                    logger.error(f"[INFO_FROM_WEBSITE] Unsupported action: {action}")
                    raise NotImplementedError(
                        f"The action {action} is not supported yet."
                    )

                logger.info(f"[INFO_FROM_WEBSITE] Completed info operation {idx + 1}")

            # 记录最终提取的所有信息
            logger.info(f"[INFO_FROM_WEBSITE] All operations completed successfully")
            logger.info(
                f"[INFO_FROM_WEBSITE] Total extracted information count: {len(infos)}"
            )
            logger.info(f"[INFO_FROM_WEBSITE] Final extracted information: {infos}")

        return infos
    except Exception as e:
        logger.error(
            f"[INFO_FROM_WEBSITE] ERROR: Failed to obtain information from website: {config.get('url', 'N/A')}"
        )
        logger.error(f"[INFO_FROM_WEBSITE] Exception details: {str(e)}")
        logger.error(f"[INFO_FROM_WEBSITE] Exception type: {type(e).__name__}")
        logger.info(f"[INFO_FROM_WEBSITE] Using backup results instead")
        backup_data = config.get("backups", None)
        logger.info(f"[INFO_FROM_WEBSITE] Backup data: {backup_data}")
        return backup_data


# The following ones just need to load info from the files of software, no need to connect to the software
def get_default_search_engine(env, config: Dict[str, str]):
    os_type = env.vm_platform
    if os_type == "Windows":
        preference_file_path = env.controller.execute_python_command("""import os; print(os.path.join(os.getenv('LOCALAPPDATA'),
                                            'Google\\Chrome\\User Data\\Default\\Preferences'))""")[
            "output"
        ].strip()
    elif os_type == "Darwin":
        preference_file_path = env.controller.execute_python_command(
            "import os; print(os.path.join(os.getenv('HOME'), 'Library/Application Support/Google/Chrome/Default/Preferences'))"
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Default/Preferences'))"
            )["output"].strip()
        else:
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), '.config/google-chrome/Default/Preferences'))"
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    try:
        content = env.controller.get_file(preference_file_path)
        data = json.loads(content)

        # The path within the JSON data to the default search engine might vary
        search_engine = (
            data.get("default_search_provider_data", {})
            .get("template_url_data", {})
            .get("short_name", "Google")
        )
        return search_engine
    except Exception as e:
        logger.error(f"Error: {e}")
        return "Google"


def get_cookie_data(env, config: Dict[str, str]):
    """
    Get the cookies from the Chrome browser.
    Assume the cookies are stored in the default location, not encrypted and not large in size.
    """
    os_type = env.vm_platform
    if os_type == "Windows":
        chrome_cookie_file_path = env.controller.execute_python_command("""import os; print(os.path.join(os.getenv('LOCALAPPDATA'),
                                            'Google\\Chrome\\User Data\\Default\\Cookies'))""")[
            "output"
        ].strip()
    elif os_type == "Darwin":
        chrome_cookie_file_path = env.controller.execute_python_command(
            "import os; print(os.path.join(os.getenv('HOME'), 'Library/Application Support/Google/Chrome/Default/Cookies'))"
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            chrome_cookie_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Default/Cookies'))"
            )["output"].strip()
        else:
            chrome_cookie_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), '.config/google-chrome/Default/Cookies'))"
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    try:
        content = env.controller.get_file(chrome_cookie_file_path)
        _path = os.path.join(env.result_dir, config["dest"])

        with open(_path, "wb") as f:
            f.write(content)

        conn = sqlite3.connect(_path)
        cursor = conn.cursor()

        # Query to check for OpenAI cookies
        cursor.execute("SELECT * FROM cookies")
        cookies = cursor.fetchall()
        return cookies
    except Exception as e:
        logger.error(f"Error: {e}")
        return None


def get_history(env, config: Dict[str, str]):
    os_type = env.vm_platform
    if os_type == "Windows":
        chrome_history_path = env.controller.execute_python_command(
            """import os; print(os.path.join(os.getenv('USERPROFILE'), "AppData", "Local", "Google", "Chrome", "User Data", "Default", "History"))"""
        )["output"].strip()
    elif os_type == "Darwin":
        chrome_history_path = env.controller.execute_python_command(
            """import os; print(os.path.join(os.getenv('HOME'), "Library", "Application Support", "Google", "Chrome", "Default", "History"))"""
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            chrome_history_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Default/History'))"
            )["output"].strip()
        else:
            chrome_history_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), '.config', 'google-chrome', 'Default', 'History'))"
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    try:
        content = env.controller.get_file(chrome_history_path)
        _path = os.path.join(env.result_dir, config["dest"])

        with open(_path, "wb") as f:
            f.write(content)

        conn = sqlite3.connect(_path)
        cursor = conn.cursor()

        # Query to check for OpenAI cookies
        cursor.execute("SELECT url, title, last_visit_time FROM urls")
        history_items = cursor.fetchall()
        return history_items
    except Exception as e:
        logger.error(f"Error: {e}")
        return None


def get_enabled_experiments(env, config: Dict[str, str]):
    os_type = env.vm_platform
    if os_type == "Windows":
        preference_file_path = env.controller.execute_python_command("""import os; print(os.path.join(os.getenv('LOCALAPPDATA'),
                                                'Google\\Chrome\\User Data\\Local State'))""")[
            "output"
        ].strip()
    elif os_type == "Darwin":
        preference_file_path = env.controller.execute_python_command(
            "import os; print(os.path.join(os.getenv('HOME'), 'Library/Application Support/Google/Chrome/Local State'))"
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Local State'))"
            )["output"].strip()
        else:
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), '.config/google-chrome/Local State'))"
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    try:
        content = env.controller.get_file(preference_file_path)
        data = json.loads(content)

        # The path within the JSON data to the default search engine might vary
        enabled_labs_experiments = data.get("browser", {}).get(
            "enabled_labs_experiments", []
        )
        return enabled_labs_experiments
    except Exception as e:
        logger.error(f"Error: {e}")
        return []


def get_profile_name(env, config: Dict[str, str]):
    """
    Get the username from the Chrome browser.
    Assume the cookies are stored in the default location, not encrypted and not large in size.
    """
    os_type = env.vm_platform
    if os_type == "Windows":
        preference_file_path = env.controller.execute_python_command("""import os; print(os.path.join(os.getenv('LOCALAPPDATA'),
                                            'Google\\Chrome\\User Data\\Default\\Preferences'))""")[
            "output"
        ].strip()
    elif os_type == "Darwin":
        preference_file_path = env.controller.execute_python_command(
            "import os; print(os.path.join(os.getenv('HOME'), 'Library/Application Support/Google/Chrome/Default/Preferences'))"
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Default/Preferences'))"
            )["output"].strip()
        else:
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), '.config/google-chrome/Default/Preferences'))"
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    try:
        content = env.controller.get_file(preference_file_path)
        data = json.loads(content)

        # The path within the JSON data to the default search engine might vary
        profile_name = data.get("profile", {}).get("name", None)
        return profile_name
    except Exception as e:
        logger.error(f"Error: {e}")
        return None


def get_chrome_language(env, config: Dict[str, str]):
    os_type = env.vm_platform
    if os_type == "Windows":
        preference_file_path = env.controller.execute_python_command("""import os; print(os.path.join(os.getenv('LOCALAPPDATA'),
                                                    'Google\\Chrome\\User Data\\Local State'))""")[
            "output"
        ].strip()
    elif os_type == "Darwin":
        preference_file_path = env.controller.execute_python_command(
            "import os; print(os.path.join(os.getenv('HOME'), 'Library/Application Support/Google/Chrome/Local State'))"
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Local State'))"
            )["output"].strip()
        else:
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), '.config/google-chrome/Local State'))"
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    try:
        content = env.controller.get_file(preference_file_path)
        data = json.loads(content)

        # The path within the JSON data to the default search engine might vary
        enabled_labs_experiments = data.get("intl", {}).get("app_locale", "en-US")
        return enabled_labs_experiments
    except Exception as e:
        logger.error(f"Error: {e}")
        return "en-US"


def get_chrome_font_size(env, config: Dict[str, str]):
    os_type = env.vm_platform
    if os_type == "Windows":
        preference_file_path = env.controller.execute_python_command("""import os; print(os.path.join(os.getenv('LOCALAPPDATA'),
                                                'Google\\Chrome\\User Data\\Default\\Preferences'))""")[
            "output"
        ].strip()
    elif os_type == "Darwin":
        preference_file_path = env.controller.execute_python_command(
            "import os; print(os.path.join(os.getenv('HOME'), 'Library/Application Support/Google/Chrome/Default/Preferences'))"
        )["output"].strip()
    elif os_type == "Linux":
        if "arm" in platform.machine():
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Default/Preferences'))"
            )["output"].strip()
        else:
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), '.config/google-chrome/Default/Preferences'))"
            )["output"].strip()
    else:
        raise Exception("Unsupported operating system")

    try:
        content = env.controller.get_file(preference_file_path)
        data = json.loads(content)

        # The path within the JSON data to the default search engine might vary
        search_engine = data.get("webkit", {}).get(
            "webprefs",
            {
                "default_fixed_font_size": 13,
                "default_font_size": 16,
                "minimum_font_size": 13,
            },
        )
        return search_engine
    except Exception as e:
        logger.error(f"Error: {e}")
        return {"default_fixed_font_size": 13, "default_font_size": 16}


def get_chrome_color_scheme(env, config: Dict[str, str]):
    """
    Get Chrome browser color scheme preference.
    Returns one of: "system", "light", "dark".
    """

    def _normalize_color_scheme(raw_value):
        if isinstance(raw_value, str):
            normalized = raw_value.strip().lower()
            if normalized in {"system", "default", "0"}:
                return "system"
            if normalized in {"light", "1"}:
                return "light"
            if normalized in {"dark", "2"}:
                return "dark"
            return None
        if isinstance(raw_value, (int, float)):
            mapping = {0: "system", 1: "light", 2: "dark"}
            return mapping.get(int(raw_value), None)
        return None

    def _extract_mode_from_preferences(data):
        theme_data = data.get("browser", {}).get("theme", {})
        # Newer Chrome writes color_scheme2; older versions may still use color_scheme.
        raw_value = theme_data.get(
            "color_scheme2", theme_data.get("color_scheme", None)
        )
        mode = _normalize_color_scheme(raw_value)
        return mode if mode else "system"

    os_type = env.vm_platform
    try:
        candidate_paths = []
        if os_type == "Windows":
            preference_file_path = env.controller.execute_python_command("""import os; print(os.path.join(os.getenv('LOCALAPPDATA'),
                                                    'Google\\Chrome\\User Data\\Default\\Preferences'))""")[
                "output"
            ].strip()
            candidate_paths = [preference_file_path]
        elif os_type == "Darwin":
            preference_file_path = env.controller.execute_python_command(
                "import os; print(os.path.join(os.getenv('HOME'), 'Library/Application Support/Google/Chrome/Default/Preferences'))"
            )["output"].strip()
            candidate_paths = [preference_file_path]
        elif os_type == "Linux":
            if "arm" in platform.machine():
                preference_file_path = env.controller.execute_python_command(
                    "import os; print(os.path.join(os.getenv('HOME'), 'snap/chromium/common/chromium/Default/Preferences'))"
                )["output"].strip()
                candidate_paths = [preference_file_path]
            else:
                # Enumerate profile preference files and rank by last modified time.
                path_probe = r"""
import glob, json, os
roots = [
    os.path.expanduser('~/.config/google-chrome'),
    '/home/user/.config/google-chrome',
    '/home/ubuntu/.config/google-chrome',
]
seen = set()
results = []
for root in roots:
    if not os.path.isdir(root):
        continue
    patterns = [
        os.path.join(root, 'Default', 'Preferences'),
        os.path.join(root, 'Guest Profile', 'Preferences'),
        os.path.join(root, 'Profile *', 'Preferences'),
    ]
    for pattern in patterns:
        for p in glob.glob(pattern):
            if p in seen or not os.path.isfile(p):
                continue
            seen.add(p)
            try:
                mtime = os.path.getmtime(p)
            except Exception:
                mtime = 0
            results.append({'path': p, 'mtime': mtime})
print(json.dumps(results))
"""
                probe_output = (
                    env.controller.execute_python_command(path_probe)
                    .get("output", "")
                    .strip()
                )
                probed = json.loads(probe_output) if probe_output else []
                probed.sort(key=lambda x: x.get("mtime", 0), reverse=True)
                candidate_paths = [
                    item.get("path") for item in probed if item.get("path")
                ]
                if not candidate_paths:
                    fallback = env.controller.execute_python_command(
                        "import os; print(os.path.join(os.getenv('HOME'), '.config/google-chrome/Default/Preferences'))"
                    )["output"].strip()
                    candidate_paths = [fallback]
        else:
            raise Exception("Unsupported operating system")

        # Chrome may flush Preferences asynchronously right after the UI toggle.
        # Poll briefly to avoid evaluating stale on-disk values.
        final_mode = "system"
        for _ in range(5):
            best_mode = None
            for preference_file_path in candidate_paths:
                try:
                    content = env.controller.get_file(preference_file_path)
                    if not content:
                        continue
                    data = json.loads(content)
                    mode = _extract_mode_from_preferences(data)
                    if mode in {"light", "dark", "system"}:
                        # candidate_paths are already sorted by mtime desc, so
                        # prefer the most recently touched profile and avoid
                        # cross-profile contamination.
                        best_mode = mode
                        break
                except Exception:
                    continue

            if best_mode is not None:
                final_mode = best_mode
                if best_mode in {"light", "dark", "system"}:
                    return best_mode
            time.sleep(1)

        return final_mode
    except Exception as e:
        logger.error(f"Error: {e}")
        return "system"
