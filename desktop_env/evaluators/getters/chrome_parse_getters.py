import json
import logging
import os
import platform
import re
import sqlite3
import time
from contextlib import ExitStack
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
    _get_chrome_page_title_for_url,
    _is_chrome_blocked_page_title,
    _resolve_cdp_host,
    _safe_sync_playwright,
    logger,
)
from desktop_env.evaluators.getters.chrome_tab_getters import (
    get_active_url_from_accessTree,
)


_DIAMOND_CAMPGROUND_URL_PATTERN = re.compile(
    r"/camping/campgrounds/233869(?:[/?#]|$)",
    re.IGNORECASE,
)


def _click_and_resolve_navigation_page(
    source_page,
    click_target,
    url_pattern=_DIAMOND_CAMPGROUND_URL_PATTERN,
    *,
    timeout_ms=30000,
    poll_interval_ms=250,
):
    """Return the source page or a newly opened page after one click.

    Only the source page and pages created by this click are eligible, so a
    stale campground tab cannot be mistaken for the navigation result.
    """
    if timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")
    if poll_interval_ms <= 0:
        raise ValueError("poll_interval_ms must be positive")

    context = source_page.context
    page_ids_before_click = {id(page) for page in context.pages}
    click_target.click(no_wait_after=True)

    remaining_ms = timeout_ms
    observed_urls = []
    while True:
        candidates = [source_page]
        candidates.extend(
            page
            for page in context.pages
            if id(page) not in page_ids_before_click and page is not source_page
        )

        observed_urls = []
        for candidate in candidates:
            if candidate.is_closed():
                continue
            try:
                candidate_url = candidate.url
            except Exception:
                continue
            observed_urls.append(candidate_url)
            if url_pattern.search(candidate_url):
                return candidate

        if remaining_ms <= 0:
            break

        wait_ms = min(poll_interval_ms, remaining_ms)
        source_page.wait_for_timeout(wait_ms)
        remaining_ms -= wait_ms

    raise TimeoutError(
        "Timed out waiting for Diamond campground navigation; "
        f"observed URLs: {observed_urls!r}"
    )


def _normalize_recreation_calendar_header(text):
    return re.sub(r"\s+", "", text or "").title()


def _click_next_available_and_wait_for_header(
    page,
    *,
    header_selector=".camp-sortable-column-header",
    header_index=2,
    timeout_ms=30000,
    poll_interval_ms=250,
):
    """Click the exact Next Available button and return the changed header."""
    if timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")
    if poll_interval_ms <= 0:
        raise ValueError("poll_interval_ms must be positive")

    header = page.locator(header_selector).nth(header_index)
    before = _normalize_recreation_calendar_header(
        header.inner_text(timeout=max(1, timeout_ms))
    )
    if not before:
        raise RuntimeError("Initial Recreation.gov calendar header is empty")

    button = page.get_by_role(
        "button",
        name="Next Available",
        exact=True,
    )
    button.wait_for(state="visible", timeout=timeout_ms)
    button.click(timeout=timeout_ms)

    remaining_ms = timeout_ms
    current = before
    while True:
        current = _normalize_recreation_calendar_header(
            header.inner_text(timeout=max(1, remaining_ms))
        )
        if current and current != before:
            return current

        if remaining_ms <= 0:
            break

        wait_ms = min(poll_interval_ms, remaining_ms)
        page.wait_for_timeout(wait_ms)
        remaining_ms -= wait_ms

    raise TimeoutError(
        "Next Available did not update the Recreation.gov calendar header; "
        f"header remained {current!r}"
    )


def get_gotoRecreationPage_and_get_html_content(env, config: Dict[str, Any]):
    """
    especially used for www.recreation.gov examples
    """
    # Add logging for debugging
    logger.info(f"[RECREATION_PAGE] Starting recreation.gov page processing")
    logger.debug(f"[RECREATION_PAGE] Config: {config}")

    host = env.vm_ip
    cdp_host = _resolve_cdp_host(host)
    port = (
        env.chromium_port
    )  # fixme: this port is hard-coded, need to be changed from config file
    server_port = env.server_port
    use_proxy = env.current_use_proxy

    remote_debugging_url = f"http://{cdp_host}:{port}"
    backend_url = f"http://{host}:{server_port}"

    # Configuration for retry and timeout
    max_retries = 3
    timeout_ms = 60000  # Increase timeout to 60 seconds

    # Test basic connectivity first
    logger.info(f"[RECREATION_PAGE] Testing basic network connectivity...")
    try:
        import urllib.request

        test_response = urllib.request.urlopen("http://www.google.com", timeout=10)
        logger.info(
            f"[RECREATION_PAGE] Basic connectivity test passed (Google accessible)"
        )
    except Exception as e:
        logger.warning(f"[RECREATION_PAGE] Basic connectivity test failed: {e}")
        logger.info(f"[RECREATION_PAGE] Proceeding anyway...")

    logger.info(
        "[RECREATION_PAGE] CDP endpoint host resolved: %s -> %s",
        host,
        cdp_host,
    )
    launched_fallback_chrome = False

    for attempt in range(max_retries):
        try:
            logger.info(f"[RECREATION_PAGE] Attempt {attempt + 1}/{max_retries}")

            # Close only the evaluator-owned context before Playwright
            # disconnects; leave the agent's existing context untouched.
            with _safe_sync_playwright() as p, ExitStack() as context_cleanup:
                # Connect to remote Chrome instance
                try:
                    browser = p.chromium.connect_over_cdp(remote_debugging_url)
                    logger.info(
                        f"[RECREATION_PAGE] Successfully connected to existing Chrome instance"
                    )
                except Exception as e:
                    logger.warning(
                        f"[RECREATION_PAGE] Failed to connect to existing Chrome instance: {e}"
                    )
                    if launched_fallback_chrome:
                        logger.error(
                            "[RECREATION_PAGE] Fallback Chrome was already launched once; "
                            "skipping repeated launches and propagating CDP failure."
                        )
                        raise
                    logger.info(
                        f"[RECREATION_PAGE] Starting new Chrome instance with enhanced options..."
                    )

                    # If the connection fails, start a new browser instance with better options
                    is_arm = "arm" in platform.machine()
                    command = _build_chrome_launch_command(
                        env,
                        is_arm=is_arm,
                        extra_args=[
                            "--no-sandbox",
                            "--disable-web-security",
                            "--disable-features=VizDisplayCompositor",
                            "--disable-dev-shm-usage",
                            "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        ],
                        log_prefix="[RECREATION_PAGE]",
                    )

                    logger.info(
                        f"[RECREATION_PAGE] Starting browser with command: {' '.join(command)}"
                    )
                    payload = json.dumps({"command": command, "shell": False})
                    headers = {"Content-Type": "application/json"}
                    requests.post(
                        backend_url + "/setup/launch", headers=headers, data=payload
                    )
                    time.sleep(8)  # Give more time for browser to start
                    launched_fallback_chrome = True
                    browser = p.chromium.connect_over_cdp(remote_debugging_url)
                    logger.info(
                        f"[RECREATION_PAGE] Successfully connected to new Chrome instance"
                    )

                evaluation_context = browser.new_context()
                context_cleanup.callback(evaluation_context.close)
                page = evaluation_context.new_page()

                # Set longer timeout for all operations
                page.set_default_timeout(timeout_ms)

                # Set additional headers to appear more like a real browser
                page.set_extra_http_headers(
                    {
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                        "Accept-Encoding": "gzip, deflate, br",
                        "DNT": "1",
                        "Connection": "keep-alive",
                        "Upgrade-Insecure-Requests": "1",
                    }
                )

                # Try multiple URLs to test connectivity
                test_urls = [
                    "https://www.recreation.gov/",
                    "http://www.recreation.gov/",
                    "https://recreation.gov/",
                ]

                successful_url = None
                for test_url in test_urls:
                    try:
                        # Step 1: Navigate to recreation.gov with better error handling
                        logger.info(
                            f"[RECREATION_PAGE] Trying to navigate to: {test_url}"
                        )

                        # Try different wait strategies
                        wait_strategies = ["domcontentloaded", "load", "networkidle"]

                        for wait_until in wait_strategies:
                            try:
                                logger.debug(
                                    f"[RECREATION_PAGE] Trying wait strategy: {wait_until}"
                                )
                                page.goto(
                                    test_url, wait_until=wait_until, timeout=timeout_ms
                                )
                                logger.info(
                                    f"[RECREATION_PAGE] Successfully loaded {test_url} with strategy {wait_until}"
                                )
                                logger.info(
                                    f"[RECREATION_PAGE] Page title: '{page.title()}'"
                                )
                                logger.info(
                                    f"[RECREATION_PAGE] Current URL: '{page.url}'"
                                )
                                successful_url = test_url
                                break
                            except Exception as strategy_error:
                                logger.debug(
                                    f"[RECREATION_PAGE] Wait strategy {wait_until} failed: {strategy_error}"
                                )
                                continue

                        if successful_url:
                            break

                    except Exception as url_error:
                        logger.warning(
                            f"[RECREATION_PAGE] Failed to navigate to {test_url}: {url_error}"
                        )
                        continue

                if not successful_url:
                    raise Exception(
                        "Failed to navigate to any recreation.gov URL variant"
                    )

                # Additional wait to ensure page is fully loaded
                try:
                    page.wait_for_load_state("networkidle", timeout=30000)
                    logger.info(f"[RECREATION_PAGE] Page fully loaded and idle")
                except Exception as e:
                    logger.warning(
                        f"[RECREATION_PAGE] NetworkIdle wait failed, continuing: {e}"
                    )

                try:
                    # Step 2: Fill search input
                    logger.info(
                        f"[RECREATION_PAGE] Filling search input with 'Diamond'..."
                    )
                    page.wait_for_selector(
                        "input#hero-search-input", state="visible", timeout=timeout_ms
                    )
                    page.fill("input#hero-search-input", "Diamond")
                    logger.info(f"[RECREATION_PAGE] Successfully filled search input")

                except Exception as e:
                    logger.error(f"[RECREATION_PAGE] Failed to fill search input: {e}")
                    raise e

                try:
                    # Step 3: Click search button
                    logger.info(f"[RECREATION_PAGE] Clicking search button...")
                    page.wait_for_selector(
                        "button.nav-search-button", state="visible", timeout=timeout_ms
                    )
                    page.click("button.nav-search-button")
                    logger.info(f"[RECREATION_PAGE] Successfully clicked search button")
                    print("after first click")

                    # Wait for search results to load
                    time.sleep(10)

                except Exception as e:
                    logger.error(
                        f"[RECREATION_PAGE] Failed to click search button: {e}"
                    )
                    raise e

                try:
                    # Step 4: Wait for search results page to load, then click search result
                    logger.info(f"[RECREATION_PAGE] Waiting for search results page...")
                    # Wait for URL to change to search results (avoids being blocked by ongoing navigation)
                    page.wait_for_url(
                        url=re.compile(r"recreation\.gov/search"), timeout=20000
                    )
                    # Allow DOM to settle; avoid relying on networkidle which may never fire
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                    time.sleep(3)

                    logger.info(
                        "[RECREATION_PAGE] Waiting for and clicking the Diamond "
                        "campground result..."
                    )
                    diamond_link = (
                        page.locator('a[href*="/camping/campgrounds/233869"]')
                        .filter(has_text=re.compile(r"\bDiamond\b", re.IGNORECASE))
                        .first
                    )
                    diamond_link.wait_for(state="visible", timeout=25000)
                    newpage = _click_and_resolve_navigation_page(
                        page,
                        diamond_link,
                        timeout_ms=30000,
                    )
                    print("after second click")
                    logger.info(
                        "[RECREATION_PAGE] Successfully opened Diamond campground "
                        f"in {'the same tab' if newpage is page else 'a new tab'}"
                    )

                except Exception as e:
                    logger.error(
                        f"[RECREATION_PAGE] Failed to click search result: {e}"
                    )
                    raise e

                try:
                    # Step 5: Handle either same-tab or new-tab navigation.
                    newpage.set_default_timeout(timeout_ms)
                    # Use 'load' instead of 'networkidle'; recreation.gov keeps background requests
                    # so networkidle often never fires and causes 60s timeouts
                    newpage.wait_for_load_state("load", timeout=20000)
                    time.sleep(2)
                    page_title = newpage.title()
                    logger.info(f"[RECREATION_PAGE] New page loaded successfully")
                    logger.info(f"[RECREATION_PAGE] New page title: '{page_title}'")
                    logger.info(f"[RECREATION_PAGE] New page URL: '{newpage.url}'")
                    print(f"go to newpage: {page_title}")
                    time.sleep(2)

                except Exception as e:
                    logger.error(f"[RECREATION_PAGE] Failed to handle new page: {e}")
                    raise e

                try:
                    # Step 6: Click next-available button with better error handling
                    logger.info(
                        f"[RECREATION_PAGE] Looking for next-available button..."
                    )

                    updated_header = _click_next_available_and_wait_for_header(
                        newpage,
                        header_selector=f".{config['class']}",
                        header_index=int(config.get("order", 2)),
                        timeout_ms=30000,
                    )
                    logger.info(
                        "[RECREATION_PAGE] Next Available updated the expected date "
                        f"header to: {updated_header}"
                    )
                    print("after third click")

                except Exception as e:
                    logger.error(
                        f"[RECREATION_PAGE] Failed to apply Next Available: {e}"
                    )
                    raise

                # Step 7: Extract content based on config
                return_json = {"expected": {}}

                try:
                    logger.info(
                        f"[RECREATION_PAGE] Extracting content based on config..."
                    )

                    if config["selector"] == "class":
                        className = config["class"]
                        logger.debug(
                            f"[RECREATION_PAGE] Looking for elements with class: {className}"
                        )

                        if "order" in config.keys():
                            try:
                                elements = newpage.query_selector_all("." + className)
                                order_index = int(config["order"])
                                logger.info(
                                    f"[RECREATION_PAGE] Found {len(elements)} elements with class '{className}', looking for index {order_index}"
                                )

                                if len(elements) > order_index:
                                    text_content = elements[order_index].text_content()
                                    if text_content:
                                        text_content = text_content.strip()
                                    if not text_content:
                                        raise RuntimeError(
                                            "Recreation.gov expected-date header is empty: "
                                            f"class={className!r}, index={order_index}"
                                        )
                                    return_json["expected"][className] = text_content
                                    logger.info(
                                        f"[RECREATION_PAGE] Successfully extracted text from element at index {order_index}: '{text_content}'"
                                    )
                                else:
                                    raise RuntimeError(
                                        "Recreation.gov expected-date header was not found: "
                                        f"class={className!r}, index={order_index}, "
                                        f"count={len(elements)}"
                                    )
                            except Exception as e:
                                logger.error(
                                    f"[RECREATION_PAGE] Error accessing element with class '{className}' at specific order: {e}"
                                )
                                raise RuntimeError(
                                    "Failed to extract the Recreation.gov expected-date header"
                                ) from e
                        else:
                            try:
                                element = newpage.query_selector("." + className)
                                if element:
                                    text_content = element.text_content()
                                    if text_content:
                                        text_content = text_content.strip()
                                    if not text_content:
                                        raise RuntimeError(
                                            "Recreation.gov expected element is empty: "
                                            f"class={className!r}"
                                        )
                                    return_json["expected"][className] = text_content
                                    logger.info(
                                        f"[RECREATION_PAGE] Successfully extracted text from first element: '{text_content}'"
                                    )
                                else:
                                    raise RuntimeError(
                                        "Recreation.gov expected element was not found: "
                                        f"class={className!r}"
                                    )
                            except Exception as e:
                                logger.error(
                                    f"[RECREATION_PAGE] Error accessing element with class '{className}': {e}"
                                )
                                raise RuntimeError(
                                    "Failed to extract the Recreation.gov expected element"
                                ) from e

                    else:
                        raise ValueError(
                            "Unsupported Recreation.gov expected selector: "
                            f"{config.get('selector')!r}"
                        )

                    logger.info(
                        f"[RECREATION_PAGE] Content extraction completed successfully"
                    )
                    logger.info(f"[RECREATION_PAGE] Final result: {return_json}")

                except Exception as e:
                    logger.error(
                        f"[RECREATION_PAGE] Error during content extraction: {e}"
                    )
                    # Expected-state generation failures are evaluator errors,
                    # not evidence that the agent failed the task.
                    raise

                return return_json

        except Exception as e:
            logger.error(f"[RECREATION_PAGE] Attempt {attempt + 1} failed: {str(e)}")
            logger.error(f"[RECREATION_PAGE] Exception type: {type(e).__name__}")

            if attempt < max_retries - 1:
                logger.info(f"[RECREATION_PAGE] Retrying in 5 seconds...")
                time.sleep(5)
            else:
                logger.error(f"[RECREATION_PAGE] All {max_retries} attempts failed.")
                raise RuntimeError(
                    f"Recreation.gov evaluator failed after {max_retries} attempts"
                ) from e

    # The retry loop either returns a valid expected state or raises above.
    raise RuntimeError("Unexpected Recreation.gov evaluator control flow")


def get_active_tab_url_parse(env, config: Dict[str, Any]):
    """
    This function is used to parse the url according to config["parse_keys"].
    config:
        'parse_keys': must exist,
            a list of keys to extract from the query parameters of the url.
        'replace': optional,
            a dict, used to replace the original key with the new key.
            ( { "original key": "new key" } )
    """
    active_tab_url = get_active_url_from_accessTree(env, config)
    if active_tab_url is None:
        return None

    # connect to remote Chrome instance
    # parse in a hard-coded way to find the specific info about task
    parsed_url = urlparse(active_tab_url)
    # Extract the query parameters
    query_params = parse_qs(parsed_url.query)
    # Define the keys of interest
    keys_of_interest = [key for key in config["parse_keys"]]
    # Extract the parameters of interest
    extracted_params = {key: query_params.get(key, [""])[0] for key in keys_of_interest}
    if "replace" in config:
        for key in config["replace"].keys():
            # change original key to new key, keep value unchange
            value = extracted_params.pop(key)
            extracted_params[config["replace"][key]] = value
    if config.get("split_list", False):
        extracted_params = {
            key: extracted_params[key].split(",") for key in extracted_params.keys()
        }
    return extracted_params


def get_url_dashPart(env, config: Dict[str, str]):
    """
    This function is used to extract one of the dash-separated part of the URL.
    config
        'partIndex': must exist,
            the index of the dash-separated part to extract, starting from 0.
        'needDeleteId': optional,
            a boolean, used to indicate whether to delete the "id" part ( an example: "/part-you-want?id=xxx" )
        'returnType': must exist,
            a string, used to indicate the return type, "string" or "json".
    """
    active_tab_url = get_active_url_from_accessTree(env, config)
    if active_tab_url is None:
        return None

    # extract the last dash-separated part of the URL, and delete all the characters after "id"
    # Ensure partIndex is an integer
    try:
        part_index = int(config["partIndex"])
    except (ValueError, TypeError):
        logger.error(
            f"[URL_DASH_PART] Invalid partIndex: {config.get('partIndex', 'None')}. Must be an integer."
        )
        return None

    url_parts = active_tab_url.split("/")
    if part_index >= len(url_parts):
        logger.error(
            f"[URL_DASH_PART] partIndex {part_index} is out of range for URL with {len(url_parts)} parts"
        )
        return None

    dash_part = url_parts[part_index]
    if config.get("needDeleteId", False):
        dash_part = dash_part.split("?")[0]

    logger.info(
        f"[URL_DASH_PART] Extracted dash part: '{dash_part}' from URL: {active_tab_url}"
    )

    if config["returnType"] == "string":
        return dash_part
    elif config["returnType"] == "json":
        return {config["key"]: dash_part}
    else:
        logger.error(
            f"[URL_DASH_PART] Invalid returnType: {config.get('returnType', 'None')}. Must be 'string' or 'json'."
        )
        return None


def get_macys_product_url_parse(env, config: Dict[str, str]):
    """
    Parse Macy's product url path, extract:
    - mens_clothing: true if 'mens-clothing' in path, else None
    - shirts: true if any key 'Top_style' or 'Product_department' value is 'shirts', else None
    - Men_regular_size_t, Price_discount_range (as list), Sleeve_length: as before, None if not found
    All fields are None if not found for robustness.
    """
    # 1. Parse URL
    active_tab_url = get_active_url_from_accessTree(env, config)
    if active_tab_url is None:
        return None
    active_page_title = _get_chrome_page_title_for_url(env, active_tab_url)
    if active_page_title is None or _is_chrome_blocked_page_title(active_page_title):
        logger.warning(
            "[MACYS_URL_PARSE] Refusing URL extraction because active Chrome "
            "page title is unavailable or blocked: %r",
            active_page_title,
        )
        return None
    parsed = urlparse(active_tab_url)
    path = unquote(parsed.path)
    path_parts = path.strip("/").split("/")
    normalized_parts = [part.casefold() for part in path_parts]

    # Match a complete men's-category path segment. A raw ``"men-" in path``
    # check also matches ``women-*`` and would credit the wrong department.
    mens_category = any(
        re.fullmatch(r"men(?:s|'s)?(?:-clothing)?", part) is not None
        for part in normalized_parts
    )
    result = {"mens_clothing": True if mens_category else None}

    # Category segments are exact on purpose: ``t-shirts`` and ``sweatshirts``
    # are different Macy's filters from the requested shirts category.
    key_value_json = {}
    shirts_flag = "shirts" in normalized_parts
    short_sleeve_flag = "short-sleeve" in normalized_parts
    for i in range(len(path_parts) - 1):
        if "," in path_parts[i] and "," in path_parts[i + 1]:
            keys = [k.strip() for k in path_parts[i].split(",")]
            values = [v.strip() for v in path_parts[i + 1].split(",")]
            for k, v in zip(keys, values):
                if k == "Price_discount_range":
                    key_value_json[k] = (
                        [item.strip() for item in v.split("|")] if v else None
                    )
                else:
                    key_value_json[k] = v if v else None
                normalized_value = v.casefold().replace("_", " ").strip()
                if k == "Product_department" and normalized_value in {
                    "shirt",
                    "shirts",
                }:
                    shirts_flag = True
                if k == "Sleeve_length" and normalized_value in {
                    "short sleeve",
                    "short-sleeve",
                }:
                    short_sleeve_flag = True
            break
    for field in ["Men_regular_size_t", "Price_discount_range"]:
        if field not in key_value_json:
            key_value_json[field] = None
    result["shirts"] = shirts_flag if shirts_flag else None
    result["short_sleeve"] = short_sleeve_flag if short_sleeve_flag else None
    # parse_keys
    for key in config["parse_keys"]:
        if key in key_value_json:
            if key == "Price_discount_range":
                # Check if key_value_json[key] is not None before using 'in' operator
                if (
                    key_value_json[key] is not None
                    and "50_PERCENT_ off & more" in key_value_json[key]
                    and "30_PERCENT_ off & more" not in key_value_json[key]
                    and "20_PERCENT_ off & more" not in key_value_json[key]
                ):
                    result[key] = "50_PERCENT_ off & more"
                else:
                    result[key] = "not_50_PERCENT_ off & more"
            else:
                result[key] = key_value_json[key]
    return result


# Alias for backward compatibility - the old function name was too generic
def get_url_path_parse(env, config: Dict[str, str]):
    """
    Alias for get_macys_product_url_parse to maintain backward compatibility.
    This function name is kept for existing configurations that still use "url_path_parse" type.
    """
    return get_macys_product_url_parse(env, config)
