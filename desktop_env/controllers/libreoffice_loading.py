"""Bounded LibreOffice readiness probe for adaptive UI settling."""

from __future__ import annotations

import os
from typing import Any, Optional


_FALSE_VALUES = {"0", "false", "no", "off"}
_TITLE_KEYWORDS = (
    "libreoffice writer",
    "libreoffice calc",
    "libreoffice impress",
    "libreoffice draw",
    "libreoffice base",
    "libreoffice math",
)
_TITLE_COMMAND = [
    "bash",
    "-lc",
    "DISPLAY=:0 timeout 0.3 xdotool getactivewindow getwindowname",
]

# Keep this probe small. LibreOffice exposes hundreds of menu and toolbar nodes;
# descending those branches made the full accessibility endpoint take seconds.
# The document and status bar live outside them, so pruning is both faster and
# more deterministic.
_ATSPI_PROBE = r"""
import pyatspi

try:
    app = next(
        (
            item
            for item in pyatspi.Registry.getDesktop(0)
            if (item.name or "").lower() in ("soffice", "libreoffice")
        ),
        None,
    )
    if app is None:
        print("LOADING:no_app")
        raise SystemExit

    queue = [(app, 0)]
    seen = 0
    ready = False
    loading_reason = ""
    while queue and seen < 256:
        node, depth = queue.pop(0)
        seen += 1
        try:
            role = (node.getRoleName() or "").lower()
            name = (node.name or "").lower()
            states = node.getState()
            showing = states.contains(pyatspi.STATE_SHOWING)
            if showing and states.contains(pyatspi.STATE_BUSY):
                loading_reason = "busy"
                break
            if showing and role == "progress bar":
                loading_reason = "progress"
                break
            if showing and "loading document" in name:
                loading_reason = "text"
                break
            if showing and role in ("label", "status bar", "progress bar"):
                try:
                    text = node.queryText()
                    value = text.getText(0, min(text.characterCount, 160)).lower()
                    if "loading document" in value:
                        loading_reason = "text"
                        break
                except Exception:
                    pass
            if showing and role.startswith("document"):
                ready = True
                continue
            if depth < 9 and role not in ("menu bar", "menu", "tool bar"):
                for index in range(min(node.childCount, 64)):
                    queue.append((node.getChildAtIndex(index), depth + 1))
        except Exception:
            pass

    if loading_reason:
        print("LOADING:" + loading_reason)
    elif ready:
        print("READY")
    else:
        print("LOADING:no_document")
except SystemExit:
    pass
except Exception:
    print("UNKNOWN")
"""


class LibreOfficeLoadingTracker:
    """Return True until active LibreOffice document is ready twice.

    Two READY probes are required because live testing showed the AT-SPI
    document role can appear before Writer's window pixels finish painting.
    Screenshot stability remains the final gate; this tracker prevents a
    static splash or ``Loading document...`` frame from satisfying it.
    """

    def __init__(self, controller: Any, *, ready_polls: Optional[int] = None) -> None:
        self._controller = controller
        self._http = getattr(controller, "_http", None)
        self._base_url = str(getattr(controller, "http_server", "") or "").rstrip("/")
        configured_polls = int(os.environ.get("GT_LIBREOFFICE_READY_POLLS", "2"))
        self._ready_polls_required = max(
            1, int(ready_polls if ready_polls is not None else configured_polls)
        )
        self._ready_polls = 0
        self._title_failures = 0
        self._probe_failures = 0
        self.target_active = False

    def __call__(self) -> bool:
        return self.is_loading()

    def _run_guest(
        self,
        command: list[str],
        *,
        server_timeout_s: float,
        read_timeout_s: float,
    ) -> Optional[str]:
        if self._http is None or not self._base_url:
            return None
        try:
            response = self._http.post(
                f"{self._base_url}/execute",
                json={
                    "command": command,
                    "shell": False,
                    "timeout": float(server_timeout_s),
                },
                timeout=(0.2, float(read_timeout_s)),
                headers={"Connection": "close"},
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("returncode") not in (None, 0):
                return None
            output = str(payload.get("output") or "").strip()
            return output.splitlines()[-1] if output else None
        except Exception:
            return None

    def _active_window_title(self) -> Optional[str]:
        return self._run_guest(
            _TITLE_COMMAND,
            server_timeout_s=0.5,
            read_timeout_s=0.8,
        )

    def _probe_atspi(self) -> Optional[str]:
        return self._run_guest(
            ["python", "-c", _ATSPI_PROBE],
            server_timeout_s=1.3,
            read_timeout_s=1.6,
        )

    def is_loading(self) -> bool:
        raw_title = self._active_window_title()
        if raw_title is None:
            # A transient /execute or xdotool failure is not evidence that the
            # target disappeared. Block one poll, then fail open to the visual
            # gate if title discovery remains unavailable.
            self._ready_polls = 0
            self._title_failures += 1
            return self._title_failures == 1

        self._title_failures = 0
        title = raw_title.lower()
        self.target_active = any(keyword in title for keyword in _TITLE_KEYWORDS)
        if not self.target_active:
            self._ready_polls = 0
            self._probe_failures = 0
            return False

        verdict = self._probe_atspi()
        if verdict and verdict.startswith("LOADING"):
            self._ready_polls = 0
            self._probe_failures = 0
            return True
        if verdict == "READY":
            self._probe_failures = 0
            self._ready_polls += 1
            return self._ready_polls < self._ready_polls_required

        # One bounded retry protects a slow first AT-SPI traversal. Repeated
        # failures fail open to the existing visual gate instead of forcing
        # every LibreOffice action to the hard cap.
        self._ready_polls = 0
        self._probe_failures += 1
        return self._probe_failures == 1

    def close(self) -> None:
        """Compatibility with adaptive_settle's loading-check lifecycle."""


def build_libreoffice_loading_check(
    controller: Any,
) -> Optional[LibreOfficeLoadingTracker]:
    """Build tracker when explicitly enabled and controller exposes guest HTTP.

    LibreOffice 7.3's GTK accessibility bridge is not safe to walk repeatedly
    from an external AT-SPI client in the Ubuntu 20.04 VM.  The bridge emits
    ``invalid unclassed pointer in cast to 'AtkObject'`` and can terminate
    ``soffice.bin`` while a document is being edited.  Screenshot settling is
    sufficient for normal runs, so keep this diagnostic readiness gate opt-in.
    """
    if (
        os.environ.get("GT_LIBREOFFICE_LOADING_CHECK", "0").strip().lower()
        in _FALSE_VALUES
    ):
        return None
    if not getattr(controller, "_http", None) or not getattr(
        controller, "http_server", None
    ):
        return None
    return LibreOfficeLoadingTracker(controller)
