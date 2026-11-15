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
    _is_chrome_blocked_page_title,
    _resolve_cdp_host,
    _safe_sync_playwright,
    logger,
)
from desktop_env.evaluators.getters.chrome_tab_getters import (
    get_active_url_from_accessTree,
)

CHROME_EVAL_CDP_CONNECT_ATTEMPTS = int(
    os.getenv("CHROME_EVAL_CDP_CONNECT_ATTEMPTS", "4")
)
CHROME_EVAL_CDP_CONNECT_TIMEOUT_MS = int(
    os.getenv("CHROME_EVAL_CDP_CONNECT_TIMEOUT_MS", "15000")
)
CHROME_EVAL_CDP_RETRY_DELAY_SECONDS = float(
    os.getenv("CHROME_EVAL_CDP_RETRY_DELAY_SECONDS", "3")
)

def _connect_over_cdp_with_retries(
    chromium,
    remote_debugging_url: str,
    *,
    log_prefix: str,
    attempts: int = CHROME_EVAL_CDP_CONNECT_ATTEMPTS,
    timeout_ms: int = CHROME_EVAL_CDP_CONNECT_TIMEOUT_MS,
    retry_delay: float = CHROME_EVAL_CDP_RETRY_DELAY_SECONDS,
):
    """Connect to Chrome CDP with bounded retries for transient socket resets."""
    last_error = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return chromium.connect_over_cdp(
                remote_debugging_url, timeout=timeout_ms
            )
        except Exception as e:
            last_error = e
            if attempt >= attempts:
                break
            logger.warning(
                "%s CDP connect failed (attempt %d/%d): %s; retrying in %.1fs",
                log_prefix,
                attempt,
                attempts,
                e,
                retry_delay,
            )
            time.sleep(retry_delay)
    raise last_error


def get_active_tab_html_parse(env, config: Dict[str, Any]):
    """
    This function is used to get the specific element's text content from the active tab's html.
    config:
        Dict[str, str]{
            # Keys used in get_active_url_from_accessTree: "xpath", "selectors"
            'category':
                choose from ["class", "label", "xpath", "input"], used to indicate how to find the element
            'labelObject':
                only exists when category is "label",
                a dict like { "labelSelector": "the key you want to store the text content of this label's ee=lement"}
            'class_singleObject':
                only exists when category is "class", a dict with keys as the class name,
                like { "class name" : "the key you want to store the text content of this element" }
            'class_multiObject':
                only exists when category is "class", used for elements with same class name.
                Two layer of dict, like
                    ( {
                        "class name": {
                            "rank in this class" : "the key you want to store the text content of this element"
                            ...
                            }
                        } )
            'xpathObject':
                only exists when category is "xpath", a dict with keys as the xpath,
                like { "full xpath" : "the key you want to store the text content of this element" }
            'inputObject':
                only exists when category is "input",
                a dict with keys as the input element's xpath, like { "full xpath" : "the key you want to store the text content of this element" }
    }
    """
    active_tab_url = get_active_url_from_accessTree(env, config)
    logger.info(
        f"[DEBUG] get_active_url_from_accessTree returned: {active_tab_url} (type: {type(active_tab_url)})"
    )
    if not isinstance(active_tab_url, str):
        logger.error(
            f"[DEBUG] active_tab_url is not a string, got {type(active_tab_url)}: {active_tab_url}"
        )
        return None
    host = env.vm_ip
    cdp_host = _resolve_cdp_host(host)
    port = (
        env.chromium_port
    )  # fixme: this port is hard-coded, need to be changed from config file
    server_port = env.server_port

    remote_debugging_url = f"http://{cdp_host}:{port}"

    # DEBUG: Add logging for configuration
    logger.info(f"[DEBUG] get_active_tab_html_parse called with config: {config}")
    logger.info(
        "[DEBUG] CDP endpoint host resolved for active_tab_html_parse: %s -> %s",
        host,
        cdp_host,
    )

    with _safe_sync_playwright() as p:
        # connect to remote Chrome instance
        try:
            browser = _connect_over_cdp_with_retries(
                p.chromium,
                remote_debugging_url,
                log_prefix="[ACTIVE_TAB_HTML_PARSE]",
            )
        except Exception as e:
            logger.warning(
                "[ACTIVE_TAB_HTML_PARSE] Failed to connect to existing Chrome instance after retries: %s",
                e,
            )
            # If the connection fails, start a new browser instance
            is_arm = "arm" in platform.machine()
            launch_cmd = _build_chrome_launch_command(
                env, is_arm=is_arm, log_prefix="[ACTIVE_TAB_HTML_PARSE]"
            )
            payload = json.dumps({"command": launch_cmd, "shell": False})

            headers = {"Content-Type": "application/json"}
            requests.post(
                "http://" + host + ":" + str(server_port) + "/setup" + "/launch",
                headers=headers,
                data=payload,
            )
            time.sleep(5)
            try:
                browser = _connect_over_cdp_with_retries(
                    p.chromium,
                    remote_debugging_url,
                    log_prefix="[ACTIVE_TAB_HTML_PARSE][RELAUNCH]",
                )
            except Exception as e2:
                logger.error(
                    "[ACTIVE_TAB_HTML_PARSE] CDP unavailable after relaunch fallback; returning empty result: %s",
                    e2,
                )
                return {}
        target_page = None
        target_page_title = None
        matching_pages = []

        # First identify matching live targets without waiting on unrelated
        # tabs. A background tab can remain network-active indefinitely.
        def normalize_url(url):
            return unquote(str(url or "")).rstrip("/")

        for context in browser.contexts:
            for page in context.pages:
                try:
                    if page.is_closed():
                        logger.debug(f"[DEBUG] Page is closed, skipping")
                        continue

                    # Safely get page URL with error handling
                    try:
                        page_url = page.url
                    except Exception as url_error:
                        logger.debug(f"[DEBUG] Failed to get page URL: {url_error}")
                        continue

                    if normalize_url(page_url) == normalize_url(active_tab_url):
                        matching_pages.append(page)

                except Exception as page_error:
                    logger.debug(f"[DEBUG] Error processing page: {page_error}")
                    continue
        if len(matching_pages) > 1:
            logger.warning(
                "[ACTIVE_TAB_HTML_PARSE] Refusing ambiguous URL match: %d Chrome "
                "page targets match %s",
                len(matching_pages),
                active_tab_url,
            )
            browser.close()
            return {}
        if matching_pages:
            target_page = matching_pages[0]
            print("\33[32mtartget page url: ", target_page.url, "\33[0m")
            try:
                # Only wait after URL disambiguation; unrelated tabs must not
                # consume 60 seconds each on network-idle.
                target_page.wait_for_load_state("networkidle", timeout=60000)
                if target_page.is_closed():
                    logger.warning(
                        "[ACTIVE_TAB_HTML_PARSE] Matching page closed while waiting"
                    )
                    browser.close()
                    return {}
                target_page_title = target_page.title()
                print(
                    "\33[32mtartget page title: ",
                    target_page_title,
                    "\33[0m",
                )
            except Exception as title_error:
                logger.debug(
                    f"[DEBUG] Failed to stabilize/read target page title: {title_error}"
                )
                print(
                    "\33[32mtartget page title: [Unable to get title - page may be navigating]",
                    "\33[0m",
                )
        if target_page is None:
            logger.error(
                "[DEBUG] Could not find target tab matching URL. Available tabs:"
            )
            for context in browser.contexts:
                for page in context.pages:
                    try:
                        if not page.is_closed():
                            page_url = page.url
                            logger.error(f"[DEBUG] - Tab URL: {page_url}")
                    except Exception as e:
                        logger.error(f"[DEBUG] - Tab URL: [Unable to get URL: {e}]")
            logger.error(f"[DEBUG] Expected URL: {active_tab_url}")
            return {}

        if not isinstance(target_page_title, str) or not target_page_title.strip():
            logger.warning(
                "[ACTIVE_TAB_HTML_PARSE] Refusing evaluator extraction because "
                "target page title was unavailable"
            )
            browser.close()
            return {}

        if _is_chrome_blocked_page_title(target_page_title):
            logger.warning(
                "[ACTIVE_TAB_HTML_PARSE] Refusing evaluator extraction from "
                "blocked/error page title %r",
                target_page_title,
            )
            browser.close()
            return {}

        return_json = {}

        def safely_get_text_content(selector):
            try:
                if target_page.is_closed():
                    logger.warning(
                        f"[DEBUG] Target page is closed, cannot get text content for selector: {selector}"
                    )
                    return []
                elements = target_page.query_selector_all(selector)
                return [
                    element.text_content().strip() for element in elements if element
                ]
            except Exception as e:
                logger.warning(
                    f"[DEBUG] Error getting text content for selector '{selector}': {e}"
                )
                return []

        def safely_get_direct_text_nodes_playwright(selector):
            """
            Extract all direct text node contents under the specified selector element (excluding text inside child div, span, etc.).
            Returns a list of lists, each sublist contains the direct text nodes of one element.
            Suitable for structures like: <div>SEA<div class="aura-separator"></div>NYC</div>
            """
            try:
                if target_page.is_closed():
                    logger.warning(
                        f"[DEBUG] Target page is closed, cannot get direct text nodes for selector: {selector}"
                    )
                    return []
                elements = target_page.query_selector_all(selector)
                results = []
                for element in elements:
                    texts = element.evaluate("""
                        (node) => Array.from(node.childNodes)
                            .filter(n => n.nodeType === Node.TEXT_NODE)
                            .map(n => n.textContent.trim())
                            .filter(Boolean)
                    """)
                    results.append(texts)
                # Safety check: return empty list if no elements found
                return results[0] if results else []
            except Exception as e:
                logger.warning(
                    f"[DEBUG] Error getting direct text nodes for selector '{selector}': {e}"
                )
                return []

        def safely_get_direct_li_playwright(selector):
            try:
                if target_page.is_closed():
                    logger.warning(
                        f"[DEBUG] Target page is closed, cannot get li elements for selector: {selector}"
                    )
                    return []
                elements = target_page.query_selector_all(
                    selector + " li.catAllProducts"
                )
                return [
                    element.query_selector("span").inner_text().strip()
                    for element in elements
                    if element.query_selector("span")
                ]
            except Exception as e:
                logger.warning(
                    f"[DEBUG] Error getting li elements for selector '{selector}': {e}"
                )
                return []

        def safely_get_only_child_text_content(selector):
            try:
                if target_page.is_closed():
                    logger.warning(
                        f"[DEBUG] Target page is closed, cannot get child text content for selector: {selector}"
                    )
                    return []
                elements = target_page.query_selector_all(selector)
                return [
                    element.query_selector("h3").text_content().strip()
                    for element in elements
                    if element.query_selector("h3")
                ]
            except Exception as e:
                logger.warning(
                    f"[DEBUG] Error getting child text content for selector '{selector}': {e}"
                )
                return []

        if config["category"] == "class":
            class_multiObject = config.get("class_multiObject", {})
            for class_name, object_dict in class_multiObject.items():
                elements_texts = safely_get_text_content("." + class_name)
                for order_key, key in object_dict.items():
                    index = int(order_key)
                    if len(elements_texts) > index:
                        return_json[key] = elements_texts[index]
                    else:
                        logger.warning(
                            f"[DEBUG] Element at index {index} not found for class '{class_name}'. Found {len(elements_texts)} elements."
                        )
                        return_json[key] = ""  # Return empty string instead of None

            class_multiObject_child = config.get("class_multiObject_child", {})
            for class_name, object_dict in class_multiObject_child.items():
                elements_texts = safely_get_direct_text_nodes_playwright(
                    "." + class_name
                )
                for order_key, key in object_dict.items():
                    index = int(order_key)
                    if len(elements_texts) > index:
                        return_json[key] = elements_texts[index]
                    else:
                        logger.warning(
                            f"[DEBUG] Child element at index {index} not found for class '{class_name}'. Found {len(elements_texts)} elements."
                        )
                        return_json[key] = ""  # Return empty string instead of None

            class_multiObject_only_child = config.get(
                "class_multiObject_only_child", {}
            )
            for class_name, object_dict in class_multiObject_only_child.items():
                elements_texts = safely_get_only_child_text_content("." + class_name)
                for order_key, key in object_dict.items():
                    index = int(order_key)
                    if len(elements_texts) > index:
                        return_json[key] = elements_texts[index]
                    else:
                        logger.warning(
                            f"[DEBUG] Only child element at index {index} not found for class '{class_name}'. Found {len(elements_texts)} elements."
                        )
                        return_json[key] = ""  # Return empty string instead of None

            class_multiObject_search_exist = config.get(
                "class_multiObject_search_exist", {}
            )
            for class_name, object_list in class_multiObject_search_exist.items():
                elements_texts = safely_get_text_content("." + class_name)
                logger.info(
                    f"[DEBUG] Found elements with class '{class_name}': {elements_texts}"
                )
                logger.info(
                    f"[DEBUG] Expected elements: {[obj for obj in object_list if obj != 'is_other_exist']}"
                )

                for each_object in object_list:
                    if each_object == "is_other_exist":
                        continue
                    if each_object in elements_texts:
                        return_json[each_object] = True
                    else:
                        return_json[each_object] = False
                if "is_other_exist" in object_list:
                    extra_elements = []
                    for each_element in elements_texts:
                        if each_element not in object_list:
                            extra_elements.append(each_element)
                            return_json["is_other_exist"] = True
                    if extra_elements:
                        logger.warning(
                            f"[DEBUG] Found unexpected elements not in expected list: {extra_elements}"
                        )
                    else:
                        logger.info(f"[DEBUG] No unexpected elements found")
                    if "is_other_exist" not in return_json.keys():
                        return_json["is_other_exist"] = False

            class_singleObject = config.get("class_singleObject", {})
            for class_name, key in class_singleObject.items():
                element_text = safely_get_text_content("." + class_name)
                logger.info(
                    f"[DEBUG] Class '{class_name}' found {len(element_text)} elements"
                )
                if element_text:
                    return_json[key] = element_text[0]
                    logger.info(
                        f"[DEBUG] Class extraction for key '{key}': '{element_text[0]}'"
                    )
                else:
                    logger.warning(f"[DEBUG] No elements found for class: {class_name}")
                    return_json[key] = ""  # Return empty string instead of None

        elif config["category"] == "label":
            # Assuming get_by_label is a custom function or part of the framework being used
            labelObject = config.get("labelObject", {})
            for labelSelector, key in labelObject.items():
                try:
                    if target_page.is_closed():
                        logger.warning(
                            f"[DEBUG] Target page is closed, cannot process label for key '{key}'"
                        )
                        return_json[key] = ""
                        continue

                    text = target_page.locator(
                        f"text={labelSelector}"
                    ).first.text_content()
                    if text:
                        text = text.strip()
                        return_json[key] = text
                    else:
                        return_json[key] = ""
                except Exception as e:
                    logger.error(f"[DEBUG] Error processing label for key '{key}': {e}")
                    return_json[key] = ""

        elif config["category"] == "xpath":
            xpathObject = config.get("xpathObject", {})
            logger.info(
                f"[DEBUG] Processing xpath category with xpathObject: {xpathObject}"
            )

            for xpath, key in xpathObject.items():
                logger.info(f"[DEBUG] Processing xpath: {xpath} -> key: {key}")

                # Check if page is still valid
                try:
                    if target_page.is_closed():
                        logger.warning(
                            f"[DEBUG] Target page is closed, cannot process xpath for key '{key}'"
                        )
                        return_json[key] = ""
                        continue

                    elements = target_page.locator(f"xpath={xpath}")
                    element_count = elements.count()
                    logger.info(
                        f"[DEBUG] Found {element_count} elements for xpath: {xpath}"
                    )

                    if element_count > 0:
                        try:
                            text_content = elements.first.text_content()
                            if text_content is not None:
                                text_content = text_content.strip()
                            logger.info(
                                f"[DEBUG] Raw text content for key '{key}': '{text_content}' (type: {type(text_content)})"
                            )

                            # 处理空文本内容的情况
                            if text_content is None or text_content == "":
                                logger.warning(
                                    f"[DEBUG] Element found but text content is empty for key '{key}' xpath: {xpath}"
                                )
                                # 尝试获取更多信息
                                try:
                                    element_html = elements.first.inner_html()
                                    element_text = elements.first.inner_text()
                                    logger.info(
                                        f"[DEBUG] Element innerHTML: '{element_html[:100]}...' innerText: '{element_text}'"
                                    )
                                except Exception as inner_e:
                                    logger.debug(
                                        f"[DEBUG] Failed to get inner content: {inner_e}"
                                    )

                            return_json[key] = text_content if text_content else ""
                            logger.info(
                                f"[DEBUG] Final value for key '{key}': '{return_json[key]}'"
                            )
                        except Exception as e:
                            logger.error(
                                f"[DEBUG] Error extracting text from element for key '{key}': {e}"
                            )
                            return_json[key] = ""
                    else:
                        logger.warning(f"[DEBUG] No elements found for xpath: {xpath}")
                        # 尝试一些备用的xpath查找方法
                        try:
                            # 尝试不使用xpath前缀
                            fallback_elements = target_page.locator(xpath)
                            fallback_count = fallback_elements.count()
                            logger.info(
                                f"[DEBUG] Fallback search (without xpath prefix) found {fallback_count} elements"
                            )
                            if fallback_count > 0:
                                text_content = fallback_elements.first.text_content()
                                if text_content:
                                    text_content = text_content.strip()
                                return_json[key] = text_content if text_content else ""
                                logger.info(
                                    f"[DEBUG] Fallback extraction successful for key '{key}': '{return_json[key]}'"
                                )
                            else:
                                return_json[key] = ""
                        except Exception as e:
                            logger.info(
                                f"[DEBUG] Fallback xpath search also failed: {e}"
                            )
                            return_json[key] = ""

                except Exception as e:
                    logger.error(f"[DEBUG] Error processing xpath for key '{key}': {e}")
                    return_json[key] = ""

        elif config["category"] == "input":
            inputObjects = config.get("inputObject", {})
            logger.info(
                f"[DEBUG] Processing input category with inputObjects: {inputObjects}"
            )
            for xpath, key in inputObjects.items():
                logger.info(f"[DEBUG] Processing input xpath: {xpath} -> key: {key}")
                try:
                    if target_page.is_closed():
                        logger.warning(
                            f"[DEBUG] Target page is closed, cannot process input for key '{key}'"
                        )
                        return_json[key] = ""
                        continue

                    inputs = target_page.locator(f"xpath={xpath}")
                    input_count = inputs.count()
                    logger.info(
                        f"[DEBUG] Found {input_count} input elements for xpath: {xpath}"
                    )
                    if input_count > 0:
                        try:
                            input_value = inputs.first.input_value()
                            if input_value:
                                input_value = input_value.strip()
                            return_json[key] = input_value if input_value else ""
                            logger.info(
                                f"[DEBUG] Input value for key '{key}': '{return_json[key]}'"
                            )
                        except Exception as e:
                            logger.error(
                                f"[DEBUG] Error getting input value for key '{key}': {e}"
                            )
                            return_json[key] = ""
                    else:
                        logger.warning(
                            f"[DEBUG] No input elements found for xpath: {xpath}"
                        )
                        return_json[key] = ""
                except Exception as e:
                    logger.error(f"[DEBUG] Error processing input for key '{key}': {e}")
                    return_json[key] = ""

        elif config["category"] == "class&url":
            class_multiObject = config.get("class_multiObject", {})
            for class_name, object_list in class_multiObject.items():
                elements_texts = safely_get_text_content("." + class_name)
                for each_key in object_list:
                    if any(each_key.lower() == text.lower() for text in elements_texts):
                        return_json[each_key.lower()] = True

                for each_key in elements_texts:
                    # each_key.lower() not in object_list.lower():
                    if all(
                        each_key.lower() not in item.lower() for item in object_list
                    ):
                        return_json["is_other_exist"] = True
                        break
                if "is_other_exist" not in return_json.keys():
                    return_json["is_other_exist"] = False

            class_multiObject_li = config.get("class_multiObject_li", {})
            for class_name, object_list in class_multiObject_li.items():
                elements_texts = safely_get_direct_li_playwright("." + class_name)
                for each_key in object_list:
                    if any(each_key.lower() == text.lower() for text in elements_texts):
                        return_json[each_key.lower()] = True

                for each_key in elements_texts:
                    # each_key.lower() not in object_list.lower():
                    if all(
                        each_key.lower() not in item.lower() for item in object_list
                    ):
                        return_json["is_other_exist"] = True
                        break
                if "is_other_exist" not in return_json.keys():
                    return_json["is_other_exist"] = False

            url_include_expected = config.get("url_include_expected", [])
            for key in url_include_expected:
                try:
                    if target_page.is_closed():
                        logger.warning(
                            f"[DEBUG] Target page is closed, cannot check URL for key '{key}'"
                        )
                        if key.lower() not in return_json.keys():
                            return_json[key.lower()] = False
                        continue

                    page_url = target_page.url.lower()
                    if key.lower() in page_url:
                        if key.lower() not in return_json.keys():
                            return_json[key.lower()] = True
                    else:
                        if key.lower() not in return_json.keys():
                            return_json[key.lower()] = False
                except Exception as e:
                    logger.error(f"[DEBUG] Error checking URL for key '{key}': {e}")
                    if key.lower() not in return_json.keys():
                        return_json[key.lower()] = False

            url_include_expected_multichoice = config.get(
                "url_include_expected_multichoice", {}
            )
            for key, value in url_include_expected_multichoice.items():
                try:
                    if target_page.is_closed():
                        logger.warning(
                            f"[DEBUG] Target page is closed, cannot check URL for multichoice key '{key}'"
                        )
                        if value.lower() not in return_json.keys():
                            return_json[value.lower()] = False
                        continue

                    page_url = target_page.url.lower()
                    if key.lower() in page_url:
                        if value.lower() not in return_json.keys():
                            return_json[value.lower()] = True
                    else:
                        if value.lower() not in return_json.keys():
                            return_json[value.lower()] = False
                except Exception as e:
                    logger.error(
                        f"[DEBUG] Error checking URL for multichoice key '{key}': {e}"
                    )
                    if value.lower() not in return_json.keys():
                        return_json[value.lower()] = False

        elif config["category"] == "text_regex":
            # Robust text-based extraction using regex on visible page text.
            # Immune to CSS class / DOM structure changes on third-party sites.
            import re as _re

            try:
                if target_page.is_closed():
                    logger.warning(
                        "[DEBUG] Target page is closed, cannot extract text_regex"
                    )
                else:
                    body_text = target_page.inner_text("body")
                    logger.info(
                        f"[DEBUG] text_regex: page text length={len(body_text)}"
                    )

                    text_regex_object = config.get("text_regexObject", {})
                    for pattern_str, key_or_dict in text_regex_object.items():
                        match = _re.search(pattern_str, body_text)
                        if match:
                            if isinstance(key_or_dict, str):
                                # Simple: whole match -> key
                                return_json[key_or_dict] = match.group(
                                    1 if match.lastindex else 0
                                ).strip()
                            elif isinstance(key_or_dict, dict):
                                # Named groups or indexed groups -> keys
                                for group_id, key in key_or_dict.items():
                                    try:
                                        val = match.group(int(group_id))
                                        return_json[key] = val.strip() if val else ""
                                    except (IndexError, ValueError):
                                        logger.warning(
                                            f"[DEBUG] text_regex: group '{group_id}' not found in match for pattern '{pattern_str}'"
                                        )
                                        return_json[key] = ""
                            logger.info(
                                f"[DEBUG] text_regex: pattern '{pattern_str}' matched"
                            )
                        else:
                            logger.warning(
                                f"[DEBUG] text_regex: pattern '{pattern_str}' did NOT match"
                            )
                            # Fill keys with empty strings
                            if isinstance(key_or_dict, str):
                                return_json[key_or_dict] = ""
                            elif isinstance(key_or_dict, dict):
                                for _, key in key_or_dict.items():
                                    return_json[key] = ""

                    # text_contains: check if specific text appears, return as-is if found
                    text_contains_object = config.get("text_containsObject", {})
                    for search_text, key in text_contains_object.items():
                        if search_text in body_text:
                            return_json[key] = search_text
                            logger.info(
                                f"[DEBUG] text_contains: found '{search_text}' -> key '{key}'"
                            )
                        else:
                            return_json[key] = ""
                            logger.warning(
                                f"[DEBUG] text_contains: '{search_text}' NOT found in page text"
                            )

            except Exception as e:
                logger.error(f"[DEBUG] text_regex extraction failed: {e}")

        browser.close()

        # DEBUG: Add logging for final result and check for None values
        logger.info(f"[DEBUG] get_active_tab_html_parse final result: {return_json}")

        # 检查是否有None值
        none_keys = [key for key, value in return_json.items() if value is None]
        if none_keys:
            logger.warning(f"[DEBUG] Found None values for keys: {none_keys}")

        # 检查是否期望的键都存在
        if config["category"] == "xpath":
            expected_keys = set(config.get("xpathObject", {}).values())
            actual_keys = set(return_json.keys())
            missing_keys = expected_keys - actual_keys
            if missing_keys:
                logger.warning(f"[DEBUG] Missing expected keys: {missing_keys}")

    return return_json
