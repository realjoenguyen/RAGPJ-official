from __future__ import annotations

import contextlib
import logging
import inspect
import os
import shlex
import socket
import time
from typing import Callable, Any, Optional, Tuple, Union, cast
from typing import List, Dict

import gymnasium as gym
import requests

from desktop_env.controllers.post_setup_delays import (
    GIMP_HEAVY_TASK_IDS,
    HEAVY_TASK_IDS,
)
from desktop_env.controllers.python import PythonController
from desktop_env.controllers.setup import SetupController
from desktop_env.desktop_config import configure_vm_desktop, prewarm_gimp
from desktop_env.qga_policy import qga_allowed_for_current_mode
from desktop_env.evaluation import (
    Getter,
    GetterOrList,
    Metric,
    MetricOrList,
    _format_metric_failure_details,
    _metric_accepts_expected,
    _metric_name,
    _normalize_metric_return,
    _short_repr,
    evaluate_env,
)
from desktop_env.providers import create_vm_manager_and_provider
from desktop_env.providers.base import resolve_task_cpu_cores
from desktop_env.session_paths import (
    _resolve_cache_dir_base,
    _resolve_result_dir_base,
    _sanitize_cache_namespace,
    with_novnc_defaults,
)
from desktop_env.step import (
    _is_app_launch_action,
    step_env,
)

logger = logging.getLogger("desktopenv.env")


MAX_RETRIES = 2  # Maximum retries for environment setup (keep low: NIC reset fixes most hangs fast)


def _settle_initial_gimp_canvas(controller, task_id: str, *, enabled: bool):
    """Quiesce a setup-launched GIMP canvas before exposing the first obs."""
    if not enabled or task_id not in GIMP_HEAVY_TASK_IDS:
        return 0.0, 0

    from desktop_env.controllers.settle import adaptive_settle

    return adaptive_settle(
        controller,
        max_s=5.0,
        hard_cap_s=7.0,
        allow_gimp_checkerboard_recovery=True,
    )


class DesktopEnv(gym.Env):
    """
    DesktopEnv with OpenAI Gym interface. It provides a desktop environment for setting and evaluating desktop automation tasks.
    """

    # Context manager around an in-place VM restart (stop, then start). The
    # batch worker sets it per env to keep the VM counted against the host VM cap.
    restart_hold: Callable[[], Any] = contextlib.nullcontext

    def __init__(
        self,
        provider_name: str = "vmware",
        region: Optional[str] = None,
        path_to_vm: Optional[str] = None,
        snapshot_name: str = "init_state",
        action_space: str = "pyautogui",
        cache_dir: str = "cache",
        cache_namespace: Optional[str] = None,
        result_dir: str = "tmp",
        run_id: Optional[str] = None,
        screen_size: Tuple[int, int] = (
            int(os.environ.get("SCREEN_WIDTH", 1920)),
            int(os.environ.get("SCREEN_HEIGHT", 1080)),
        ),
        headless: bool = False,
        require_a11y_tree: bool = True,
        require_terminal: bool = False,
        os_type: str = "Ubuntu",
        enable_proxy: bool = False,
        client_password: str = "",
        on_launch_accepted: Optional[Callable[..., None]] = None,
        save_init_snapshot: bool = True,
        adaptive_settle_per_step: bool = True,
        adaptive_settle_setup: bool = True,
        adaptive_settle_post_task: bool = True,
    ):
        """
        Args:
            provider_name (str): virtualization provider name, default to "vmware"
            region (str): the region for allocate machines, work for cloud services, default to  "us-west-2"
            path_to_vm (str): path to .vmx file
            snapshot_name (str): snapshot name to revert to, default to "init_state"
            action_space (str): "computer_13" | "pyautogui"
            cache_dir (str): root cache directory for task artifacts
            cache_namespace (Optional[str]): namespace subdirectory under cache_dir.
              If None, uses OSWORLD_CACHE_NAMESPACE when set, otherwise auto-generates
              a per-session namespace to avoid cross-run artifact overwrites.
            result_dir (str): root directory for per-run VM-fetched artifacts.
              Defaults to "tmp". Under this, each run gets its own subdirectory.
            run_id (Optional[str]): identifier for this run. If None, reads
              OSWORLD_RUN_ID env var; if that is unset, auto-generates one.
            screen_size (Tuple[int]): screen size of the VM
            headless (bool): whether to run the VM in headless mode
            require_a11y_tree (bool): whether to require accessibility tree
            require_terminal (bool): whether to require terminal output
            os_type (str): operating system type, default to "Ubuntu"
            enable_proxy (bool): whether to enable proxy support, default to False
        """
        # Initialize VM manager and vitualization provider
        self.region = region
        self.provider_name = provider_name
        self.enable_proxy = enable_proxy  # Store proxy enablement setting
        if client_password == "":
            if self.provider_name == "aws":
                self.client_password = "osworld-public-evaluation"
            else:
                self.client_password = "password"
        else:
            self.client_password = client_password

        self.screen_width = screen_size[0]
        self.screen_height = screen_size[1]

        # Default
        self.server_port = 5000
        self.chromium_port = 9222
        self.vnc_port = 8006
        self.vlc_port = 8080
        self.vnc_url = None

        # Initialize with default (no proxy) provider
        self.current_use_proxy = False
        self.manager, self.provider = create_vm_manager_and_provider(
            provider_name, region or "us-west-2", use_proxy=False
        )

        self.os_type = os_type

        # Track whether environment has been used (step/setup) to optimize snapshot revert
        # docker, aws, gcp, azure are always unused as the emulator starts from a clean state
        # vmware, virtualbox are always used as the emulator starts from a dirty state
        if self.provider_name in {
            "docker",
            "singularity",
            "aws",
            "gcp",
            "azure",
            "aliyun",
            "volcengine",
        }:
            self.is_environment_used = False
        elif self.provider_name in {"vmware", "virtualbox"}:
            self.is_environment_used = True
        else:
            raise ValueError(f"Invalid provider name: {self.provider_name}")

        # Initialize environment variables
        if path_to_vm:
            self.path_to_vm = (
                os.path.abspath(os.path.expandvars(os.path.expanduser(path_to_vm)))
                if provider_name in {"vmware", "virtualbox"}
                else path_to_vm
            )
        else:
            self.path_to_vm = self.manager.get_vm_path(
                os_type=self.os_type,
                region=region or "us-west-2",
                screen_size=(self.screen_width, self.screen_height),
            )

        self.snapshot_name = snapshot_name
        self.cache_dir_base, self.cache_namespace = _resolve_cache_dir_base(
            cache_dir, cache_namespace
        )
        os.makedirs(self.cache_dir_base, exist_ok=True)
        logger.info(
            "Using cache namespace '%s' at %s",
            self.cache_namespace,
            self.cache_dir_base,
        )
        self.result_dir_base, self.run_id = _resolve_result_dir_base(result_dir, run_id)
        os.makedirs(self.result_dir_base, exist_ok=True)
        logger.info("Using run id '%s' at %s", self.run_id, self.result_dir_base)
        # todo: add the logic to get the screen size from the VM
        self.headless = headless
        self.require_a11y_tree = require_a11y_tree
        self.require_terminal = require_terminal
        self.on_launch_accepted = on_launch_accepted
        self.save_init_snapshot = save_init_snapshot
        # Per-step adaptive settle: replaces time.sleep(pause) in env.step() and
        # GT-rollout candidate settle so live and rollout captures stay symmetric.
        self.adaptive_settle_per_step = adaptive_settle_per_step
        # Post-setup adaptive settle: replaces flat sleep after initial setup steps.
        self.adaptive_settle_setup = adaptive_settle_setup
        # Runner-level post-task wait is handled by osworld_runner.post_task.
        self.adaptive_settle_post_task = adaptive_settle_post_task
        # Last task setup sub-timings, populated by reset() for trajectory/monitor use.
        self.last_setup_timing_s: Optional[Dict[str, float]] = None

        # Initialize emulator and controller
        logger.info("Initializing...")
        self._start_emulator()

        # mode: human or machine
        self.instruction = None
        assert action_space in (
            "computer_13",
            "pyautogui",
            "claude_computer_use",
            "autoglm_computer_use",
        )
        self.action_space = action_space  # type: ignore[assignment]  # todo: refactor to ActType; gym.Env.action_space is Space

        # episodic stuffs, like counters, will be updated or reset
        # when calling self.reset()
        self._traj_no: int = -1
        self._step_no: int = 0
        self.action_history: List[Dict[str, Any]] = []

    def _notify_launch_accepted(self) -> None:
        callback = self.on_launch_accepted
        if not callable(callback):
            return
        try:
            inspect.signature(callback).bind(self)
        except TypeError:
            callback()
        except ValueError:
            callback()
        else:
            callback(self)

    def _start_emulator(self):
        path = self.path_to_vm
        if path is None:
            raise ValueError("path_to_vm is not set")
        try:
            # Power on the virtual machine
            self.provider.start_emulator(
                path,
                self.headless,
                self.os_type,
                on_launch_accepted=self._notify_launch_accepted,
            )

            # Get the ip from the virtual machine, and setup the controller
            vm_ip_ports = self.provider.get_ip_address(path).split(":")
            self.vm_ip = vm_ip_ports[0]
            # Get the ports from the virtual machine (for Docker provider only)
            if len(vm_ip_ports) > 1:
                self.server_port = int(vm_ip_ports[1])
                self.chromium_port = int(vm_ip_ports[2])
                self.vnc_port = int(vm_ip_ports[3])
                self.vlc_port = int(vm_ip_ports[4])
                # Optional forwarded guest app port (guest 8000; ScienceBoard).
                self.app_port = int(vm_ip_ports[5]) if len(vm_ip_ports) > 5 else None
            else:
                # Bridged provider (VMware-style real guest IP): app port is
                # directly reachable on its guest-side number.
                self.app_port = 8000
            get_vnc_url = getattr(self.provider, "get_vnc_url", None)
            if callable(get_vnc_url):
                self.vnc_url = get_vnc_url(path)
            else:
                self.vnc_url = (
                    f"http://{self.vm_ip}:{self.vnc_port}/vnc.html"
                    if self.vm_ip
                    else None
                )

            vnc_url_str: str = self.vnc_url if isinstance(self.vnc_url, str) else ""
            if vnc_url_str:
                # Always include defaults so opening /vnc.html directly still starts in Local Scaling.
                pw = self.client_password or None
                self.vnc_url_autoconnect = with_novnc_defaults(vnc_url_str, pw)
            else:
                self.vnc_url_autoconnect = self.vnc_url
            _mon = getattr(self.provider, "monitor_port", None)
            _qmp = getattr(self.provider, "qmp_port", None)
            _ssh = getattr(self.provider, "_remote_vm_host", None)
            self.controller = PythonController(
                vm_ip=self.vm_ip,
                server_port=self.server_port,
                vnc_port=self.vnc_port,
                vm_host=_ssh,
                qemu_monitor_port=_mon,
                qemu_qmp_port=_qmp,
                qemu_monitor_ssh_host=_ssh,
                provider_name=self.provider_name,
            )
            _ssh_port = getattr(self.provider, "ssh_port", None)
            if _ssh_port is not None:
                self.controller._vm_ssh_endpoint = (self.vm_ip, int(_ssh_port))
            # Resolve the actual hostname for SSH tunneling (vm_ip is often
            # "localhost" which is useless for tunneling from a remote Mac).
            _provider = self.provider
            _tunnel_host = (
                getattr(_provider, "_remote_vm_host", None)
                or os.environ.get("SINGULARITY_SSH_HOST")
                or socket.gethostname()
            )
            self.setup_controller = SetupController(
                vm_ip=self.vm_ip,
                server_port=self.server_port,
                chromium_port=self.chromium_port,
                vlc_port=self.vlc_port,
                vnc_port=self.vnc_port,
                cache_dir=self.cache_dir_base,
                client_password=self.client_password,
                screen_width=self.screen_width,
                screen_height=self.screen_height,
                provider_name=self.provider_name,
                vm_tunnel_host=_tunnel_host,
                vm_host=getattr(self.provider, "_remote_vm_host", None),
            )

            self._maybe_expand_root_filesystem()
            self._configure_vm_desktop()
            # If no pre-baked snapshot exists, save one now for fast loadvm resets.
            # (Pre-baked snapshots from bake_init_snapshot.py are preferred.)
            self._maybe_save_init_snapshot()

        except Exception:
            try:
                if self.path_to_vm is not None:
                    self.provider.stop_emulator(self.path_to_vm)
            except Exception as stop_err:
                logger.warning(f"Cleanup after interrupt failed: {stop_err}")
            raise

    def _maybe_save_init_snapshot(self):
        """Save a QEMU snapshot after first boot so loadvm can be used for fast resets.

        Skips if:
          - ENABLE_SNAPSHOTS is not set
          - OSWORLD_SAVE_INIT_STATE is unset or 0
          - save_init_snapshot=False (single-task worker)
          - We already saved it this VM lifetime (_init_snapshot_saved flag)
          - The snapshot already exists in the qcow2 overlay (detected via info snapshots)

        Only runs when ENABLE_SNAPSHOTS=1 and the provider has a monitor port.
        """
        if os.environ.get("ENABLE_SNAPSHOTS", "") not in ("1", "Y", "y"):
            return
        save_init_state = os.environ.get("OSWORLD_SAVE_INIT_STATE", "0")
        if save_init_state.strip().lower() in ("0", "false", "no", "off"):
            logger.info(
                "Skipping init snapshot save (OSWORLD_SAVE_INIT_STATE=%s)",
                save_init_state,
            )
            return
        if not self.save_init_snapshot:
            logger.info(
                "Skipping init snapshot save (save_init_snapshot=False; single-task worker)"
            )
            return
        # Already saved in this env lifetime — skip the ~13s savevm on every reset()
        if getattr(self, "_init_snapshot_saved", False):
            logger.info("Skipping init snapshot save (already saved this VM lifetime)")
            return
        monitor_port = getattr(self.provider, "monitor_port", None)
        if not monitor_port:
            return
        snapshot_name = self.snapshot_name or "init_state"
        try:
            from scripts.python.qemu import make_qemu_snapshot_manager

            ssh_host = getattr(self.provider, "_remote_vm_host", None)
            if ssh_host == "local":
                ssh_host = None
            mgr = make_qemu_snapshot_manager(
                host="localhost",
                monitor_port=monitor_port,
                qmp_port=getattr(self.provider, "qmp_port", None),
                ssh_host=ssh_host or None,
            )
            mgr.connect()
            # Check if the snapshot already exists in the qcow2 (e.g. from a
            # previous env instance on the same overlay). If so, skip savevm.
            try:
                existing = mgr.info_snapshots(timeout=5)
                if snapshot_name in existing:
                    logger.info(
                        "Init snapshot '%s' already exists in qcow2, skipping savevm",
                        snapshot_name,
                    )
                    mgr.close()
                    self._init_snapshot_saved = True
                    return
            except Exception:
                pass  # fall through to savevm
            # Slot gating now happens inside QEMUSnapshotManager.savevm, and
            # is shared with loadvm/delvm (kind="snapshot") so one per-host
            # pool caps total monitor-heavy ops. Double-gating here would
            # make the caller hold one slot while the inner savevm tries to
            # acquire another, halving effective capacity — so we just call
            # savevm directly.
            _t_savevm = time.time()
            mgr.savevm(snapshot_name)
            _savevm_elapsed = time.time() - _t_savevm
            mgr.close()
            self._init_snapshot_saved = True
            logger.info(
                "Saved init snapshot '%s' in %.2fs for fast loadvm resets "
                "(monitor port %s)",
                snapshot_name,
                _savevm_elapsed,
                monitor_port,
            )
        except Exception as e:
            logger.warning(
                "Failed to save init snapshot: %s (loadvm revert will be unavailable)",
                e,
            )

    def _configure_vm_desktop(self):
        """Apply boot-time desktop tweaks for shortcut + STATE1 determinism."""
        return configure_vm_desktop(self)

    def _maybe_expand_root_filesystem(self) -> None:
        """Expand the Linux root partition to the full virtual disk when possible.

        The Ubuntu base image currently boots with a ~29G root partition even when
        the backing disk is larger (for example the default 50G qcow/volume used by
        Singularity and AWS). Large pip installs then run out of space long before
        the disk itself is actually full. For clean-image providers, grow the last
        root partition online so tasks can use the full provisioned capacity.
        """
        if self.provider_name not in {"aws", "docker", "singularity"}:
            return
        if (self.os_type or "").strip().lower() != "ubuntu":
            return
        if os.getenv("OSWORLD_AUTO_EXPAND_ROOT_FS", "1").strip().lower() in {
            "0",
            "false",
            "no",
            "off",
        }:
            logger.info("Skipping root filesystem expansion: disabled by env var.")
            return

        password = shlex.quote(self.client_password or "")
        min_gap_bytes = 1 << 30  # Skip if less than 1 GiB of unallocated space remains.
        cmd = f"""
set -euo pipefail
root_source="$(findmnt -nro SOURCE / || true)"
if [ -z "$root_source" ]; then
  echo "SKIP:no_root_source"
  exit 0
fi

root_device="$(readlink -f "$root_source" || printf '%s' "$root_source")"
if [ ! -b "$root_device" ]; then
  echo "SKIP:not_block_device:$root_device"
  exit 0
fi

if ! command -v lsblk >/dev/null 2>&1 || ! command -v findmnt >/dev/null 2>&1; then
  echo "SKIP:missing_probe_tools"
  exit 0
fi
if ! command -v parted >/dev/null 2>&1 || ! command -v resize2fs >/dev/null 2>&1; then
  echo "SKIP:missing_resize_tools"
  exit 0
fi

root_kname="$(basename "$root_device")"
sys_block="/sys/class/block/$root_kname"
if [ ! -r "$sys_block/partition" ]; then
  echo "SKIP:not_partition_device:$root_device"
  exit 0
fi

parent_kname="$(basename "$(readlink -f "$sys_block/.." || true)")"
part_num="$(tr -d '[:space:]' < "$sys_block/partition")"
if [ -z "$parent_kname" ] || [ -z "$part_num" ]; then
  echo "SKIP:missing_parent_or_part:$root_device:$parent_kname:$part_num"
  exit 0
fi

disk_path="/dev/$parent_kname"
disk_size="$(lsblk -bnro SIZE "$disk_path" | head -n1 | tr -d '[:space:]')"
part_size="$(lsblk -bnro SIZE "$root_device" | head -n1 | tr -d '[:space:]')"
if [ -z "$disk_size" ] || [ -z "$part_size" ]; then
  echo "SKIP:missing_sizes"
  exit 0
fi

gap="$((disk_size - part_size))"
if [ "$gap" -lt {min_gap_bytes} ]; then
  echo "SKIP:no_resize_needed:disk_bytes=$disk_size:part_bytes=$part_size:gap_bytes=$gap"
  exit 0
fi

echo "RESIZE:disk=$disk_path root=$root_device part=$part_num gap_bytes=$gap"
printf '%s\\n' {password} | sudo -S bash -lc '
  set -euo pipefail
  printf "Yes\\n" | parted ---pretend-input-tty "$1" resizepart "$2" 100%
  partprobe "$1" || true
  resize2fs "$3"
' _ "$disk_path" "$part_num" "$root_device"
df -h /
"""
        try:
            response = requests.post(
                f"http://{self.vm_ip}:{self.server_port}/setup/execute",
                json={"command": ["bash", "-lc", cmd], "shell": False},
                timeout=180,
            )
            if response.status_code != 200:
                logger.warning(
                    "Root filesystem expansion request failed with status %d: %s",
                    response.status_code,
                    response.text,
                )
                return
            result = response.json()
            output = (result.get("output") or "").strip()
            error = (result.get("error") or "").strip()
            return_code = result.get("returncode")
            if isinstance(return_code, int) and return_code != 0:
                # SKIP path already decided no-op; a non-zero rc from shell
                # teardown (e.g. `bash -lc` profile) is not actionable.
                level = logging.INFO if output.startswith("SKIP:") else logging.WARNING
                logger.log(
                    level,
                    "Root filesystem expansion returned %s. output=%s error=%s",
                    return_code,
                    output,
                    error,
                )
                return
            if output.startswith("RESIZE:"):
                logger.info("Expanded guest root filesystem successfully. %s", output)
                if error:
                    logger.info("Root filesystem expansion details: %s", error)
            elif output:
                logger.info("Root filesystem expansion skipped. %s", output)
            elif error:
                logger.info(
                    "Root filesystem expansion completed with details: %s", error
                )
        except Exception as e:
            logger.warning("Failed to expand guest root filesystem: %s", e)

    def _revert_to_snapshot(self) -> bool:
        """Revert VM to snapshot. Returns True if VM is still running (loadvm), False if it was stopped."""
        path = self.path_to_vm
        if path is None:
            return False
        # QEMU serves one QMP client at a time: while the controller's lazy
        # diagnostics/screenshot manager stays connected, the revert's own
        # connection never gets a greeting and loadvm times out. The controller
        # reconnects on its next probe.
        self._close_controller_qemu_mgr()
        path_to_vm = self.provider.revert_to_snapshot(path, self.snapshot_name)
        used_loadvm = getattr(self.provider, "_last_revert_was_loadvm", False)
        if path_to_vm and path_to_vm != path:
            # path_to_vm has to be a new path (region passed for AWS-style managers)
            self.manager.delete_vm(path, self.region or "us-west-2")  # type: ignore[arg-type]
            self.manager.add_vm(path_to_vm, self.region or "us-west-2")  # type: ignore[arg-type]
            self.manager.occupy_vm(path_to_vm, os.getpid(), self.region or "us-west-2")  # type: ignore[arg-type]
            self.path_to_vm = path_to_vm
        return used_loadvm

    def _close_controller_qemu_mgr(self) -> None:
        controller = getattr(self, "controller", None)
        mgr = getattr(controller, "_qemu_snapshot_mgr", None)
        if mgr is not None and hasattr(mgr, "close"):
            mgr.close()
            controller._qemu_snapshot_mgr = None

    def _save_state(self, snapshot_name: Optional[str] = None) -> None:
        # Save the current virtual machine state to a certain snapshot name
        if self.path_to_vm is not None:
            self.provider.save_state(
                self.path_to_vm,
                snapshot_name if snapshot_name is not None else self.snapshot_name,
            )

    def close(self) -> None:
        # Best-effort stop any lingering host-side recorder for this VM so we
        # don't leak gst-launch processes or temp files when the env shuts down.
        try:
            from desktop_env.controllers import host_recorder as _hr

            vm_host = getattr(self.provider, "_remote_vm_host", None)
            key = (
                vm_host if vm_host and vm_host != "local" else None,
                int(self.vnc_port),
            )
            rec = _hr._recorders.get(key)
            if rec is not None and rec.is_running():
                rec.stop(dest="", save=False)
        except Exception as _e:
            logger.debug("host recorder cleanup on close() failed: %s", _e)
        try:
            controller = getattr(self, "controller", None)
            self._close_controller_qemu_mgr()
            qga = getattr(controller, "_qga_client", None)
            if qga is not None and hasattr(qga, "close"):
                qga.close()
                controller._qga_client = None
            setup_controller = getattr(self, "setup_controller", None)
            if (
                setup_controller is not None
                and getattr(setup_controller, "_qga_client", None) is qga
            ):
                setup_controller._qga_client = None
        except Exception as _e:
            logger.debug("control-plane cleanup on close() failed: %s", _e)
        # Close (release) the virtual machine
        if self.path_to_vm is not None:
            self.provider.stop_emulator(self.path_to_vm)

    def reset(
        self, task_config: Optional[Dict[str, Any]] = None, seed=None, options=None
    ) -> Dict[str, Any]:
        reset_t0 = time.time()
        setup_timing = {
            "vm_reset_start_s": 0.0,
            "proxy_s": 0.0,
            "task_setup_s": 0.0,
            "initial_obs_s": 0.0,
        }
        self.last_setup_timing_s = None

        def _add_setup_timing(key: str, started_at: float) -> None:
            setup_timing[key] = setup_timing.get(key, 0.0) + max(
                0.0, time.time() - started_at
            )

        # Reset to certain task in OSWorld
        logger.info("Resetting environment...")
        logger.info("Switching task...")
        logger.info("Setting counters...")
        self._traj_no += 1
        self._step_no = 0
        self.action_history.clear()

        setup_succeeded = False
        last_failure_reason = "unknown"
        for attempt in range(MAX_RETRIES):
            # Only revert to snapshot if environment has been used (step/setup)
            # This optimization is especially important for cloud providers like AWS
            # where unnecessary snapshot operations are costly and time-consuming

            if task_config is not None:
                # Only consider task proxy requirement if proxy is enabled at system level
                task_use_proxy = task_config.get("proxy", False) and self.enable_proxy
                if not self.enable_proxy and task_config.get("proxy", False):
                    logger.info(
                        "Task requires proxy but proxy is disabled at system level, ignoring proxy requirement."
                    )

                logger.info(
                    "Task proxy config: task_config.proxy=%s, enable_proxy=%s, effective_use_proxy=%s",
                    task_config.get("proxy", False),
                    self.enable_proxy,
                    task_use_proxy,
                )

                if task_use_proxy != self.current_use_proxy:
                    # keep because get_info_from_website depend on this
                    self.current_use_proxy = task_use_proxy

            # Debug mode: when using a pinned AWS instance, do not revert to snapshot between tasks
            # (snapshot revert on AWS terminates + launches a new instance from AMI).
            osworld_debug_mode = os.getenv("OSWORLD_DEBUG_MODE", "0") == "1"
            pinned_instance_id = os.getenv("AWS_PINNED_INSTANCE_ID")
            use_pinned_aws = (
                osworld_debug_mode
                and self.provider_name == "aws"
                and pinned_instance_id
                and self.path_to_vm == pinned_instance_id
            )

            # Per-app CPU core override: if the task needs different cores
            # than what's currently set, update and force a full VM restart.
            _force_restart = False
            if task_config is not None and hasattr(self.provider, "environment"):
                _snapshot = task_config.get("snapshot", "")
                _app_category = task_config.get("_app_category", "")
                _default_cores = os.environ.get("CPU_CORES", "2")
                _wanted_cores = resolve_task_cpu_cores(task_config, _default_cores)
                _current_cores = self.provider.environment.get(
                    "CPU_CORES", _default_cores
                )
                if _wanted_cores != _current_cores:
                    logger.info(
                        "CPU_CORES change: %s -> %s (snapshot=%s, category=%s); forcing full VM restart.",
                        _current_cores,
                        _wanted_cores,
                        _snapshot,
                        _app_category,
                    )
                    self.provider.environment["CPU_CORES"] = _wanted_cores
                    _force_restart = True

            _vm_reset_t0 = time.time()
            try:
                if _force_restart and not use_pinned_aws:
                    logger.info("CPU core count changed; restarting emulator...")
                    with self.restart_hold():
                        self.provider.stop_emulator(self.path_to_vm)
                        logger.info("Starting emulator...")
                        self._start_emulator()
                    logger.info("Emulator started.")
                    self.is_environment_used = False
                elif self.is_environment_used and not use_pinned_aws:
                    logger.info(
                        "Environment has been used, reverting to snapshot {}...".format(
                            self.snapshot_name
                        )
                    )
                    with self.restart_hold():
                        vm_still_alive = self._revert_to_snapshot()
                        if not vm_still_alive:
                            logger.info("Starting emulator...")
                            self._start_emulator()
                            logger.info("Emulator started.")
                    if vm_still_alive:
                        logger.info(
                            "Fast revert via loadvm succeeded (VM still running)."
                        )
                    # Reset the usage flag after reverting
                    self.is_environment_used = False
                elif self.is_environment_used and use_pinned_aws:
                    logger.info(
                        "Debug (pinned) AWS instance: skipping snapshot revert; reusing existing instance for next task."
                    )
                    # Keep using the same instance; mark as clean for this reset cycle.
                    self.is_environment_used = False
                else:
                    logger.info(
                        "Environment is clean, skipping snapshot revert (provider: {}).".format(
                            self.provider_name
                        )
                    )
                if task_config is not None and "gimp" in (
                    task_config.get("related_apps") or []
                ):
                    prewarm_gimp(self)
            finally:
                _add_setup_timing("vm_reset_start_s", _vm_reset_t0)

            if task_config is not None:
                self._set_task_info(task_config)
                self.setup_controller.task_id = task_config.get("id", "unknown")
                self.setup_controller.reset_cache_dir(self.cache_dir)
                if task_config.get("proxy", False) and self.enable_proxy:
                    # If using proxy and proxy is enabled, set up the proxy configuration
                    _proxy_t0 = time.time()
                    try:
                        self.setup_controller._proxy_setup(self.client_password)
                    except Exception as proxy_err:
                        _add_setup_timing("proxy_s", _proxy_t0)
                        last_failure_reason = f"proxy_setup: {proxy_err}"
                        logger.error(
                            "Proxy setup failed (attempt %d/%d): %s",
                            attempt + 1,
                            MAX_RETRIES,
                            proxy_err,
                        )
                        time.sleep(5)
                        continue
                    _add_setup_timing("proxy_s", _proxy_t0)
                else:
                    # Ensure stale proxy processes/policies are removed for non-proxy tasks.
                    _proxy_t0 = time.time()
                    self.setup_controller._proxy_teardown(self.client_password)
                    _add_setup_timing("proxy_s", _proxy_t0)
                logger.info("Setting up environment...")
                _task_id = task_config.get("id", "")
                _use_adaptive = (
                    getattr(self, "adaptive_settle_setup", True)
                    and _task_id not in HEAVY_TASK_IDS
                )
                _task_setup_t0 = time.time()
                try:
                    success = self.setup_controller.setup(
                        self.config,
                        task_config.get("proxy", False) and self.enable_proxy,
                        adaptive_settle_pre_sleep=10.0 if _use_adaptive else None,
                    )
                finally:
                    _add_setup_timing("task_setup_s", _task_setup_t0)
                if success:
                    setup_succeeded = True
                    # Mark environment as used when setup is successfully executed
                    if (
                        self.config
                    ):  # Only mark as used if there were actual setup operations
                        self.is_environment_used = True
                    break
                else:
                    last_failure_reason = "environment_setup: VM server not reachable"
                    logger.error(
                        "Environment setup failed, retrying (%d/%d)...",
                        attempt + 1,
                        MAX_RETRIES,
                    )
                    time.sleep(5)
            else:
                break

        if task_config is not None and not setup_succeeded:
            if last_failure_reason.startswith("proxy_setup"):
                msg = (
                    f"Proxy setup failed after {MAX_RETRIES} retries. "
                    f"Last error: {last_failure_reason}. "
                    "Check: (1) upstream proxy credentials/host are valid, "
                    "(2) proxy provider is reachable from VM, "
                    "(3) tinyproxy configuration is correct."
                )
            else:
                msg = (
                    f"VM unreachable after {MAX_RETRIES} setup retries. "
                    "OSWorld server on the VM (port 5000) did not become reachable. "
                    "Check: (1) VM is running, (2) security group allows port 5000 from this host, "
                    "(3) OSWorld server starts on boot, (4) SETUP_CONNECT_INITIAL_DELAY if the server is slow to start."
                )
            # Flight recorder: SSH into guest and capture Flask thread stacks for diagnosis.
            _vm_ip = getattr(self, "vm_ip", None)
            _ssh_port = getattr(self.provider, "ssh_port", None)
            _qga_hot_path = os.environ.get(
                "OSWORLD_QGA_HOT_PATH", "0"
            ).strip().lower() in {"1", "true", "yes", "on", "y"} or os.environ.get(
                "OSWORLD_QGA_STRICT", "0"
            ).strip().lower() in {"1", "true", "yes", "on", "y"}
            _guest_ssh_diag_enabled = os.environ.get(
                "GUEST_SSH_DIAG_IN_QGA_HOT_PATH", "0"
            ).strip().lower() in {"1", "true", "yes", "on", "y"}
            _skip_guest_ssh_diag = (
                qga_allowed_for_current_mode()
                and _qga_hot_path
                and not _guest_ssh_diag_enabled
            )
            if (
                _vm_ip
                and _ssh_port
                and not _skip_guest_ssh_diag
                and not last_failure_reason.startswith("proxy_setup")
            ):
                import shutil
                import subprocess as _sp

                if shutil.which("sshpass"):
                    _diag_script = r"""set +e
PIDS=$(pgrep -f '^/usr/bin/python /home/user/server/main\.py$' 2>/dev/null | tr '\n' ' ')
echo "=FLASK_PIDS= $PIDS"
uptime
echo "=SS_LISTEN="; ss -tlnp 2>/dev/null | head -10
echo "=SS_ESTAB="; ss -tanp 2>/dev/null | grep -E '(5000|ESTAB|LISTEN)' | head -15
SRV=$(echo "$PIDS" | awk '{print $NF}')
if [ -n "$SRV" ]; then
  echo "=PID_WCHAN_${SRV}= $(cat /proc/${SRV}/wchan 2>/dev/null)"
  echo password | sudo -S cat /proc/${SRV}/stack 2>/dev/null | head -20
  for T in /proc/${SRV}/task/*; do
    TID=$(basename $T); WCHAN=$(cat $T/wchan 2>/dev/null)
    echo "--tid=$TID wchan=$WCHAN--"
    echo password | sudo -S cat $T/stack 2>/dev/null | head -8
  done
fi
echo "=DMESG_TAIL="; echo password | sudo -S dmesg 2>/dev/null | tail -5"""
                    try:
                        _r = _sp.run(
                            [
                                "sshpass",
                                "-p",
                                "password",
                                "ssh",
                                "-p",
                                str(_ssh_port),
                                "-o",
                                "StrictHostKeyChecking=no",
                                "-o",
                                "ConnectTimeout=10",
                                "-o",
                                "BatchMode=no",
                                f"user@{_vm_ip}",
                                "bash",
                                "-c",
                                _diag_script,
                            ],
                            capture_output=True,
                            text=True,
                            timeout=35,
                        )
                        logger.info(
                            "Guest Flask stack (setup-failed vm=%s port=%s):\n%s",
                            _vm_ip,
                            _ssh_port,
                            (_r.stdout or "")[:3000],
                        )
                    except Exception as _diag_err:
                        logger.debug("Guest Flask stack capture failed: %s", _diag_err)
                else:
                    logger.info(
                        "Guest Flask stack: sshpass not installed, skipping diagnostic"
                    )
            logger.error(msg)
            raise RuntimeError(msg)

        logger.info("Environment setup complete.")

        _initial_gimp_settle_t0 = time.time()
        _task_id = task_config.get("id", "") if task_config is not None else ""
        _initial_gimp_enabled = (
            getattr(self, "adaptive_settle_setup", True)
            and _task_id in GIMP_HEAVY_TASK_IDS
        )
        if _initial_gimp_enabled:
            _initial_gimp_elapsed_s, _initial_gimp_checks = _settle_initial_gimp_canvas(
                self.controller,
                _task_id,
                enabled=True,
            )
        else:
            _initial_gimp_elapsed_s, _initial_gimp_checks = 0.0, 0
        if _initial_gimp_checks:
            logger.info(
                "Initial GIMP canvas settle: elapsed=%.2fs checks=%d",
                _initial_gimp_elapsed_s,
                _initial_gimp_checks,
            )
        _add_setup_timing("initial_gimp_canvas_settle_s", _initial_gimp_settle_t0)

        _obs_t0 = time.time()
        observation = self._get_obs()
        _add_setup_timing("initial_obs_s", _obs_t0)
        env_reset_total = max(0.0, time.time() - reset_t0)
        setup_timing["env_reset_total_s"] = env_reset_total
        accounted = sum(
            float(setup_timing.get(k, 0.0) or 0.0)
            for k in (
                "vm_reset_start_s",
                "proxy_s",
                "task_setup_s",
                "initial_gimp_canvas_settle_s",
                "initial_obs_s",
            )
        )
        setup_timing["env_reset_other_s"] = max(0.0, env_reset_total - accounted)
        self.last_setup_timing_s = {
            key: round(float(value), 3) for key, value in setup_timing.items()
        }
        return observation

    def _build_browser_loading_check(self):
        """Return a ``NetworkIdleTracker`` usable as ``adaptive_settle``'s
        ``loading_check``, or None if CDP isn't configured (skips the
        extended path).

        The tracker tracks in-flight ``Network.*`` requests via a
        persistent CDP WebSocket — catches SPA fetches (Chrome Web Store,
        GitHub Turbo, Google autocomplete) and brief loading windows that
        one-shot ``readyState`` polling misses. ``adaptive_settle`` closes
        the tracker in its finally block.

        Shared with the rollout candidate settle (``gt_rollout.execute``)
        so live and rollout captures converge on a truly network-idle
        state — prevents STATE1 mismatches caused by one path exiting
        on transient dhash stability while the other still has pending
        requests.
        """
        vm_ip = getattr(self, "vm_ip", None)
        port = getattr(self, "chromium_port", None)
        if not vm_ip or not port:
            return None
        from desktop_env.controllers.browser_loading import NetworkIdleTracker

        return NetworkIdleTracker(vm_ip, port, self.controller.get_active_window_name)

    def _prime_browser_loading_check(self):
        """Open the browser loading tracker before dispatching an action.

        Some Chrome navigations start before the post-action settle can attach
        to CDP. Priming lets the tracker see ``requestWillBeSent`` /
        ``frameStartedLoading`` events from the click or keypress itself.
        """
        loading_check = self._build_browser_loading_check()
        if loading_check is None:
            return None
        try:
            loading_check()
        except Exception:
            close = getattr(loading_check, "close", None)
            if callable(close):
                close()
            return None
        if getattr(loading_check, "_open_failed", False):
            close = getattr(loading_check, "close", None)
            if callable(close):
                close()
            return None
        return loading_check

    def _get_obs(self):
        # We provide screenshot, accessibility_tree (optional), terminal (optional), and instruction.
        # can be customized and scaled
        return {
            "screenshot": self.controller.get_screenshot(),
            "accessibility_tree": self.controller.get_accessibility_tree()
            if self.require_a11y_tree
            else None,
            "terminal": self.controller.get_terminal_output()
            if self.require_terminal
            else None,
            "instruction": self.instruction,
        }

    @property
    def vm_platform(self):
        return self.controller.get_vm_platform()

    @property
    def vm_screen_size(self):
        return self.controller.get_vm_screen_size()

    def _set_task_info(self, task_config: Dict[str, Any]):
        """Set task info (proxy logic is handled in reset method)"""
        self.task_id: str = task_config["id"]
        self.cache_dir: str = os.path.abspath(
            os.path.join(self.cache_dir_base, self.task_id)
        )
        os.makedirs(self.cache_dir, exist_ok=True)
        self.result_dir: str = os.path.abspath(
            os.path.join(self.result_dir_base, self.task_id)
        )
        os.makedirs(self.result_dir, exist_ok=True)
        self.instruction = task_config["instruction"]
        self.config = task_config["config"] if "config" in task_config else []

        self._set_evaluator_info(task_config)

    def _set_evaluator_info(self, task_config: Dict[str, Any]):
        """Set evaluator information from task config"""
        # evaluator dict
        # func -> metric function string, or list of metric function strings
        # conj -> conjunction of multiple metrics if func is a list with length > 1, "and"/"or"
        # result -> result getter config, or list of result getter configs
        # expected (optional) -> expected getter config, or list of expected getter configs
        # options (optional) -> metric options, or list of metric options
        # if func is a str list, then result, expected (if exists), options (if exists) should also be lists of the same length
        # even if one of the metrics does not need expected or options field, it should be included in the list with None
        self.evaluator = task_config["evaluator"]
        self._evaluator_functions_resolved = False
        self.metric = cast(MetricOrList, [])
        self.result_getter = cast(GetterOrList, None)
        self.expected_getter = cast(GetterOrList, None)

        func_count = (
            len(self.evaluator["func"])
            if isinstance(self.evaluator["func"], list)
            else 1
        )
        self.metric_conj: str = self.evaluator.get(
            "conj", "and"
        )  # take conjunction of multiple metrics
        self.metric_options: Union[List[Dict[str, Any]], Dict[str, Any]] = (
            [opt if opt else {} for opt in self.evaluator["options"]]
            if isinstance(self.evaluator.get("options", {}), list)
            else self.evaluator["options"]
            if "options" in self.evaluator
            else [{}] * func_count
            if isinstance(self.evaluator["func"], list)
            else {}
        )

        if isinstance(self.evaluator["func"], list):
            result_count = (
                len(self.evaluator["result"])
                if "result" in self.evaluator
                and len(self.evaluator["result"]) > 0
                and isinstance(self.evaluator["result"], list)
                else func_count
                if "result" not in self.evaluator or len(self.evaluator["result"]) == 0
                else 1
            )
            expected_count = (
                len(self.evaluator["expected"])
                if "expected" in self.evaluator
                and len(self.evaluator["expected"]) > 0
                and isinstance(self.evaluator["expected"], list)
                else func_count
                if "expected" not in self.evaluator
                or len(self.evaluator["expected"]) == 0
                else 1
            )
            options_count = (
                len(self.metric_options) if isinstance(self.metric_options, list) else 1
            )
            assert func_count == result_count == expected_count == options_count

    def _resolve_evaluator_functions(self) -> None:
        if getattr(self, "_evaluator_functions_resolved", False):
            return

        from desktop_env.evaluators import getters, metrics

        self.metric = (
            [getattr(metrics, func) for func in self.evaluator["func"]]
            if isinstance(self.evaluator["func"], list)
            else getattr(metrics, self.evaluator["func"])
        )
        if "result" in self.evaluator and len(self.evaluator["result"]) > 0:
            self.result_getter = (
                [
                    getattr(getters, "get_{:}".format(res["type"]))
                    for res in self.evaluator["result"]
                ]
                if isinstance(self.evaluator["result"], list)
                else getattr(
                    getters, "get_{:}".format(self.evaluator["result"]["type"])
                )
            )
        else:
            self.result_getter = cast(
                GetterOrList,
                [None] * len(cast(List[Metric], self.metric))
                if isinstance(self.metric, list)
                else None,
            )

        if "expected" in self.evaluator and len(self.evaluator["expected"]) > 0:
            self.expected_getter = (
                [
                    getattr(getters, "get_{:}".format(exp["type"])) if exp else None
                    for exp in self.evaluator["expected"]
                ]
                if isinstance(self.evaluator["expected"], list)
                else getattr(
                    getters, "get_{:}".format(self.evaluator["expected"]["type"])
                )
            )
        else:
            self.expected_getter = cast(
                GetterOrList,
                [None] * len(cast(List[Metric], self.metric))
                if isinstance(self.metric, list)
                else None,
            )
        self._evaluator_functions_resolved = True

    def step(self, action, pause=2):
        return step_env(self, action, pause=pause)

    def evaluate(self):
        return evaluate_env(self)

    def render(self, mode="rgb_array"):
        if mode == "rgb_array":
            return self.controller.get_screenshot()
        else:
            raise ValueError("Unsupported render mode: {}".format(mode))
