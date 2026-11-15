from __future__ import annotations

import logging
import os
import re
import threading
from typing import Union

# When defer_post_task is True, run_single_example returns a threading.Event set
# when post-task (evaluate + log + recording) finishes. Callers can wait on it
# before exiting so the result is always logged.
_POST_TASK_DONE_TYPE = Union[threading.Event, None]

logger = logging.getLogger("desktopenv.experiment")
POST_TASK_SETTLE_SECONDS = float(os.getenv("POST_TASK_SETTLE_SECONDS", "60"))
POST_TASK_SETTLE_PRE_SLEEP_SECONDS = float(
    os.getenv("POST_TASK_SETTLE_PRE_SLEEP_SECONDS", "30")
)
POST_TASK_FAIL_SETTLE_SECONDS = float(os.getenv("POST_TASK_FAIL_SETTLE_SECONDS", "5"))
_WEB_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_BROWSER_URL_OPEN_MARKERS = (
    "google-chrome",
    "chromium-browser",
    "chromium",
    "xdg-open",
    "sensible-browser",
)
_CALL_HUMAN_ALLOWED_KEYWORDS = [
    "captcha",
    "robot",
    "bot",
    "verification",
    "verify",
    "sorry",
    "blocked",
    "slide",
    "puzzle",
    "recaptcha",
    "hcaptcha",
    "cloudflare",
    "challenge",
    "security check",
    "2fa",
    "two-factor",
    "authenticate",
    "access denied",
    "forbidden",
    "403",
    "unable to access",
    "cannot access",
    "can't access",
    "not available",
    "page not found",
    "site can't be reached",
    "connection refused",
    "err_connection",
    "this site can",
    "refused to connect",
    "took too long",
    "unreachable",
]
