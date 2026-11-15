from __future__ import annotations

import logging
import re
from urllib.parse import ParseResult, urlparse, urlunparse

import tldextract


logger = logging.getLogger("desktopenv.url_utils")


def compare_urls(url1: str | None, url2: str | None, full: bool = True) -> bool:
    if url1 is None or url2 is None:
        return url1 == url2

    logger.info("compare_urls. url1: %s; url2: %s", url1, url2)

    def parse_with_default_scheme(url: str):
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+\-.]*://", url):
            url = f"http://{url}"
        return urlparse(url)

    def normalize_url(url: str) -> str:
        parsed_url = parse_with_default_scheme(url)
        scheme = parsed_url.scheme.lower()

        extracted = tldextract.extract(parsed_url.netloc.lower())
        subdomain = "" if extracted.subdomain == "www" else extracted.subdomain

        if subdomain:
            normalized_netloc = f"{subdomain}.{extracted.domain}"
        else:
            normalized_netloc = extracted.domain

        normalized_path = parsed_url.path if parsed_url.path != "/" else ""
        normalized_parsed_url = ParseResult(
            scheme=scheme,
            netloc=normalized_netloc,
            path=normalized_path,
            params=parsed_url.params if full else "",
            query=parsed_url.query if full else "",
            fragment=parsed_url.fragment if full else "",
        )
        return urlunparse(normalized_parsed_url)

    norm_url1 = normalize_url(url1)
    norm_url2 = normalize_url(url2)
    logger.info("After normalization. url1: %s; url2: %s", norm_url1, norm_url2)
    return norm_url1 == norm_url2
