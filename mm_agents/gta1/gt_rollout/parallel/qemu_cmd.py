"""QEMU command-line extraction and rewriting for parallel rollout VMs."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from typing import List, Optional, Tuple

from .shared import env_flag, parallel_qga_requested, parallel_qga_strict


logger = logging.getLogger("desktopenv.agent")


def _rollout_artifact_token(self) -> str:
    """Return a globally unique token for this manager's host artifacts."""
    token = getattr(self, "_rollout_artifact_token_value", None)
    if not token:
        token = f"{os.getpid()}_{uuid.uuid4().hex}"
        self._rollout_artifact_token_value = token
    return token


def _extract_qemu_cmdline(self) -> List[str]:
    """Get the running main VM's QEMU command line from /proc/PID/cmdline."""
    monitor_port = int(self.main_monitor_port)
    script = (
        f"port={monitor_port}; "
        'pid=$(ss -H -tlnp 2>/dev/null | awk -v needle=":$port" '
        "'index($0, needle) { print; exit }' | "
        r"sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p'); "
        'if [ -z "$pid" ]; then '
        'for candidate in $(pgrep -u "$(id -u)" -f qemu-system 2>/dev/null || true); do '
        'cmd=$(tr "\\0" " " < /proc/$candidate/cmdline 2>/dev/null || true); '
        'case "$cmd" in *":$port"*|*"=$port"*) pid=$candidate; break;; esac; '
        "done; "
        "fi; "
        'if [ -z "$pid" ]; then '
        f'echo "no qemu pid for monitor port {monitor_port}" >&2; exit 3; '
        "fi; "
        'tr "\\0" "\\n" < /proc/$pid/cmdline'
    )
    output = self._run_on_host(script)
    args = [a for a in output.strip().split("\n") if a]
    if len(args) < 3:
        raise RuntimeError(
            f"Could not extract QEMU cmdline for monitor port "
            f"{self.main_monitor_port} (got {len(args)} args)"
        )
    logger.info(
        "Parallel rollout: extracted QEMU cmdline (%d args) from main VM",
        len(args),
    )
    return args


def _identify_disk_files(self, args: List[str]) -> Tuple[str, str, List[str]]:
    """Find the main disk and pflash paths from the QEMU command line.

    Returns (disk_arg, disk_path, [pflash_paths]).
    disk_arg is the QEMU flag used for the main disk (e.g. "-hda" or "-drive").
    Paths are container-internal.
    """
    disk_arg = None
    disk_path = None
    pflash_paths: List[str] = []

    i = 0
    while i < len(args):
        arg = args[i]

        # -hda <path> (shorthand for main disk)
        if arg in ("-hda", "-hdb", "-hdc", "-hdd") and i + 1 < len(args):
            disk_arg = arg
            disk_path = args[i + 1]
            i += 2
            continue

        # -drive file=...,format=qcow2,...
        if arg == "-drive" and i + 1 < len(args):
            val = args[i + 1]
            m = re.search(r"file=([^,]+)", val)
            if m:
                path = m.group(1)
                if "pflash" not in val.lower() and (
                    "data.img" in path or "boot" in path or "if=virtio" in val
                ):
                    if disk_path is None:
                        disk_arg = "-drive"
                        disk_path = path
                elif "pflash" in val.lower():
                    pflash_paths.append(path)
            i += 2
            continue

        # -pflash <path>
        if arg == "-pflash" and i + 1 < len(args):
            pflash_paths.append(args[i + 1])
            i += 2
            continue

        i += 1

    if not disk_path:
        raise RuntimeError("Could not find main disk in QEMU cmdline")
    return disk_arg, disk_path, pflash_paths


def _container_to_host(self, container_path: str) -> str:
    """Translate container-internal path to host filesystem path.

    /storage/X  -> {storage_base}/X
    /boot.qcow2 -> {overlay_dir}/upper/boot.qcow2
    Other paths -> returned as-is (may be inside the SIF).
    """
    if container_path.startswith("/storage/"):
        return os.path.join(self.storage_base, container_path[len("/storage/") :])
    if container_path.startswith("/boot."):
        # The Singularity overlay upper dir contains /boot.qcow2
        return os.path.join(
            self.overlay_dir,
            "upper",
            container_path.lstrip("/"),
        )
    return container_path


def _get_main_disk_host_path(self) -> str:
    """Return the host filesystem path of the main VM's boot disk."""
    if self._disk_path:
        return self._container_to_host(self._disk_path)
    raise RuntimeError("Main disk path not identified yet (call rollout first)")


def _cold_overlay_dir(self) -> str:
    configured_base = os.environ.get("GT_ROLLOUT_COLD_OVERLAY_BASE")
    if not configured_base:
        root = os.path.join(self.storage_base, "gt_rollout_overlays")
    else:
        leaf = os.path.basename(self.storage_base.rstrip("/")) or "storage"
        safe_leaf = re.sub(r"[^A-Za-z0-9_.-]+", "_", leaf)
        digest = hashlib.md5(self.storage_base.encode("utf-8")).hexdigest()[:8]
        root = os.path.join(configured_base, f"{safe_leaf}-{digest}")
    return os.path.join(root, f"pool_{_rollout_artifact_token(self)}")


def _env_flag(name: str, default: bool = False) -> bool:
    return env_flag(name, default)


def _parallel_qga_requested(self) -> bool:
    return parallel_qga_requested()


def _parallel_qga_strict(self) -> bool:
    return parallel_qga_strict()


def _is_qga_chardev(value: str) -> bool:
    return "id=qga0" in value


def _is_qga_device(value: str) -> bool:
    return (
        "qga-serial0" in value
        or "chardev=qga0" in value
        or "org.qemu.guest_agent.0" in value
    )


def _has_qga_chardev(cls, args: List[str]) -> bool:
    for i, arg in enumerate(args[:-1]):
        if arg == "-chardev" and cls._is_qga_chardev(args[i + 1]):
            return True
    return False


def _rewrite_qga_chardev_port(value: str, qga_port: int) -> str:
    if "port=" in value:
        return re.sub(r"port=\d+", f"port={int(qga_port)}", value)
    return f"{value},port={int(qga_port)}"


def _blockdev_node_name(value: str) -> Optional[str]:
    match = re.search(r"(?:^|,)node-name=([^,]+)", value)
    return match.group(1) if match else None


def _with_qemu_option(value: str, name: str, option_value: str) -> str:
    if re.search(rf"(?:^|,){re.escape(name)}=", value):
        return value
    return f"{value},{name}={option_value}"


def _build_rollout_cmd(
    self,
    base_args: List[str],
    overlay_disk: str,
    overlay_pflash: List[str],
    server_port: int,
    monitor_port: int,
    qga_port: Optional[int] = None,
    qmp_port: Optional[int] = None,
    vmstate_path: Optional[str] = None,
) -> List[str]:
    """Build a modified QEMU command for one rollout VM.

    Replaces disk/pflash with overlays, monitor/network ports, display.
    Adds -loadvm to restore snapshot on startup.
    All container-internal paths are translated to host paths.
    """
    new_args: List[str] = []
    i = 0
    pflash_idx = 0
    external_vmstate = bool(qmp_port and self._external_vmstate_device(base_args))
    vmstate_device = self._configured_vmstate_device() if external_vmstate else None

    while i < len(base_args):
        arg = base_args[i]

        # Skip -daemonize
        if arg == "-daemonize":
            i += 1
            continue

        # Replace -serial mon:stdio with -serial mon:null.
        # We need to keep the serial *device* present (for loadvm matching)
        # but redirect it to /dev/null so QEMU doesn't read stdin.
        if arg == "-serial" and i + 1 < len(base_args):
            val = base_args[i + 1]
            if "stdio" in val:
                val = val.replace("stdio", "null")
            new_args.extend(["-serial", val])
            i += 2
            continue

        # Replace -hda/-hdb/... with the reflink copy.
        # file.locking=off propagates to the backing chain (/System.qcow2),
        # preventing lock conflicts when the backing file is read-only.
        if arg in ("-hda", "-hdb", "-hdc", "-hdd") and i + 1 < len(base_args):
            idx_map = {"-hda": 0, "-hdb": 1, "-hdc": 2, "-hdd": 3}
            drive_idx = idx_map.get(arg, 0)
            if base_args[i + 1] == self._disk_path:
                new_args.extend(
                    [
                        "-drive",
                        f"file.locking=off,file={overlay_disk},format=qcow2,"
                        f"if=ide,index={drive_idx}",
                    ]
                )
            else:
                host_path = self._container_to_host(base_args[i + 1])
                new_args.extend(
                    [
                        "-drive",
                        f"file.locking=off,file={host_path},format=qcow2,"
                        f"if=ide,index={drive_idx}",
                    ]
                )
            i += 2
            continue

        # Replace -monitor
        if arg == "-monitor" and i + 1 < len(base_args):
            new_args.extend(
                [
                    "-monitor",
                    f"telnet:localhost:{monitor_port},server,nowait",
                ]
            )
            i += 2
            continue

        # Rewrite QGA chardev to a per-rollout-VM port, or strip QGA
        # entirely. Reusing the main VM's fixed QGA port makes cloned VMs
        # race on one listener.
        if arg == "-chardev" and i + 1 < len(base_args):
            val = base_args[i + 1]
            if self._is_qga_chardev(val):
                if qga_port is not None:
                    new_args.extend(
                        [
                            "-chardev",
                            self._rewrite_qga_chardev_port(val, qga_port),
                        ]
                    )
                i += 2
                continue

        # Rollout VMs currently use their per-VM HMP monitor only. The main
        # VM may expose QMP for opt-in snapshot jobs; copying that fixed
        # QMP port into every cloned rollout VM would make the QEMU launches
        # race on one listener port.
        if arg == "-qmp" and i + 1 < len(base_args):
            i += 2
            continue

        if arg == "-device" and i + 1 < len(base_args):
            val = base_args[i + 1]
            if self._is_qga_device(val) and qga_port is None:
                i += 2
                continue
            new_args.extend(["-device", val])
            i += 2
            continue

        if arg == "-blockdev" and i + 1 < len(base_args):
            val = base_args[i + 1]
            new_val = re.sub(
                r"filename=([^,]+)",
                lambda m2: f"filename={self._container_to_host(m2.group(1))}",
                val,
            )
            if (
                external_vmstate
                and vmstate_device
                and f"node-name={vmstate_device}-file" in new_val
            ):
                if vmstate_path:
                    new_val = re.sub(
                        r"filename=([^,]+)",
                        f"filename={vmstate_path}",
                        new_val,
                    )
            node_name = _blockdev_node_name(new_val)
            if (
                external_vmstate
                and vmstate_device
                and node_name in {vmstate_device, f"{vmstate_device}-file"}
            ):
                if vmstate_path:
                    new_args.extend(["-blockdev", new_val])
                i += 2
                continue
            new_args.extend(["-blockdev", new_val])
            i += 2
            continue

        # Replace -drive
        if arg == "-drive" and i + 1 < len(base_args):
            val = base_args[i + 1]
            m = re.search(r"file=([^,]+)", val)
            if m:
                orig_file = m.group(1)
                # Main data disk - swap to overlay and add file.locking=off
                if orig_file == self._disk_path:
                    new_val = re.sub(r"file=[^,]+", f"file={overlay_disk}", val)
                    if "locking" not in new_val:
                        new_val = "file.locking=off," + new_val
                    new_args.extend(["-drive", new_val])
                    i += 2
                    continue
                # Pflash drive - swap to overlay and add file.locking=off
                if orig_file in self._pflash_paths:
                    if pflash_idx < len(overlay_pflash):
                        new_val = re.sub(
                            r"file=[^,]+",
                            f"file={overlay_pflash[pflash_idx]}",
                            val,
                        )
                        pflash_idx += 1
                    else:
                        new_val = re.sub(
                            r"file=[^,]+",
                            f"file={self._container_to_host(orig_file)}",
                            val,
                        )
                    if "locking" not in new_val:
                        new_val = "file.locking=off," + new_val
                    new_args.extend(["-drive", new_val])
                    i += 2
                    continue
                # Other drives - translate paths, add file.locking=off
                host_val = re.sub(
                    r"file=([^,]+)",
                    lambda m2: f"file={self._container_to_host(m2.group(1))}",
                    val,
                )
                if "locking" not in host_val:
                    host_val = "file.locking=off," + host_val
                if (
                    external_vmstate
                    and vmstate_device
                    and f"node-name={vmstate_device}" in host_val
                ):
                    if vmstate_path:
                        host_val = re.sub(
                            r"file=[^,]+",
                            f"file={vmstate_path}",
                            host_val,
                        )
                        new_args.extend(["-drive", host_val])
                    i += 2
                    continue
                new_args.extend(["-drive", host_val])
            else:
                new_args.extend(["-drive", val])
            i += 2
            continue

        # Replace -pflash with the reflink copy (standalone qcow2, no backing).
        if arg == "-pflash" and i + 1 < len(base_args):
            if pflash_idx < len(overlay_pflash):
                pf_file = overlay_pflash[pflash_idx]
                pflash_idx += 1
            else:
                pf_file = self._container_to_host(base_args[i + 1])
            new_args.extend(["-pflash", pf_file])
            i += 2
            continue

        # Replace -netdev (only forward server port 5000)
        if arg == "-netdev" and i + 1 < len(base_args):
            val = base_args[i + 1]
            guest_http_addr = ""
            parts = []
            for part in val.split(","):
                if not part.startswith("hostfwd="):
                    parts.append(part)
                    continue
                spec = part[len("hostfwd=") :]
                m = re.match(
                    r"tcp:[^:]*:\d+-([^:]*):5000$",
                    spec,
                )
                if m:
                    guest_http_addr = m.group(1)
            guest_http_target = (
                f"{guest_http_addr}:5000" if guest_http_addr else ":5000"
            )
            parts.append(f"hostfwd=tcp::{server_port}-{guest_http_target}")
            new_args.extend(["-netdev", ",".join(parts)])
            i += 2
            continue

        # Replace display with none (no VNC needed)
        if arg == "-display" and i + 1 < len(base_args):
            new_args.extend(["-display", "none"])
            i += 2
            continue

        # Keep everything else (translate container paths)
        translated = self._container_to_host(arg)
        new_args.append(translated)
        i += 1

    if external_vmstate:
        if "-S" not in new_args:
            new_args.append("-S")
        new_args.extend(["-qmp", f"tcp:localhost:{qmp_port},server,nowait"])
    else:
        # Add -loadvm to restore from snapshot on boot. This only works when
        # vmstate is stored in the disk's internal snapshot.
        new_args.extend(["-loadvm", self.snapshot_name])

    return new_args


def _collect_bind_paths(self, cmd_args: List[str]) -> List[str]:
    """Collect unique directories/files that need to be bind-mounted.

    Returns a list of apptainer --bind specs (plain dirs or src:dest[:opts]).
    """
    dirs: set[str] = set()
    for arg in cmd_args:
        if arg.startswith("/") and not arg.startswith("/dev/"):
            d = os.path.dirname(arg) if "." in os.path.basename(arg) else arg
            if d and d != "/":
                dirs.add(d)
    # Always include overlay dir and storage
    if self._overlay_dir:
        dirs.add(self._overlay_dir)
    dirs.add(self.storage_base)
    # Include the overlay/upper dir for boot.qcow2
    upper_dir = os.path.join(self.overlay_dir, "upper")
    dirs.add(upper_dir)
    result = sorted(dirs)
    # boot.qcow2's backing chain requires /System.qcow2 inside the container
    if self.vm_image_path:
        result.append(f"{self.vm_image_path}:/System.qcow2:ro")
    return result
