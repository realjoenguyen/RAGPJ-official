#!/usr/bin/env python3
"""
Launch one OSWorld VM, run setup for a single task, then keep the VM alive so you can
complete the task manually via VNC/SSH.

Example:
  python scripts/python/launch_manual_task_vm.py \
    --task_id gimp/2a729ded-3296-423d-aec4-7dd55ed5fbb3 \
    --provider_name singularity \
    --singularity_server vmhost1
"""

from __future__ import annotations

import _thread
import argparse
import json
import logging
import os
import select
import signal
import sys
import threading
import time
from typing import TYPE_CHECKING, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_SCRIPT_DIR))
sys.path.insert(0, _REPO_ROOT)
sys.path.insert(0, _SCRIPT_DIR)

from desktop_env.qga_policy import disable_qga_control_plane_for_normal_vm
from task_helpers import find_task_domain, resolve_task_config  # noqa: E402

try:
    from dotenv import load_dotenv

    _DOTENV = os.path.join(_REPO_ROOT, ".env")
    if os.path.isfile(_DOTENV):
        load_dotenv(_DOTENV)
except Exception:
    pass

if TYPE_CHECKING:
    from desktop_env.desktop_env import DesktopEnv

# Manual / test launches don't need the long post-setup settle wait that
# eval pipelines use to absorb late-loading UI. Override unless the caller
# explicitly set SETUP_POST_SETUP_DELAY in the environment.
os.environ.setdefault("SETUP_POST_SETUP_DELAY", "5")

DEFAULT_SCREEN_SIZE = (1920, 1080)


class _StopController:
    """Handle shutdown requests from OS signals and fallback terminal input."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._event = threading.Event()
        self.reason: Optional[str] = None
        self._stdin_fd: Optional[int] = None
        self._stdin_thread: Optional[threading.Thread] = None
        self._termios = None
        self._old_term_attrs = None

    @property
    def stop_requested(self) -> bool:
        return self._event.is_set()

    def request_stop(self, reason: str) -> None:
        if self._event.is_set():
            return
        self.reason = reason
        self._event.set()
        self._logger.info("Stop requested (%s).", reason)

    def install_signal_handlers(self) -> None:
        def _handle_signal(signum: int, _frame: object) -> None:
            try:
                signal_name = signal.Signals(signum).name
            except Exception:
                signal_name = str(signum)
            self.request_stop(f"signal:{signal_name}")
            raise KeyboardInterrupt()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_signal)
                signal.siginterrupt(sig, True)
            except Exception as e:
                self._logger.debug("Could not install handler for %s: %s", sig, e)

    def start_stdin_fallback(self) -> None:
        # Some IDE consoles pass Ctrl+C as a literal character instead of SIGINT.
        if not (hasattr(sys.stdin, "isatty") and sys.stdin.isatty()):
            return
        try:
            import termios
            import tty
        except Exception:
            return
        try:
            fd = sys.stdin.fileno()
            old_attrs = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        except Exception as e:
            self._logger.debug("stdin Ctrl+C fallback disabled: %s", e)
            return
        self._stdin_fd = fd
        self._termios = termios
        self._old_term_attrs = old_attrs
        self._stdin_thread = threading.Thread(
            target=self._stdin_watch_loop,
            name="manual_vm_stdin_watch",
            daemon=True,
        )
        self._stdin_thread.start()

    def _stdin_watch_loop(self) -> None:
        if self._stdin_fd is None:
            return
        while not self._event.is_set():
            try:
                readable, _, _ = select.select([self._stdin_fd], [], [], 0.25)
            except Exception:
                return
            if not readable:
                continue
            try:
                ch = os.read(self._stdin_fd, 1)
            except Exception:
                return
            if ch == b"\x03":  # Ctrl+C as literal ETX byte
                self.request_stop("stdin_ctrl_c")
                _thread.interrupt_main()
                return
            if ch in (b"q", b"Q"):
                self.request_stop("stdin_q")
                _thread.interrupt_main()
                return

    def cleanup(self) -> None:
        if (
            self._termios is None
            or self._stdin_fd is None
            or self._old_term_attrs is None
        ):
            return
        try:
            self._termios.tcsetattr(
                self._stdin_fd, self._termios.TCSADRAIN, self._old_term_attrs
            )
        except Exception:
            pass


class _AgentShim:
    """Minimal shim so adaptive_settle (expects agent._controller + optional
    _chromium_endpoint) works with a DesktopEnv."""

    def __init__(self, controller, chromium_endpoint=None) -> None:
        self._controller = controller
        self._chromium_endpoint = chromium_endpoint


def _benchmark_adaptive_settle(env, logger: logging.Logger) -> None:
    """Run a handful of representative actions and exercise all three
    adaptive_settle code paths: baseline adaptive, `is_app_launch` (change-
    guard), and `loading_check` (browser CDP extended wait).
    """
    from desktop_env.controllers.browser_loading import (
        BROWSER_EXTENDED_SETTLE_MAX_S,
    )
    from desktop_env.controllers.settle import adaptive_settle
    from mm_agents.gta1.gt_rollout.browser_settle import (
        _browser_is_still_loading,
        _build_browser_loading_tracker,
    )

    vm_ip = getattr(env, "vm_ip", None)
    chromium_port = getattr(env, "chromium_port", None)
    endpoint = (vm_ip, chromium_port) if (vm_ip and chromium_port) else None
    shim = _AgentShim(env.controller, chromium_endpoint=endpoint)
    print(f"  CDP endpoint: {endpoint}")

    def _run(label: str, cmd: Optional[str], **settle_kw) -> None:
        if cmd:
            try:
                env.controller.execute_python_command(cmd)
            except Exception as e:
                print(f"  [{label}] action failed: {e}")
                return
        _t0 = time.time()
        # Use NetworkIdleTracker (the production gate) — exercises the
        # same CDP subscription path the live + rollout settles use.
        tracker = _build_browser_loading_tracker(shim)
        try:
            elapsed, checks = adaptive_settle(
                shim._controller,
                loading_check=tracker,
                extended_max_s=(
                    BROWSER_EXTENDED_SETTLE_MAX_S if tracker is not None else None
                ),
                **settle_kw,
            )
        except Exception as e:
            print(f"  [{label}] settle raised: {e}")
            return
        wall = time.time() - _t0
        try:
            # Post-settle probe uses the one-shot readyState check so we
            # see a fresh verdict (tracker was closed by adaptive_settle).
            loading_now = _browser_is_still_loading(shim)
        except Exception:
            loading_now = "err"
        kw_desc = "+".join(f"{k}={v}" for k, v in settle_kw.items()) or "default"
        print(
            f"  [{label:<44s}] settle={elapsed:5.2f}s checks={checks:>2d} "
            f"wall={wall:5.2f}s loading_after={loading_now}  [{kw_desc}]"
        )
        logger.info(
            "adaptive_settle bench %r: wall=%.2fs settle=%.2fs checks=%d kw=%s",
            label,
            wall,
            elapsed,
            checks,
            kw_desc,
        )

    print("")
    print("=" * 78)
    print("ADAPTIVE SETTLE BENCHMARK — 3 code paths")
    print("=" * 78)
    logger.info("Starting adaptive settle benchmark.")

    print("\n--- path 1/3: baseline adaptive (fast actions should exit early)")
    _run("idle (no action)", None)
    _run("move mouse", "import pyautogui; pyautogui.moveTo(400, 300)")
    _run(
        "hotkey ctrl+l (focus URL bar)",
        "import pyautogui; pyautogui.hotkey('ctrl', 'l')",
    )

    print("\n--- path 2/3: is_app_launch=True (change-guard + extended cap)")
    # Close all chrome first so Activities search → app opens cleanly.
    try:
        env.controller.execute_python_command(
            "import subprocess; subprocess.run(['pkill', '-f', 'chrome'])"
        )
        time.sleep(2)
    except Exception:
        pass
    # Simulated agent.open(expe-results.xlsx): Activities search + Enter.
    # On a fresh VM this file may not exist — the Enter still dismisses the
    # overlay, which is the scenario we're testing (the transition itself).
    app_open_cmd = (
        "import pyautogui, time; "
        "pyautogui.hotkey('win'); time.sleep(0.5); "
        "pyautogui.write('Firefox', interval=0.02); time.sleep(2.0); "
        "pyautogui.hotkey('enter'); time.sleep(0.5)"
    )
    _run("agent.open Firefox (no flag — may early-exit)", app_open_cmd)
    # Close again, then test WITH the flag.
    try:
        env.controller.execute_python_command(
            "import subprocess; subprocess.run(['pkill', '-f', 'firefox'])"
        )
        time.sleep(2)
        env.controller.execute_python_command(
            "import pyautogui; pyautogui.press('escape')"
        )
        time.sleep(1)
    except Exception:
        pass
    _run(
        "agent.open Firefox (is_app_launch=True)",
        app_open_cmd,
        is_app_launch=True,
        app_launch_fixed_s=8.0,
    )

    print("\n--- path 3/3: browser loading_check (CDP extended wait)")
    # Launch chrome to a slow-loading page; the loading_check path should
    # extend settle up to BROWSER_EXTENDED_SETTLE_MAX_S (10s) while
    # document.readyState != complete.
    _run(
        "chrome --new-window arxiv (CDP loading extension)",
        "import subprocess, time; "
        "subprocess.Popen(['google-chrome', '--new-window', "
        "'https://arxiv.org/abs/1810.04805']); time.sleep(1)",
    )
    _run(
        "click random coord (loading_check should be False)",
        "import pyautogui; pyautogui.click(900, 500)",
    )

    print("=" * 78)
    print("")


def _benchmark_gimp_prewarm(
    env,
    image_url: str,
    image_dest: str,
    artifact_dir: str,
    logger: logging.Logger,
    probe_duration_s: float = 30.0,
    probe_interval_s: float = 0.5,
) -> None:
    """Compare GIMP cold vs. warm open times for a given image.

    Flow (within one VM):
      1. Download `image_url` → `image_dest` on the VM so the benchmark has
         the same payload the failing task uses.
      2. **Cold pass**: kill any GIMP, launch `gimp <image>` via subprocess,
         poll dhash every `probe_interval_s` for `probe_duration_s`. Record
         time-to-final-stable-state (the final dhash = image rendered).
      3. Kill GIMP. Pre-warm: `timeout 15 gimp --no-splash
         --batch='(gimp-quit 0)'` (with DISPLAY=:0; warms GTK + plugins +
         fonts + binary page cache). Kill GIMP again.
      4. **Warm pass**: same as cold, now after pre-warm.
      5. Save per-scenario screenshot timeline + trajectory CSV to
         `artifact_dir`; print a cold vs. warm comparison.

    time-to-final-stable is robust to the intermediate "checkerboard
    canvas" plateau: the final stable dhash is computed from the last
    25 % of the trajectory, then we walk forward and return the first
    time we enter that stable state for 3 consecutive polls.
    """
    from collections import Counter
    import shlex

    from desktop_env.controllers.settle import (
        _compute_dhash,
        _fast_settle_screenshot,
    )

    def _vm_exec(cmd: str, timeout: float = 30.0) -> None:
        """Run a shell command on the VM via the execute endpoint."""
        import requests as _requests

        vm_ip = getattr(env, "vm_ip", None)
        server_port = getattr(env, "server_port", 5000)
        url = f"http://{vm_ip}:{server_port}/setup/execute"
        try:
            resp = _requests.post(
                url,
                json={"command": cmd, "shell": True},
                timeout=timeout,
            )
            if resp.status_code != 200:
                logger.warning(
                    "VM exec returned %d for %r: %s",
                    resp.status_code,
                    cmd[:120],
                    resp.text[:200],
                )
        except Exception as e:
            logger.warning("VM exec failed for %r: %s", cmd[:120], e)

    def _ensure_no_gimp() -> None:
        _vm_exec("pkill -9 -f gimp || true", timeout=15)
        time.sleep(2.0)

    def _download_image() -> None:
        # -L follows redirects (HuggingFace CDN), --silent avoids noisy logs.
        _vm_exec(
            f"curl -sSL -o {shlex.quote(image_dest)} {shlex.quote(image_url)} "
            f"&& ls -l {shlex.quote(image_dest)}",
            timeout=90,
        )

    def _launch_gimp_with(image_path: str) -> None:
        # Mirror the agent's grounded command: run in a shell with DISPLAY=:0
        # and background with `&` so the Popen returns immediately.
        _vm_exec(
            f"DISPLAY=:0 gimp {shlex.quote(image_path)} >/tmp/gimp_launch.log 2>&1 &",
            timeout=10,
        )

    def _prewarm_gimp() -> float:
        t0 = time.time()
        # --no-splash: skip splash; --new-instance: don't attach to running
        # GIMP; --batch='(gimp-quit 0)': quit immediately after init.
        # `timeout 15` is a hard ceiling; a healthy warm takes 3-6s.
        _vm_exec(
            "DISPLAY=:0 timeout 15 gimp --no-splash --new-instance "
            "--batch='(gimp-quit 0)' >/tmp/gimp_prewarm.log 2>&1",
            timeout=30,
        )
        return time.time() - t0

    def _poll_trajectory(
        duration_s: float, interval_s: float, out_dir: str, label: str
    ) -> list:
        """Return list of (t, dhash) and write keyframe screenshots."""
        os.makedirs(out_dir, exist_ok=True)
        traj: list = []
        keyframes = {2.0, 5.0, 10.0, 15.0, 20.0, 25.0, 29.0}
        t0 = time.time()
        next_keyframe_idx = 0
        sorted_keys = sorted(keyframes)
        while True:
            t = time.time() - t0
            if t >= duration_s:
                break
            ss = _fast_settle_screenshot(env.controller, timeout=2.0)
            dh = _compute_dhash(ss) if ss else None
            traj.append((t, dh))
            while (
                next_keyframe_idx < len(sorted_keys)
                and t >= sorted_keys[next_keyframe_idx]
            ):
                if ss is not None:
                    fp = os.path.join(
                        out_dir, f"{label}_t{sorted_keys[next_keyframe_idx]:04.1f}s.jpg"
                    )
                    with open(fp, "wb") as f:
                        f.write(ss)
                next_keyframe_idx += 1
            # Sleep remaining into next slot.
            sleep_for = interval_s - ((time.time() - t0) - t)
            if sleep_for > 0:
                time.sleep(sleep_for)
        return traj

    def _time_to_final_stable(traj, stable_polls: int = 3):
        dhs = [dh for _, dh in traj if dh is not None]
        if len(dhs) < stable_polls:
            return None, None
        tail = dhs[3 * len(dhs) // 4 :]
        final_dh = Counter(tail).most_common(1)[0][0]
        consecutive = 0
        run_start_idx: Optional[int] = None
        for i, (t, dh) in enumerate(traj):
            if dh == final_dh:
                if consecutive == 0:
                    run_start_idx = i
                consecutive += 1
                if consecutive >= stable_polls:
                    return traj[run_start_idx][0], final_dh
            else:
                consecutive = 0
                run_start_idx = None
        return None, final_dh

    def _save_trajectory_csv(traj, path: str) -> None:
        with open(path, "w") as f:
            f.write("t,dhash\n")
            for t, dh in traj:
                f.write(f"{t:.3f},{dh if dh is not None else ''}\n")

    print("")
    print("=" * 78)
    print(f"GIMP PRE-WARM BENCHMARK — image: {image_url}")
    print("=" * 78)
    logger.info(
        "Starting GIMP pre-warm benchmark (image=%s dest=%s)", image_url, image_dest
    )

    bench_dir = os.path.join(artifact_dir, "gimp_prewarm_bench")
    os.makedirs(bench_dir, exist_ok=True)

    print("\n[step 1/4] Downloading image to VM...")
    _download_image()

    print("\n[step 2/4] Cold pass — GIMP has never been launched in this VM.")
    _ensure_no_gimp()
    _launch_gimp_with(image_dest)
    cold_t_launch = time.time()
    cold_traj = _poll_trajectory(probe_duration_s, probe_interval_s, bench_dir, "cold")
    cold_stable_t, cold_final_dh = _time_to_final_stable(cold_traj)
    _save_trajectory_csv(cold_traj, os.path.join(bench_dir, "cold_trajectory.csv"))
    print(
        f"  Cold time-to-final-stable: {cold_stable_t:.2f}s"
        if cold_stable_t is not None
        else "  Cold: never stabilized in window"
    )

    print("\n[step 3/4] Pre-warming GIMP (hidden batch launch+quit)...")
    _ensure_no_gimp()
    prewarm_s = _prewarm_gimp()
    print(f"  Pre-warm elapsed: {prewarm_s:.2f}s")

    print("\n[step 4/4] Warm pass — launching same GIMP+image after pre-warm.")
    _ensure_no_gimp()
    _launch_gimp_with(image_dest)
    warm_t_launch = time.time()
    warm_traj = _poll_trajectory(probe_duration_s, probe_interval_s, bench_dir, "warm")
    warm_stable_t, warm_final_dh = _time_to_final_stable(warm_traj)
    _save_trajectory_csv(warm_traj, os.path.join(bench_dir, "warm_trajectory.csv"))
    print(
        f"  Warm time-to-final-stable: {warm_stable_t:.2f}s"
        if warm_stable_t is not None
        else "  Warm: never stabilized in window"
    )

    print("")
    print("=" * 78)
    print("RESULT")
    print("=" * 78)
    print(f"  Cold open time-to-stable:  {cold_stable_t}")
    print(f"  Warm open time-to-stable:  {warm_stable_t}")
    print(f"  Pre-warm cost:             {prewarm_s:.2f}s (paid once per VM)")
    if cold_stable_t and warm_stable_t:
        savings = cold_stable_t - warm_stable_t
        ratio = cold_stable_t / warm_stable_t
        print(f"  Savings per open:          {savings:+.2f}s")
        print(f"  Speedup:                   {ratio:.2f}x")
        print(
            f"  Net after 1 open+prewarm:  "
            f"{prewarm_s + warm_stable_t - cold_stable_t:+.2f}s"
        )
    if cold_final_dh is not None and warm_final_dh is not None:
        same_final = cold_final_dh == warm_final_dh
        print(
            f"  Final dhash match:         "
            f"{'yes' if same_final else 'no'} (cold={cold_final_dh}, warm={warm_final_dh})"
        )
    print(f"  Artifacts:                 {bench_dir}")
    print("=" * 78)
    logger.info(
        "GIMP pre-warm benchmark done: cold=%s warm=%s prewarm=%.2fs artifacts=%s",
        cold_stable_t,
        warm_stable_t,
        prewarm_s,
        bench_dir,
    )


def _apply_singularity_server(server: str) -> None:
    if server == "local":
        os.environ["SINGULARITY_SSH_VM_HOST"] = "local"
        os.environ["SINGULARITY_SSH_HOST"] = ""
        os.environ["SINGULARITY_REMOTE_HOST"] = "localhost"
    elif server == "vmhost1":
        os.environ["SINGULARITY_SSH_VM_HOST"] = "vmhost1"
        os.environ["SINGULARITY_SSH_HOST"] = "vmhost1"


def _default_client_password(provider_name: str) -> str:
    provider = (provider_name or "").strip().lower()
    if provider == "aws":
        return "osworld-public-evaluation"
    return "password"


def _create_desktop_env(args: argparse.Namespace) -> "DesktopEnv":
    # Import lazily so `--help` works even when runtime deps are not installed.
    from desktop_env.desktop_env import DesktopEnv

    screen_size = (args.screen_width, args.screen_height)
    if args.provider_name == "aws":
        from desktop_env.providers.aws.manager import IMAGE_ID_MAP

        region = args.region
        ami_id = IMAGE_ID_MAP[region].get(
            screen_size, IMAGE_ID_MAP[region][DEFAULT_SCREEN_SIZE]
        )
    else:
        region = ""
        ami_id = ""

    return DesktopEnv(
        path_to_vm=args.path_to_vm,
        action_space=args.action_space,
        provider_name=args.provider_name,
        region=region,
        snapshot_name=ami_id,
        screen_size=screen_size,  # type: ignore[arg-type]
        headless=args.headless,
        os_type="Ubuntu",
        require_a11y_tree=args.observation_type
        in ["a11y_tree", "screenshot_a11y_tree", "som"],
        enable_proxy=True,
        client_password=args.client_password,
        adaptive_settle_setup=args.adaptive_settle_setup,
        adaptive_settle_per_step=args.adaptive_settle_per_step,
        adaptive_settle_post_task=args.adaptive_settle_post_task,
    )


def _resolve_task(task_id_arg: str, examples_base: str) -> Tuple[str, str, str]:
    raw = (task_id_arg or "").strip()
    if not raw:
        raise ValueError("task_id is empty")

    if "/" in raw:
        task_type, task_id = raw.split("/", 1)
        task_type = task_type.strip()
        task_id = task_id.strip()
        path = resolve_task_config(task_type, task_id, os.path.dirname(examples_base))
        if not os.path.isfile(path):
            raise FileNotFoundError(
                f"Task example not found: {path} (from --task_id {task_type}/{task_id})"
            )
        return task_type, task_id, path

    task_id = raw
    matches = []
    task_type = find_task_domain(task_id, os.path.dirname(examples_base))
    if task_type:
        matches.append(
            (
                task_type,
                resolve_task_config(task_type, task_id, os.path.dirname(examples_base)),
            )
        )

    if not matches:
        raise FileNotFoundError(
            f"Task id {task_id} not found under {examples_base}. "
            "Use domain/task_id (e.g. chrome/...) or verify example JSON exists."
        )

    if len(matches) > 1:
        domains = ", ".join([m[0] for m in matches])
        raise RuntimeError(
            f"Task id {task_id} exists in multiple domains: {domains}. "
            "Please pass --task_id domain/task_id."
        )

    task_type, path = matches[0]
    return task_type, task_id, path


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Launch one VM and run setup for a single task for manual play."
    )
    parser.add_argument(
        "--task_id",
        required=True,
        help="Task identifier. Prefer domain/task_id (e.g. gimp/2a729ded-...).",
    )
    parser.add_argument(
        "--test_config_base_dir",
        type=str,
        default="evaluation_examples",
        help="Base dir containing examples/<domain>/<task_id>.json",
    )

    parser.add_argument("--path_to_vm", type=str, default=None)
    parser.add_argument(
        "--provider_name",
        type=str,
        default="singularity",
        choices=["aws", "virtualbox", "vmware", "docker", "azure", "singularity"],
    )
    parser.add_argument(
        "--singularity_server",
        type=str,
        default=os.getenv("SINGULARITY_SSH_VM_HOST", "vmhost1"),
        choices=["local", "vmhost1"],
        help="Only used when --provider_name singularity.",
    )
    parser.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        help="Run VM headless (recommended on servers).",
    )
    parser.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Disable headless mode.",
    )
    parser.set_defaults(headless=True)

    parser.add_argument("--action_space", type=str, default="pyautogui")
    parser.add_argument(
        "--observation_type",
        choices=["screenshot", "a11y_tree", "screenshot_a11y_tree", "som"],
        default="screenshot",
    )
    parser.add_argument("--screen_width", type=int, default=1920)
    parser.add_argument("--screen_height", type=int, default=1080)
    parser.add_argument("--region", type=str, default="us-west-2")
    parser.add_argument(
        "--client_password",
        type=str,
        default="",
        help=(
            "VM sudo/VNC password. Leave empty to use provider default "
            "(aws: osworld-public-evaluation, others: password)."
        ),
    )

    parser.add_argument(
        "--out_dir",
        type=str,
        default="results/manual_vm",
        help="Where to save post-setup artifacts (relative to repo root).",
    )
    parser.add_argument(
        "--save_setup_recording",
        action="store_true",
        help="Save setup recording as setup_recording.mp4. Default: stop and discard.",
    )
    parser.add_argument(
        "--max_alive_minutes",
        type=float,
        default=10.0,
        help="Auto-close VM after this many minutes (default: 10; use 0 to keep alive until Ctrl+C).",
    )
    parser.add_argument(
        "--log_level",
        type=str,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="INFO",
        help="Set terminal/file logging verbosity for VM launch/setup progress.",
    )
    parser.add_argument(
        "--run_eval",
        action="store_true",
        help="After setup, immediately run the evaluator and print the score. "
        "Useful for testing evaluation scripts without running an agent.",
    )
    parser.add_argument(
        "--pre_eval_cmd",
        type=str,
        default=None,
        help="Shell command to run on the VM (via server execute endpoint) immediately "
        "before --run_eval. Useful for simulating agent actions to verify the "
        "evaluator correctly scores them. Example: "
        "'gsettings set org.gnome.desktop.interface color-scheme prefer-light'",
    )
    parser.add_argument(
        "--test_adaptive_settle",
        action="store_true",
        help="After setup, run a few actions and compare adaptive_settle vs fixed 5s sleep.",
    )
    parser.add_argument(
        "--test_gimp_prewarm",
        action="store_true",
        help=(
            "After setup, benchmark GIMP cold vs. warm open time. Downloads "
            "--gimp_image_url to --gimp_image_dest on the VM, then runs a "
            "cold open, pre-warms GIMP, and runs a warm open. Prints "
            "time-to-stable and speedup."
        ),
    )
    parser.add_argument(
        "--gimp_image_url",
        type=str,
        default=(
            "https://huggingface.co/datasets/xlangai/ubuntu_osworld_file_cache/"
            "resolve/main/multi_apps/3c8f201a-009d-4bbe-8b65-a6f8b35bb57f/"
            "kingbird.jpeg"
        ),
        help="Image URL for --test_gimp_prewarm benchmark (fetched via curl on the VM).",
    )
    parser.add_argument(
        "--gimp_image_dest",
        type=str,
        default="/home/user/Desktop/kingbird.jpeg",
        help="On-VM path where --gimp_image_url is written before the benchmark.",
    )
    parser.add_argument(
        "--adaptive_settle_setup",
        nargs="?",
        const=True,
        default=True,
        type=lambda x: x.lower() not in ("0", "false", "no"),
        help="Enable/disable adaptive post-setup settle (default: True).",
    )
    parser.add_argument(
        "--adaptive_settle_per_step",
        nargs="?",
        const=True,
        default=True,
        type=lambda x: x.lower() not in ("0", "false", "no"),
        help="Enable/disable adaptive per-step settle (default: True).",
    )
    parser.add_argument(
        "--adaptive_settle_post_task",
        nargs="?",
        const=True,
        default=True,
        type=lambda x: x.lower() not in ("0", "false", "no"),
        help="Enable/disable adaptive post-task settle (default: True).",
    )
    parser.add_argument(
        "--pre_eval_js",
        type=str,
        default=None,
        help="JavaScript expression to evaluate in Chrome (via CDP from this host) "
        "immediately before --run_eval. The JS runs in the context of "
        "chrome://settings/appearance. Useful for simulating Chrome UI actions. "
        "Example: \"chrome.settingsPrivate.setPref('browser.theme.color_scheme', {value: 1})\"",
    )
    return parser.parse_args()


def _configure_client_password(
    args: argparse.Namespace, logger: logging.Logger
) -> None:
    if not (args.client_password or "").strip():
        args.client_password = _default_client_password(args.provider_name)
        logger.info(
            "client_password not provided; using provider default for %s.",
            args.provider_name,
        )
        return

    if (
        (args.provider_name or "").strip().lower() == "singularity"
        and args.client_password == "osworld-public-evaluation"
    ):
        logger.warning(
            "Using client_password=osworld-public-evaluation for singularity. "
            "If proxy setup fails with sudo return code 1, retry with --client_password password."
        )


def _configure_provider_runtime(
    args: argparse.Namespace, logger: logging.Logger
) -> None:
    logger.info(
        "Adaptive settle: setup=%s per_step=%s post_task=%s",
        args.adaptive_settle_setup,
        args.adaptive_settle_per_step,
        args.adaptive_settle_post_task,
    )

    if args.provider_name != "singularity":
        return

    logger.info("Applying singularity server mode: %s", args.singularity_server)
    _apply_singularity_server(args.singularity_server)
    os.environ.setdefault("OSWORLD_WORKER_INDEX", "0")
    os.environ.setdefault("OSWORLD_NUM_ENVS", "1")
    logger.info(
        "Singularity worker env set: OSWORLD_WORKER_INDEX=%s OSWORLD_NUM_ENVS=%s",
        os.environ.get("OSWORLD_WORKER_INDEX"),
        os.environ.get("OSWORLD_NUM_ENVS"),
    )


def _load_task_example(
    args: argparse.Namespace, logger: logging.Logger
) -> Optional[Tuple[str, str, str, dict]]:
    examples_base = os.path.join(_REPO_ROOT, args.test_config_base_dir, "examples")
    if not os.path.isdir(examples_base):
        logger.error("Examples directory not found: %s", examples_base)
        print(f"❌ Examples directory not found: {examples_base}")
        return None

    try:
        task_type, task_id, example_path = _resolve_task(args.task_id, examples_base)
    except Exception as e:
        logger.exception("Failed to resolve task_id=%s", args.task_id)
        print(f"❌ Failed to resolve task: {e}")
        return None
    logger.info("Resolved task_id=%s to %s/%s", args.task_id, task_type, task_id)

    try:
        with open(example_path, "r", encoding="utf-8") as f:
            example = json.load(f)
    except Exception as e:
        logger.exception("Failed to read task example: %s", example_path)
        print(f"❌ Failed to read task example {example_path}: {e}")
        return None
    logger.info("Loaded task example: %s", example_path)
    return task_type, task_id, example_path, example


def _artifact_paths(
    args: argparse.Namespace, task_type: str, task_id: str
) -> Tuple[str, str, str]:
    artifact_dir = os.path.join(_REPO_ROOT, args.out_dir, task_type, task_id)
    os.makedirs(artifact_dir, exist_ok=True)
    return (
        artifact_dir,
        os.path.join(artifact_dir, "post_setup.png"),
        os.path.join(artifact_dir, "setup_recording.mp4"),
    )


def _print_launch_header(
    task_type: str,
    task_id: str,
    example_path: str,
    example: dict,
    artifact_dir: str,
) -> None:
    instruction = (example.get("instruction") or "").strip()
    print(f"🚀 Launching VM for task: {task_type}/{task_id}")
    print(f"📄 Example file: {example_path}")
    if instruction:
        print(f"📝 Instruction: {instruction}")
    print(f"📁 Artifacts: {artifact_dir}")
    print("")


def _save_post_setup_screenshot(
    obs: dict,
    post_setup_path: str,
    logger: logging.Logger,
) -> None:
    screenshot_bytes = obs.get("screenshot")
    if screenshot_bytes:
        with open(post_setup_path, "wb") as f:
            f.write(screenshot_bytes)
        print(f"🖼️  Saved post-setup screenshot: {post_setup_path}")
        logger.info("Saved post-setup screenshot: %s", post_setup_path)
        return

    print("⚠️  No screenshot bytes in post-setup observation.")
    logger.warning("No screenshot bytes found in post-setup observation.")


def _stop_setup_recording(
    env: "DesktopEnv",
    setup_recording_path: str,
    save: bool,
    logger: logging.Logger,
) -> None:
    # setup_controller.setup starts recording during reset; stop it now so manual
    # interaction is not continuously encoded unless user requested capture.
    try:
        env.controller.end_recording(setup_recording_path, save=save)
        logger.info(
            "Stopped setup recording (save=%s, path = %s)",
            save,
            setup_recording_path,
        )
        if save and os.path.isfile(setup_recording_path):
            print(f"🎬 Saved setup recording: {setup_recording_path}")
            logger.info("Saved setup recording: %s", setup_recording_path)
    except Exception as e:
        print(f"⚠️  Could not stop setup recording cleanly: {e}")
        logger.exception("Could not stop setup recording cleanly.")


def _run_pre_eval_cmd(
    env: "DesktopEnv", args: argparse.Namespace, logger: logging.Logger
) -> None:
    if not (args.run_eval and args.pre_eval_cmd):
        return

    vm_ip = getattr(env, "vm_ip", None)
    server_port = getattr(env, "server_port", 5000)
    print(f"⚙️  Running pre-eval command on VM: {args.pre_eval_cmd}")
    logger.info("Running pre_eval_cmd on VM: %s", args.pre_eval_cmd)
    try:
        import requests as _requests

        resp = _requests.post(
            f"http://{vm_ip}:{server_port}/setup/execute",
            json={"command": args.pre_eval_cmd, "shell": True},
            timeout=60,
        )
        resp.raise_for_status()
        print(f"✅ pre_eval_cmd succeeded (status {resp.status_code})")
        logger.info("pre_eval_cmd response: %s %s", resp.status_code, resp.text[:200])
        print("⏳ Waiting 8s for VM to settle after pre_eval_cmd...")
        time.sleep(8)
    except Exception as e:
        print(f"⚠️  pre_eval_cmd failed: {e}")
        logger.exception("pre_eval_cmd failed.")


def _resolve_cdp_host(vm_ip: Optional[str]) -> Optional[str]:
    if vm_ip in ("localhost", "127.0.0.1"):
        return vm_ip
    try:
        import socket as _socket

        return _socket.gethostbyname(vm_ip) if vm_ip else vm_ip
    except Exception:
        return vm_ip


def _run_pre_eval_js(
    env: "DesktopEnv", args: argparse.Namespace, logger: logging.Logger
) -> None:
    if not (args.run_eval and args.pre_eval_js):
        return

    vm_ip = getattr(env, "vm_ip", None)
    chromium_port = getattr(env, "chromium_port", 9222)
    remote_url = f"http://{_resolve_cdp_host(vm_ip)}:{chromium_port}"
    print(f"⚙️  Running pre-eval JS in Chrome via CDP ({remote_url})")
    print(f"    JS: {args.pre_eval_js}")
    logger.info("Running pre_eval_js via CDP at %s: %s", remote_url, args.pre_eval_js)
    try:
        from playwright.sync_api import sync_playwright

        _js_result = None
        _cdp_attempts = 5
        for _attempt in range(1, _cdp_attempts + 1):
            try:
                with sync_playwright() as p:
                    browser = p.chromium.connect_over_cdp(remote_url, timeout=10000)
                    ctx = (
                        browser.contexts[0]
                        if browser.contexts
                        else browser.new_context()
                    )
                    page = ctx.new_page()
                    page.goto(
                        "chrome://settings/appearance",
                        wait_until="domcontentloaded",
                        timeout=30000,
                    )
                    page.wait_for_timeout(2000)
                    _js_result = _execute_pre_eval_js_directive(
                        page, ctx, args.pre_eval_js
                    )
                    page.wait_for_timeout(2000)
                    browser.close()
                break
            except Exception as _cdp_err:
                if _attempt < _cdp_attempts:
                    print(
                        f"⏳ CDP attempt {_attempt}/{_cdp_attempts} failed ({_cdp_err!s:.80}), retrying in 3s..."
                    )
                    time.sleep(3)
                else:
                    raise
        print(f"✅ pre_eval_js executed. Result: {_js_result}")
        logger.info("pre_eval_js result: %s", _js_result)
        print("⏳ Waiting 3s for Chrome to apply JS changes...")
        time.sleep(3)
    except Exception as e:
        print(f"⚠️  pre_eval_js failed: {e}")
        logger.exception("pre_eval_js failed.")


def _execute_pre_eval_js_directive(page, ctx, directive: str):
    if directive.startswith("nav:"):
        nav_url = directive[len("nav:") :].strip()
        print(f"    Navigating existing Chrome tab to: {nav_url!r}")
        existing_pages = ctx.pages
        nav_target = existing_pages[0] if existing_pages else page
        nav_target.goto(nav_url, wait_until="domcontentloaded", timeout=30000)
        return f"navigated:{nav_url}"

    if directive.startswith("click:"):
        click_text = directive[len("click:") :].strip()
        print(f"    Clicking element with text: {click_text!r}")
        page.locator(f"text={click_text}").first.click(timeout=5000)
        return f"clicked:{click_text}"

    if directive.startswith("select:"):
        sel_val = directive[len("select:") :].strip()
        print(f"    Selecting option value={sel_val!r} from color_scheme select")
        sel_js = """() => {
  const walk = (r, acc) => { acc.push(r); for (const el of r.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot, acc); };
  const roots = [];
  walk(document, roots);
  for (const r of roots) {
    for (const sel of r.querySelectorAll('select')) {
      const opts = Array.from(sel.options);
      if (opts.some(o => o.value === '0' || o.value === '1' || o.value === '2')) {
        if (opts.some(o => o.text.toLowerCase().trim() === 'light')) {
          return { found: true, frameUrl: document.URL, tag: sel.tagName, optCount: opts.length };
        }
      }
    }
  }
  return { found: false };
}"""
        sel_info = page.evaluate(sel_js)
        print(f"    Select discovery: {sel_info}")
        sel_result = page.evaluate(f"""() => {{
  const walk = (r, acc) => {{ acc.push(r); for (const el of r.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot, acc); }};
  const roots = [];
  walk(document, roots);
  for (const r of roots) {{
    for (const sel of r.querySelectorAll('select')) {{
      const opts = Array.from(sel.options);
      if (opts.some(o => o.text.toLowerCase().trim() === 'light')) {{
        const nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
        nativeInputValueSetter.call(sel, '{sel_val}');
        sel.dispatchEvent(new Event('input', {{bubbles: true, composed: true}}));
        sel.dispatchEvent(new Event('change', {{bubbles: true, composed: true}}));
        return 'native-set:' + sel.value;
      }}
    }}
  }}
  return 'not_found';
}}""")
        return f"select_option:{sel_result}"

    return page.evaluate(directive)


def _run_evaluator_if_requested(
    env: "DesktopEnv", args: argparse.Namespace, logger: logging.Logger
) -> None:
    if not args.run_eval:
        return

    print("🔍 Running evaluator (--run_eval)...")
    logger.info("Running evaluator via env.evaluate()...")
    try:
        score = env.evaluate()
        details = getattr(env, "_last_evaluation_details", None)
        print(f"📊 Evaluation score: {score}")
        if details:
            print(f"📝 Evaluation details: {details}")
        logger.info("Evaluator returned score=%.4f details=%s", score, details)
    except Exception as e:
        print(f"❌ Evaluator raised an exception: {e}")
        logger.exception("Evaluator raised an exception.")


def _run_requested_benchmarks(
    env: "DesktopEnv",
    args: argparse.Namespace,
    artifact_dir: str,
    logger: logging.Logger,
) -> None:
    if args.test_adaptive_settle:
        _benchmark_adaptive_settle(env, logger)

    if args.test_gimp_prewarm:
        _benchmark_gimp_prewarm(
            env,
            image_url=args.gimp_image_url,
            image_dest=args.gimp_image_dest,
            artifact_dir=artifact_dir,
            logger=logger,
        )


def _print_ready_summary(env: "DesktopEnv", logger: logging.Logger) -> None:
    vnc_url = getattr(env, "vnc_url_autoconnect", None) or getattr(env, "vnc_url", None)
    vm_ip = getattr(env, "vm_ip", None)
    server_port = getattr(env, "server_port", 5000)
    ssh_port = getattr(env, "ssh_port", None)

    print("")
    print("✅ Setup complete. VM is ready for manual interaction.")
    if vnc_url:
        vnc_port = getattr(env, "vnc_port", None)
        if vnc_port:
            print(
                f"🌐 noVNC: http://localhost:{vnc_port}/vnc.html?resize=scale&autoconnect=true&password=password"
            )
        else:
            print(f"🌐 noVNC: {vnc_url}")
    if vm_ip:
        print(f"🧩 VM host/ip: {vm_ip}")
        print(f"🛠️  Server endpoint: http://localhost:{server_port}")
        chromium_port = getattr(env, "chromium_port", None)
        if chromium_port:
            print(f"🌐 Chromium CDP port: {chromium_port}")
    if ssh_port:
        print(f"🔐 Guest SSH (if enabled in image): ssh -p {ssh_port} user@{vm_ip}")
    print("⌛ Keeping VM alive. Press Ctrl+C to close it (or press q).")
    logger.info(
        "Setup complete. noVNC=%s vm_ip=%s server_port=%s ssh_port=%s",
        vnc_url,
        vm_ip,
        server_port,
        ssh_port,
    )
    logger.info("Entering keep-alive loop. Ctrl+C or q will close VM.")


def _keep_alive_until_deadline(
    args: argparse.Namespace,
    stop_controller: _StopController,
    logger: logging.Logger,
) -> bool:
    deadline = None
    if args.max_alive_minutes and args.max_alive_minutes > 0:
        deadline = time.time() + args.max_alive_minutes * 60.0
        print(f"⏱️  Auto-close in {args.max_alive_minutes} minutes.")
        logger.info("Auto-close enabled: %.2f minutes.", args.max_alive_minutes)

    while True:
        if stop_controller.stop_requested:
            raise KeyboardInterrupt()
        time.sleep(1)
        if deadline is not None and time.time() >= deadline:
            print("⏱️  Max alive time reached, closing VM.")
            logger.info("Max alive time reached, leaving keep-alive loop.")
            return True


def main() -> int:
    disable_qga_control_plane_for_normal_vm()
    args = _parse_args()
    os.chdir(_REPO_ROOT)
    from logging_helper import setup_logging

    logger: logging.Logger = setup_logging(args.log_level)
    stop_controller = _StopController(logger)
    stop_controller.install_signal_handlers()
    stop_controller.start_stdin_fallback()

    print("🧭 Live progress log: tail -f logs/latest_run.log")
    logger.info("Manual VM launcher started (log_level=%s).", args.log_level)
    _configure_client_password(args, logger)

    loaded_task = _load_task_example(args, logger)
    if loaded_task is None:
        return 1
    task_type, task_id, example_path, example = loaded_task
    _configure_provider_runtime(args, logger)

    artifact_dir, post_setup_path, setup_recording_path = _artifact_paths(
        args, task_type, task_id
    )
    logger.info("Artifacts directory: %s", artifact_dir)
    _print_launch_header(task_type, task_id, example_path, example, artifact_dir)

    env: Optional[DesktopEnv] = None
    auto_closed = False
    interrupted = False
    try:
        print("🖥️  Creating environment and starting VM (may take 1–2 min)...")
        sys.stdout.flush()
        logger.info("Creating DesktopEnv (VM boot + readiness checks)...")
        env = _create_desktop_env(args)
        logger.info("DesktopEnv created successfully.")
        print("📋 Running task setup (config steps, may take 1–3 min)...")
        sys.stdout.flush()
        logger.info("Running env.reset(task_config=...) to execute setup steps...")
        obs = env.reset(task_config=example)
        logger.info("Task setup via env.reset(...) completed.")
        if not isinstance(obs, dict):
            obs = env._get_obs()
            logger.info("Observation fallback used via env._get_obs().")

        _save_post_setup_screenshot(obs, post_setup_path, logger)
        _stop_setup_recording(
            env,
            setup_recording_path,
            save=args.save_setup_recording,
            logger=logger,
        )
        _run_pre_eval_cmd(env, args, logger)
        _run_pre_eval_js(env, args, logger)
        _run_evaluator_if_requested(env, args, logger)
        _run_requested_benchmarks(env, args, artifact_dir, logger)
        _print_ready_summary(env, logger)
        auto_closed = _keep_alive_until_deadline(args, stop_controller, logger)
    except KeyboardInterrupt:
        print("\n🛑 Interrupted by user.")
        logger.info("Interrupted by user; proceeding to VM cleanup.")
        interrupted = True
    except Exception as e:
        print(f"❌ VM launch/setup failed: {e}")
        logger.exception("VM launch/setup failed for task_id=%s", args.task_id)
        return 1
    finally:
        stop_controller.cleanup()
        if env is not None:
            try:
                logger.info("Closing VM...")
                env.close()
                print("🧹 VM closed.")
                logger.info("VM closed cleanly.")
            except Exception as e:
                print(f"⚠️  Failed to close VM cleanly: {e}")
                logger.exception("Failed to close VM cleanly.")

        # When the VM auto-closes (default 10 min) OR user stops via Ctrl+C, also clean up
        # the (large) setup recording so the manual run directory doesn't accumulate
        # videos. Keep post_setup.png — it's small and the only proof setup actually
        # rendered something useful.
        if auto_closed or interrupted:
            try:
                if os.path.isfile(setup_recording_path):
                    os.remove(setup_recording_path)
                    logger.info(
                        "Exit cleanup: deleted artifact %s", setup_recording_path
                    )
            except Exception as e:
                logger.warning(
                    "Exit cleanup: failed to delete %s: %s", setup_recording_path, e
                )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
