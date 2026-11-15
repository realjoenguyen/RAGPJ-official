"""Adaptive post-action settle: poll low-quality screenshots until N
consecutive dhashes match or a max-wait budget is exhausted.

Used after dispatching a pyautogui action so the next screenshot reflects
a fully-rendered UI rather than a mid-paint/mid-animation frame. Shared
between `desktop_env.DesktopEnv.step` (live path) and
`mm_agents.gta1.gt_rollout.execute.all_candidates_rollout` (rollout path)
so the two capture timings stay symmetric — asymmetry here causes spurious
STATE1 mismatches when GTK dialogs (GIMP's Export Image, etc.) or Chrome
dialogs (extension-load-error modal) lazy-load widgets between the fast
live capture and the longer rollout capture.

Happy-path timing: the first screenshot lands at t=min_s (default 1s
warmup) and subsequent screenshots run every ``interval`` (default 0.5s).
With ``stable_polls=3`` the stable-UI exit fires at the 3rd consecutive
match, i.e. t ∈ {1s, 1.5s, 2s} on the happy path (2s exit). The split
(min_s != interval) keeps a 1s baseline to cover fast transitions while
sampling 2× finer over the same window to catch late-paint dialogs.
2-consecutive was susceptible to the "dead window" failure mode: e.g.
clicking Select in Chrome's unpacked-extension folder picker closes the
file dialog in ~0.5s, then the error modal does not paint until ~2.5-3.5s.
With 2-consecutive and interval=1s, two polls at t=1s and t=2s both
observed the clean extensions page and exited before the modal painted —
causing spurious STATE1 mismatches (see run_20260416@155416_gpu-node10
chrome/6766f2b8 step 24). 3-consecutive @ 0.5s samples the same window
at 3 points across a 1s span, covering the critical paint window.
"""

from __future__ import annotations

import ast
import logging
import os
import time
from typing import Any, Callable, Optional, Tuple

from desktop_env.controllers.settle_visual import (
    _compute_dhash,
    _fast_settle_screenshot,
    _looks_like_gimp_checkerboard,
    _significant_pixel_change,
    run_dhash_stability_loop,
)

logger = logging.getLogger("desktopenv.settle")

_ADAPTIVE_SETTLE_MIN_S = float(os.environ.get("GT_ADAPTIVE_SETTLE_MIN_S", "1.0"))
_ADAPTIVE_SETTLE_MAX_S = float(os.environ.get("GT_ADAPTIVE_SETTLE_MAX_S", "5.0"))
_ADAPTIVE_SETTLE_INTERVAL_S = float(
    os.environ.get("GT_ADAPTIVE_SETTLE_INTERVAL_S", "0.5")
)
_ADAPTIVE_SETTLE_STABLE_POLLS = max(
    2, int(os.environ.get("GT_ADAPTIVE_SETTLE_STABLE_POLLS", "3"))
)
_ADAPTIVE_SETTLE_HARD_CAP_S = float(
    os.environ.get("GT_ADAPTIVE_SETTLE_HARD_CAP_S", "10.0")
)
_SETTLE_SCREENSHOT_TIMEOUT_S = float(
    os.environ.get("GT_SETTLE_SCREENSHOT_TIMEOUT_S", "2.5")
)
_APP_LAUNCH_FIXED_SETTLE_S = float(
    os.environ.get("GT_APP_LAUNCH_FIXED_SETTLE_S", "10.0")
)
_APP_LAUNCH_PIXEL_DIFF_SIG_RATIO = float(
    os.environ.get("GT_APP_LAUNCH_PIXEL_DIFF_SIG_RATIO", "0.02")
)
_APP_LAUNCH_PIXEL_DIFF_INTENSITY = int(
    os.environ.get(
        "GT_APP_LAUNCH_PIXEL_DIFF_INTENSITY",
        os.environ.get("GT_SETTLE_PIXEL_DIFF_INTENSITY", "8"),
    )
)


def _app_launch_frame_changed(a: Optional[bytes], b: Optional[bytes]) -> bool:
    """True once the launcher frame has changed enough to look like a window."""
    if a is None or b is None:
        return False
    if _APP_LAUNCH_PIXEL_DIFF_SIG_RATIO <= 0:
        return _significant_pixel_change(a, b)
    try:
        from io import BytesIO

        from PIL import Image
        import numpy as np

        ia = np.asarray(Image.open(BytesIO(a)).convert("L"), dtype=np.int16)
        ib = np.asarray(Image.open(BytesIO(b)).convert("L"), dtype=np.int16)
        if ia.shape != ib.shape:
            return True
        sig = float((np.abs(ia - ib) > _APP_LAUNCH_PIXEL_DIFF_INTENSITY).mean())
        return sig >= _APP_LAUNCH_PIXEL_DIFF_SIG_RATIO
    except Exception:
        return _significant_pixel_change(a, b)


def _action_code(action: Any) -> str:
    if isinstance(action, str):
        return action
    if isinstance(action, dict):
        return str(action.get("command") or action.get("action") or "")
    return ""


def _literal_click_coordinates(action: Any) -> list[Tuple[float, float]]:
    """Extract literal pyautogui click coordinates from grounded action code."""
    code = _action_code(action)
    if not code:
        return []
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, TypeError):
        return []

    coordinates = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_name = ""
        if isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
        elif isinstance(node.func, ast.Name):
            func_name = node.func.id
        if func_name != "click":
            continue

        x_node = node.args[0] if len(node.args) >= 1 else None
        y_node = node.args[1] if len(node.args) >= 2 else None
        for keyword in node.keywords:
            if keyword.arg == "x":
                x_node = keyword.value
            elif keyword.arg == "y":
                y_node = keyword.value
        if not (
            isinstance(x_node, ast.Constant)
            and isinstance(y_node, ast.Constant)
            and isinstance(x_node.value, (int, float))
            and not isinstance(x_node.value, bool)
            and isinstance(y_node.value, (int, float))
            and not isinstance(y_node.value, bool)
        ):
            continue
        coordinates.append((float(x_node.value), float(y_node.value)))
    return coordinates


def _looks_like_gimp_open_button_click(action: Any) -> bool:
    """Recognize the 1920x1080 GIMP file chooser's Open-button click."""
    return any(
        970 <= x <= 1080 and 685 <= y <= 755
        for x, y in _literal_click_coordinates(action)
    )


def _looks_like_gimp_color_profile_convert_click(action: Any) -> bool:
    """Recognize GIMP's 1920x1080 color-profile Convert button."""
    return any(
        1140 <= x <= 1260 and 660 <= y <= 750
        for x, y in _literal_click_coordinates(action)
    )


def _looks_like_vscode_add_folder_click(action: Any) -> bool:
    """Recognize VS Code's File -> Add Folder to Workspace menu item."""
    return any(
        200 <= x <= 290 and 285 <= y <= 320
        for x, y in _literal_click_coordinates(action)
    )


def _is_vscode_add_folder_action(action: Any, title: Any) -> bool:
    """Scope delayed native-dialog recovery to a VS Code Add Folder action."""
    return _looks_like_vscode_add_folder_click(action) and (
        "visual studio code" in str(title or "").strip().lower()
    )


def _is_gimp_open_dialog_title(title: Any) -> bool:
    """Return whether the pre-action active window is GIMP's Open dialog."""
    return str(title or "").strip().lower() == "open image"


def _is_gimp_file_open_confirmation(action: Any, title: Any) -> bool:
    """Use one identical eligibility decision for main and rollout VMs."""
    return _looks_like_gimp_open_button_click(action) and _is_gimp_open_dialog_title(
        title
    )


def _is_gimp_color_profile_confirmation(action: Any, title: Any) -> bool:
    """Scope canvas repaint recovery to GIMP's RGB conversion dialog."""
    normalized_title = str(title or "").strip().lower().rstrip("?")
    return (
        _looks_like_gimp_color_profile_convert_click(action)
        and normalized_title == "convert to rgb working space"
    )


_VSCODE_MODAL_RECOVERY_FALSE_VALUES = {"0", "false", "no", "off"}
_VSCODE_MODAL_RECOVERY_EARLY_PROBES = 2
_VSCODE_MODAL_RECOVERY_TOTAL_PROBES = 4
_VSCODE_MODAL_RECOVERY_SCRIPT = r"""import subprocess,time

def run(argv, timeout=0.3):
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        ).stdout
    except Exception:
        return ""

def window_id(value):
    try:
        return int(value, 0)
    except Exception:
        return None

active_raw = run(["xdotool", "getactivewindow"]).strip()
active_id = window_id(active_raw)
rows = []
for line in run(["wmctrl", "-lx"]).splitlines():
    fields = line.split(None, 4)
    if len(fields) >= 3 and window_id(fields[0]) is not None:
        rows.append((fields[0], window_id(fields[0]), fields[2], fields[4] if len(fields) > 4 else ""))

active_row = next((row for row in rows if row[1] == active_id), None)
if active_row is None or active_row[2].lower() != "code.code":
    print("SKIP:not-vscode-parent")
elif active_row[3] == "Add Folder to Workspace":
    print("FOCUSED_VSCODE_MODAL:" + active_row[0])
else:
    candidates = []
    for wid, numeric_id, wm_class, title in rows:
        if (
            numeric_id == active_id
            or wm_class.lower() != active_row[2].lower()
            or title != "Add Folder to Workspace"
        ):
            continue
        props = run([
            "xprop", "-id", wid, "_NET_WM_STATE", "_NET_WM_WINDOW_TYPE"
        ])
        if (
            "_NET_WM_STATE_MODAL" in props
            and "_NET_WM_STATE_DEMANDS_ATTENTION" in props
            and "_NET_WM_WINDOW_TYPE_DIALOG" in props
        ):
            candidates.append((wid, numeric_id, title))
    if not candidates:
        print("SKIP:no-attention-modal")
    else:
        wid, numeric_id, title = candidates[-1]
        run(["wmctrl", "-ia", wid])
        time.sleep(0.1)
        focused_id = window_id(run(["xdotool", "getactivewindow"]).strip())
        if focused_id == numeric_id:
            print("RECOVERED_VSCODE_MODAL:" + wid + ":" + title)
        else:
            print("FAILED:" + wid + ":" + title)
"""


def _probe_vscode_attention_modal(controller, timeout_s: float) -> str:
    """Return recovered, pending, or terminal while probing VS Code focus."""
    if (
        os.environ.get("OSWORLD_VSCODE_MODAL_RECOVERY", "1").strip().lower()
        in _VSCODE_MODAL_RECOVERY_FALSE_VALUES
    ):
        return "terminal"
    http = getattr(controller, "_http", None)
    http_server = str(getattr(controller, "http_server", "") or "").rstrip("/")
    timeout_s = float(timeout_s)
    if http is None or not http_server or timeout_s < 0.5:
        return "terminal"
    connect_timeout_s = min(0.1, timeout_s / 4.0)
    read_timeout_s = max(0.1, timeout_s - connect_timeout_s)
    server_timeout_s = max(0.1, read_timeout_s - 0.1)
    try:
        response = http.post(
            f"{http_server}/execute",
            json={
                "command": ["python", "-c", _VSCODE_MODAL_RECOVERY_SCRIPT],
                "shell": False,
                "timeout": server_timeout_s,
            },
            timeout=(connect_timeout_s, read_timeout_s),
            headers={"Connection": "close"},
        )
        response.raise_for_status()
        result = response.json()
    except Exception:
        return "pending"
    if not isinstance(result, dict) or result.get("returncode") not in (None, 0):
        return "pending"
    output = str(result.get("output") or "")
    if "RECOVERED_VSCODE_MODAL:" in output:
        logger.info(
            "VS Code modal demanded attention behind its disabled parent; "
            "activated the modal window"
        )
        return "recovered"
    if "FOCUSED_VSCODE_MODAL:" in output:
        return "focused"
    if "SKIP:not-vscode-parent" in output:
        return "outside"
    # The Code parent is active but its native chooser may still be spawning.
    return "pending"


def _recover_vscode_attention_modal(controller, timeout_s: float) -> bool:
    """Raise a VS Code modal that Mutter left behind its disabled parent."""
    return _probe_vscode_attention_modal(controller, timeout_s) == "recovered"


_GIMP_REPAINT_SCRIPT = (
    "import subprocess,time,pyautogui\n"
    "pyautogui.FAILSAFE=False\n"
    "pyautogui.PAUSE=0.05\n"
    "wid=subprocess.check_output(['xdotool','getactivewindow'],text=True,timeout=0.15).strip()\n"
    "wm_class=subprocess.check_output(['xprop','-id',wid,'WM_CLASS'],"
    "text=True,timeout=0.15).strip().lower()\n"
    "title=subprocess.check_output(['xdotool','getwindowname',wid],"
    "text=True,timeout=0.15).strip().lower()\n"
    "if ('gimp' not in wm_class or title == 'open image' or "
    "('gimp' not in title and 'image manipulation program' not in title)):\n"
    " print('SKIP:'+wm_class+':'+title)\n"
    "else:\n"
    " pyautogui.press('tab')\n"
    " time.sleep(0.15)\n"
    " pyautogui.press('tab')\n"
    " print('RECOVERED:'+wm_class)\n"
)


def _recover_gimp_checkerboard(
    controller,
    frame: bytes,
    timeout_s: float,
) -> bool:
    """Force one state-preserving GIMP repaint within the remaining budget."""
    if not _looks_like_gimp_checkerboard(frame):
        return False
    http = getattr(controller, "_http", None)
    http_server = str(getattr(controller, "http_server", "") or "").rstrip("/")
    if http is None or not http_server:
        return False
    timeout_s = float(timeout_s)
    if timeout_s < 1.5:
        return False
    connect_timeout_s = min(0.1, timeout_s / 4.0)
    read_timeout_s = max(0.1, timeout_s - connect_timeout_s)
    server_timeout_s = max(0.1, read_timeout_s - 0.15)
    try:
        response = http.post(
            f"{http_server}/execute",
            json={
                "command": ["python", "-c", _GIMP_REPAINT_SCRIPT],
                "shell": False,
                "timeout": server_timeout_s,
            },
            timeout=(connect_timeout_s, read_timeout_s),
            headers={"Connection": "close"},
        )
        response.raise_for_status()
        result = response.json()
    except Exception:
        return False
    recovered = (
        isinstance(result, dict)
        and result.get("returncode") in (None, 0)
        and "RECOVERED:" in str(result.get("output") or "")
    )
    if recovered:
        logger.info(
            "GIMP canvas checkerboard remained stable; toggled docks twice to repaint"
        )
    return recovered


def adaptive_settle(
    controller,
    min_s: float = _ADAPTIVE_SETTLE_MIN_S,
    max_s: float = _ADAPTIVE_SETTLE_MAX_S,
    interval: float = _ADAPTIVE_SETTLE_INTERVAL_S,
    loading_check: Optional[Callable[[], bool]] = None,
    readiness_check: Optional[Callable[[], bool]] = None,
    extended_max_s: Optional[float] = None,
    settle_screenshot_timeout_s: Optional[float] = _SETTLE_SCREENSHOT_TIMEOUT_S,
    is_app_launch: bool = False,
    app_launch_fixed_s: float = _APP_LAUNCH_FIXED_SETTLE_S,
    stable_polls: int = _ADAPTIVE_SETTLE_STABLE_POLLS,
    hard_cap_s: Optional[float] = _ADAPTIVE_SETTLE_HARD_CAP_S,
    allow_gimp_checkerboard_recovery: bool = False,
    allow_vscode_modal_recovery: bool = False,
) -> Tuple[float, int]:
    """Settle after an action via semantic readiness and visual stability.

    If ``loading_check`` reports the browser tab is loading upfront, run
    **phase 1**: poll the check every ``interval`` until it returns False
    or ``extended_max_s`` elapses (network becomes idle). Then run
    **phase 2**: dhash stability loop with its own ``max_s`` budget. Phase
    2 is REQUIRED after phase 1 because SPA navigations (Chrome Web Store,
    GitHub Turbo, Google autocomplete) finish their XHR/fetch BEFORE React
    paints the new viewport content — exiting on network-idle alone can
    snapshot a mid-paint blank page while the rollout VM rendered fully,
    causing STATE1 mismatches even with a perfect network-idle detector.

    If loading_check reports not-loading upfront (static page / no CDP),
    fall through to dhash only — same behavior as the pre-tracker path.
    Re-check loading at the end in case dhash polling triggered new XHR.

    ``readiness_check`` handles non-browser applications such as LibreOffice.
    It is consulted before accepting a stable frame. When its target app is
    active near the normal visual budget, settling may continue up to the
    existing hard cap so a late repaint is not captured mid-transition.

    When `is_app_launch=True` (caller detected `agent.open(...)` or similar
    high-level launch action), poll until the launcher/overlay frame changes
    and the changed frame stabilizes, capped by `app_launch_fixed_s`. Plain
    dhash polling is unreliable for app launches because the static Activities
    overlay + top-bar title flip can look stable while the app window is still
    spawning silently. Requiring a substantial post-launch visual change keeps
    the fast path adaptive without exiting on the pre-window overlay.

    `settle_screenshot_timeout_s` caps each settle-poll HTTP request so a
    slow/unresponsive VM cannot overshoot `max_s`.  Set to None or 0 to
    rely on the controller's own timeout instead.

    Returns (elapsed_s, checks) where `checks` counts screenshots taken.
    """
    # Count modal recovery and all diagnostic I/O in the same returned/hard-cap
    # budget as visual settling. This keeps a missing dialog from adding an
    # unreported pre-settle delay.
    _t0 = time.time()
    _hard_cap = float(hard_cap_s) if (hard_cap_s or 0) > 0 else None
    vscode_modal_status = "not-scoped"
    vscode_modal_probe_count = 0

    def _record_vscode_modal_probe() -> None:
        try:
            setattr(controller, "_vscode_modal_probe_count", vscode_modal_probe_count)
            setattr(controller, "_vscode_modal_probe_status", vscode_modal_status)
        except Exception:
            pass

    if allow_vscode_modal_recovery:
        modal_deadline = _t0 + 4.0
        if _hard_cap is not None:
            modal_deadline = min(modal_deadline, _t0 + _hard_cap)
        no_modal_polls = 0
        while time.time() < modal_deadline:
            remaining_modal_s = modal_deadline - time.time()
            if remaining_modal_s < 0.5:
                break
            vscode_modal_status = _probe_vscode_attention_modal(
                controller,
                min(1.25, remaining_modal_s),
            )
            vscode_modal_probe_count += 1
            if vscode_modal_status in {"recovered", "focused", "terminal"}:
                break
            no_modal_polls += 1
            if no_modal_polls >= _VSCODE_MODAL_RECOVERY_EARLY_PROBES:
                break
            time.sleep(min(0.25, max(0.0, modal_deadline - time.time())))
    _record_vscode_modal_probe()

    checks = 0
    have_loading_path = loading_check is not None and extended_max_s is not None
    # App-launch: the pre-paint frame (GNOME Activities overlay + top-bar title
    # update) can look stable while the app window is still spawning silently.
    # Keep the 10s safety cap, but let the launch path exit early only after
    # the initial overlay frame visibly changes and the changed frame settles.
    _app_launch_active = bool(is_app_launch) and app_launch_fixed_s > 0
    ceiling = float(extended_max_s) if extended_max_s is not None else max_s
    if _app_launch_active:
        ceiling = max(ceiling, float(app_launch_fixed_s))
    if _hard_cap is not None:
        ceiling = min(ceiling, _hard_cap)
    _ss_timeout = (
        settle_screenshot_timeout_s if (settle_screenshot_timeout_s or 0) > 0 else None
    )

    # When GT_SETTLE_DEBUG_DIR is set, save each poll screenshot to a
    # per-settle-call subdirectory as t{elapsed:.2f}s_{hash8}.jpg so the
    # loading trajectory can be inspected post-run. Each call to
    # adaptive_settle gets its own subdir keyed by wall-clock timestamp.
    _debug_call_dir: Optional[str] = None
    _settle_debug_dir = os.environ.get("GT_SETTLE_DEBUG_DIR", "").strip()
    if _settle_debug_dir:
        import datetime

        _call_ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        _debug_call_dir = os.path.join(_settle_debug_dir, f"settle_{_call_ts}")
        os.makedirs(_debug_call_dir, exist_ok=True)

    # Use wall-clock time throughout so that blocking I/O inside screenshot
    # calls and loading_check() is counted against the budget. The old
    # approach accumulated only time.sleep() durations in `elapsed`, which
    # meant a hung VM could keep the loop running indefinitely (each hung
    # screenshot call added ~100s of real time while elapsed stayed at 5s).
    def _elapsed() -> float:
        return time.time() - _t0

    def _wait_for_load_complete() -> None:
        while _elapsed() < ceiling:
            time.sleep(min(interval, ceiling - _elapsed()))
            if _elapsed() >= ceiling:
                return
            if not loading_check():  # type: ignore[misc]
                return

    def _run_visual_stability_loop(
        loop_loading_check: Optional[Callable[[], bool]] = None,
        *,
        allow_cdp_budget_extend: bool = False,
    ) -> None:
        nonlocal checks

        def _visual_loading_check() -> bool:
            nonlocal vscode_modal_probe_count, vscode_modal_status
            if loop_loading_check is not None and bool(loop_loading_check()):
                return True
            if readiness_check is not None and bool(readiness_check()):
                return True
            if (
                allow_vscode_modal_recovery
                and vscode_modal_status not in {"recovered", "focused", "terminal"}
                and vscode_modal_probe_count < _VSCODE_MODAL_RECOVERY_TOTAL_PROBES
            ):
                modal_cap_s = _hard_cap if _hard_cap is not None else ceiling
                remaining_modal_s = modal_cap_s - _elapsed()
                if remaining_modal_s >= 0.5:
                    vscode_modal_status = _probe_vscode_attention_modal(
                        controller,
                        min(0.75, remaining_modal_s),
                    )
                    vscode_modal_probe_count += 1
                    _record_vscode_modal_probe()
                    if vscode_modal_status in {"recovered", "focused"}:
                        # The screenshot was captured before this focus check;
                        # require a fresh stable sequence with the chooser up.
                        return True
                    if (
                        vscode_modal_status != "terminal"
                        and vscode_modal_probe_count
                        < _VSCODE_MODAL_RECOVERY_TOTAL_PROBES
                    ):
                        # One bounded later sample catches a chooser that is
                        # still spawning without pausing screenshot polling.
                        return True
            return False

        visual_loading_check = _visual_loading_check

        def _budget_extend_check() -> bool:
            # The visual loop already samples the combined loading verdict once
            # per screenshot. Only contribute the persistent target hint here.
            return bool(
                readiness_check is not None
                and getattr(readiness_check, "target_active", False)
                and getattr(
                    readiness_check,
                    "extend_while_target_active",
                    True,
                )
            )

        cdp_extended_cap_s = float(
            os.environ.get("GT_BROWSER_FIXED_SETTLE_CDP_EXTEND_S", "12.0")
        )
        readiness_extended_cap_s = getattr(readiness_check, "extended_max_s", None)
        if readiness_extended_cap_s is not None:
            cdp_extended_cap_s = max(
                cdp_extended_cap_s,
                float(readiness_extended_cap_s),
            )
        budget_s = max_s
        if _hard_cap is not None:
            remaining = _hard_cap - _elapsed()
            if remaining <= 0:
                return
            budget_s = min(budget_s, remaining)
            cdp_extended_cap_s = min(cdp_extended_cap_s, remaining)
        recovery_extended_cap_s = budget_s
        if allow_gimp_checkerboard_recovery:
            recovery_extended_cap_s = max(budget_s, max_s + 2.0)
            if _hard_cap is not None:
                recovery_extended_cap_s = min(
                    recovery_extended_cap_s,
                    max(0.0, _hard_cap - _elapsed()),
                )
        checks += run_dhash_stability_loop(
            controller,
            budget_s=budget_s,
            min_s=min_s,
            interval=interval,
            stable_polls=stable_polls,
            settle_screenshot_timeout_s=_ss_timeout,
            loading_check=visual_loading_check,
            debug_call_dir=_debug_call_dir,
            allow_cdp_budget_extend=(
                allow_cdp_budget_extend or readiness_check is not None
            ),
            cdp_extended_cap_s=cdp_extended_cap_s,
            budget_extend_check=(
                _budget_extend_check
                if allow_cdp_budget_extend or readiness_check is not None
                else None
            ),
            stable_frame_recovery=(
                (
                    lambda frame, timeout_s: _recover_gimp_checkerboard(
                        controller, frame, timeout_s
                    )
                )
                if allow_gimp_checkerboard_recovery
                else None
            ),
            stable_frame_blocker=(
                _looks_like_gimp_checkerboard
                if allow_gimp_checkerboard_recovery
                else None
            ),
            recovery_extended_cap_s=recovery_extended_cap_s,
        )

    def _run_app_launch_stability_loop() -> None:
        nonlocal checks
        prev_hash: Optional[int] = None
        prev_ss: Optional[bytes] = None
        baseline_hash: Optional[int] = None
        baseline_ss: Optional[bytes] = None
        seen_post_launch_change = False
        required_matches = max(1, int(stable_polls) - 1)
        consecutive_matches = 0
        first_iter = True

        while _elapsed() < ceiling:
            sleep_dur = min_s if first_iter else interval
            first_iter = False
            remaining = ceiling - _elapsed()
            if remaining > 0:
                time.sleep(min(sleep_dur, remaining))

            ss = _fast_settle_screenshot(
                controller,
                timeout=_ss_timeout,
            )
            checks += 1
            if ss is None:
                continue

            cur_hash = _compute_dhash(ss)
            if cur_hash is None:
                continue

            if _debug_call_dir:
                try:
                    with open(
                        os.path.join(
                            _debug_call_dir,
                            f"t{_elapsed():.2f}s_{cur_hash:08x}.jpg",
                        ),
                        "wb",
                    ) as fh:
                        fh.write(ss)
                except Exception:
                    pass

            if baseline_hash is None:
                baseline_hash = cur_hash
                baseline_ss = ss
                prev_hash = cur_hash
                prev_ss = ss
                continue

            if _app_launch_frame_changed(baseline_ss, ss):
                seen_post_launch_change = True

            if prev_hash is not None and cur_hash == prev_hash:
                consecutive_matches += 1
                if (
                    seen_post_launch_change
                    and consecutive_matches >= required_matches
                    and _elapsed() >= min_s
                ):
                    if _significant_pixel_change(prev_ss, ss):
                        consecutive_matches = 0
                        prev_hash = cur_hash
                        prev_ss = ss
                        continue
                    if readiness_check is not None and bool(readiness_check()):
                        consecutive_matches = 0
                        prev_hash = cur_hash
                        prev_ss = ss
                        continue
                    break
            else:
                consecutive_matches = 0

            prev_hash = cur_hash
            prev_ss = ss

    # Loading trackers may own sessions or debugger sockets. Close each unique
    # tracker when done; plain test callables remain compatible.
    try:
        if _app_launch_active:
            _run_app_launch_stability_loop()
            if have_loading_path and _elapsed() < ceiling and loading_check():  # type: ignore[misc]
                _wait_for_load_complete()
            return _elapsed(), checks

        # Phase 1: network-idle wait (if browser tab is loading upfront).
        if have_loading_path and loading_check():  # type: ignore[misc]
            _wait_for_load_complete()
            # Phase 2: dhash UI-paint stability with its own max_s budget.
            # Critical for SPAs: network goes idle BEFORE React finishes
            # painting, so without this the live capture can land on a
            # mid-paint blank viewport while the rollout rendered fully.
            _run_visual_stability_loop(
                loading_check,
                allow_cdp_budget_extend=True,
            )
            # Phase 3: one more load-recheck in case the UI-paint loop
            # triggered a late XHR (lazy-loaded images, tracking pixels).
            if _elapsed() < ceiling and loading_check():  # type: ignore[misc]
                _wait_for_load_complete()
            return _elapsed(), checks

        _run_visual_stability_loop()

        if have_loading_path and _elapsed() < ceiling and loading_check():  # type: ignore[misc]
            _wait_for_load_complete()

        return _elapsed(), checks
    finally:
        closed_ids = set()
        for check in (loading_check, readiness_check):
            if check is None or id(check) in closed_ids:
                continue
            closed_ids.add(id(check))
            _close = getattr(check, "close", None)
            if callable(_close):
                try:
                    _close()
                except Exception:
                    pass
