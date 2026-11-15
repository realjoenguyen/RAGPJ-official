#!/usr/bin/env python3
"""
One-time preprocessing: boot a Singularity VM, wait for it to be ready,
savevm "init_state", then copy the snapshot files to a persistent location.

Future VM boots can use -loadvm init_state to skip the ~50s cold boot.
By default, the VM also launches GIMP once before savevm so the snapshot
captures both persistent first-run caches and warm RAM page cache.

Usage:
  python scripts/python/bake_init_snapshot.py --singularity_server vmhost1
  python scripts/python/bake_init_snapshot.py --singularity_server local
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
import time

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_SCRIPT_DIR))
sys.path.insert(0, _REPO_ROOT)
sys.path.insert(0, _SCRIPT_DIR)

try:
    from dotenv import load_dotenv

    _DOTENV = os.path.join(_REPO_ROOT, ".env")
    if os.path.isfile(_DOTENV):
        load_dotenv(_DOTENV)
except Exception:
    pass

SNAPSHOT_NAME = "init_state"
# Persistent location for baked snapshot files
SNAPSHOT_DIR = os.path.join(_REPO_ROOT, "docker_vm_data", "init_snapshot")


def _apply_singularity_server(server: str) -> None:
    if server == "local":
        os.environ["SINGULARITY_SSH_VM_HOST"] = "local"
        os.environ["SINGULARITY_SSH_HOST"] = ""
        os.environ["SINGULARITY_REMOTE_HOST"] = "localhost"
    elif server == "vmhost1":
        os.environ["SINGULARITY_SSH_VM_HOST"] = "vmhost1"
        os.environ["SINGULARITY_SSH_HOST"] = "vmhost1"


def main():
    parser = argparse.ArgumentParser(
        description="Bake init_state snapshot into persistent files for fast VM boot."
    )
    parser.add_argument(
        "--singularity_server",
        default="vmhost1",
        choices=["local", "vmhost1"],
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-bake even if snapshot files already exist.",
    )
    parser.add_argument(
        "--skip-gimp-cache-warm",
        action="store_true",
        help="Do not launch GIMP once before savevm.",
    )
    parser.add_argument(
        "--gimp-cache-timeout-s",
        type=float,
        default=60.0,
        help="Hard timeout for the pre-savevm GIMP cache warm.",
    )
    args = parser.parse_args()
    if args.gimp_cache_timeout_s <= 0:
        parser.error("--gimp-cache-timeout-s must be > 0")

    os.chdir(_REPO_ROOT)
    from logging_helper import setup_logging

    logger = setup_logging("INFO")

    # Check if already baked
    if os.path.isdir(SNAPSHOT_DIR) and not args.force:
        files = os.listdir(SNAPSHOT_DIR)
        if files:
            print(f"Snapshot files already exist at {SNAPSHOT_DIR}:")
            for f in files:
                size_mb = os.path.getsize(os.path.join(SNAPSHOT_DIR, f)) / 1024 / 1024
                print(f"  {f} ({size_mb:.1f} MB)")
            print("Use --force to re-bake.")
            return 0

    # Clear old baked files so _inject_baked_snapshot() doesn't trigger during fresh boot
    if os.path.isdir(SNAPSHOT_DIR):
        shutil.rmtree(SNAPSHOT_DIR)
        print(f"Cleared old snapshot dir: {SNAPSHOT_DIR}")

    # Enable snapshots for QEMU monitor access + migratable CPU
    os.environ["ENABLE_SNAPSHOTS"] = "1"
    # Ensure no stale LOADVM from previous runs triggers injection
    os.environ.pop("LOADVM", None)
    # Snapshot baking performs its own explicit pre-savevm GIMP warm-up.
    os.environ["OSWORLD_PREWARM_GIMP"] = "0"

    _apply_singularity_server(args.singularity_server)
    os.environ.setdefault("OSWORLD_WORKER_INDEX", "0")
    os.environ.setdefault("OSWORLD_NUM_ENVS", "1")

    from desktop_env.desktop_env import DesktopEnv
    from scripts.python.qemu import QEMUSnapshotManager
    from scripts.python.bake_vm_packages import warm_gimp_first_run_caches

    print("=" * 60)
    print("Baking init_state snapshot")
    print("=" * 60)

    # Phase 1: Boot VM
    print("\n[1/5] Booting VM...")
    t0 = time.time()
    env = DesktopEnv(
        path_to_vm=None,
        action_space="pyautogui",
        provider_name="singularity",
        region="",
        snapshot_name="",
        screen_size=(1920, 1080),
        headless=True,
        os_type="Ubuntu",
        require_a11y_tree=False,
        enable_proxy=True,
        client_password="password",
    )
    t_boot = time.time() - t0
    print(f"  Boot: {t_boot:.1f}s")

    # Phase 2: Warm GIMP before savevm so the init snapshot preserves RAM page cache.
    if not args.skip_gimp_cache_warm:
        print("\n[2/5] Warming GIMP before snapshot save...")
        t0 = time.time()
        result = warm_gimp_first_run_caches(
            env.vm_ip,
            env.server_port,
            timeout_s=args.gimp_cache_timeout_s,
        )
        t_gimp = time.time() - t0
        print(f"  GIMP warm-up: {t_gimp:.1f}s")
        output = str(result.get("output", "")).strip()
        if output:
            print(f"  {output[-300:]}")
    else:
        print("\n[2/5] Skipping GIMP warm-up by request.")

    # Phase 3: Connect to QEMU monitor and savevm
    print("\n[3/5] Saving snapshot via QEMU monitor...")
    provider = env.provider
    monitor_port = getattr(provider, "monitor_port", None)
    if not monitor_port:
        print("ERROR: No monitor port. Is ENABLE_SNAPSHOTS=1?")
        env.close()
        return 1

    ssh_host = getattr(provider, "_remote_vm_host", None)
    if ssh_host == "local":
        ssh_host = None

    mgr = QEMUSnapshotManager(host="localhost", port=monitor_port, ssh_host=ssh_host)
    mgr.connect()

    t0 = time.time()
    mgr.savevm(SNAPSHOT_NAME)
    t_savevm = time.time() - t0
    print(f"  savevm: {t_savevm:.1f}s")
    mgr.close()

    # Phase 4: Copy snapshot files from instance to persistent location
    # boot.qcow2 (with snapshot) is in the overlay upper dir, not /storage
    # UEFI pflash rom.qcow2 is in /storage
    print("\n[4/5] Copying snapshot files to persistent location...")
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)

    remote_base = getattr(provider, "_remote_instance_base", None)
    import subprocess

    if remote_base and ssh_host:
        # Remote: files are on vmhost1
        overlay_upper = f"{remote_base}/overlay/upper"
        storage_path = f"{remote_base}/storage"

        # Copy boot.qcow2 from overlay (contains the VM snapshot)
        boot_remote = f"{overlay_upper}/boot.qcow2"
        boot_local = os.path.join(SNAPSHOT_DIR, "boot.qcow2")
        check = subprocess.run(
            ["ssh", ssh_host, f"test -f {boot_remote} && echo yes"],
            capture_output=True,
            text=True,
        )
        if "yes" in check.stdout:
            print(f"  Copying boot.qcow2 from overlay...")
            subprocess.run(
                ["scp", f"{ssh_host}:{boot_remote}", boot_local],
                check=True,
            )
            size_mb = os.path.getsize(boot_local) / 1024 / 1024
            print(f"  boot.qcow2: {size_mb:.1f} MB")
        else:
            print(f"  ERROR: boot.qcow2 not found at {boot_remote}")
            env.close()
            return 1

        # Copy data.qcow2 — created by config.sh inside the container when
        # ENABLE_SNAPSHOTS=1 (converts raw data.img to qcow2 for snapshot support).
        data_qcow2_remote = f"{storage_path}/data.qcow2"
        data_qcow2_local = os.path.join(SNAPSHOT_DIR, "data.qcow2")
        check = subprocess.run(
            ["ssh", ssh_host, f"test -f {data_qcow2_remote} && echo yes"],
            capture_output=True,
            text=True,
        )
        if "yes" in check.stdout:
            print(f"  Copying data.qcow2 from storage...")
            subprocess.run(
                ["scp", f"{ssh_host}:{data_qcow2_remote}", data_qcow2_local],
                check=True,
            )
            size_mb = os.path.getsize(data_qcow2_local) / 1024 / 1024
            print(f"  data.qcow2: {size_mb:.1f} MB")
        else:
            print(f"  WARNING: data.qcow2 not found at {data_qcow2_remote}")
            print(f"  loadvm may fail if data disk is raw format")

        # Copy UEFI pflash files from storage
        for pattern in ["*.rom.qcow2", "*.rom", "*.vars"]:
            result = subprocess.run(
                ["ssh", ssh_host, f"find {storage_path} -maxdepth 1 -name '{pattern}'"],
                capture_output=True,
                text=True,
            )
            for remote_file in result.stdout.strip().split("\n"):
                if not remote_file:
                    continue
                fname = os.path.basename(remote_file)
                local_file = os.path.join(SNAPSHOT_DIR, fname)
                print(f"  Copying {fname}...")
                subprocess.run(
                    ["scp", f"{ssh_host}:{remote_file}", local_file],
                    check=True,
                )
    else:
        # Local: direct copy
        overlay_upper = getattr(provider, "_overlay_dir", "")
        if overlay_upper:
            overlay_upper = os.path.join(overlay_upper, "upper")
        storage_dir = getattr(provider, "_storage_dir", None)

        boot_src = os.path.join(overlay_upper, "boot.qcow2") if overlay_upper else ""
        if boot_src and os.path.isfile(boot_src):
            print(f"  Copying boot.qcow2 from overlay...")
            shutil.copy2(boot_src, os.path.join(SNAPSHOT_DIR, "boot.qcow2"))
        if storage_dir:
            for fname in os.listdir(storage_dir):
                if fname.endswith((".rom.qcow2", ".rom", ".vars")):
                    src = os.path.join(storage_dir, fname)
                    if os.path.isfile(src):
                        print(f"  Copying {fname}...")
                        shutil.copy2(src, os.path.join(SNAPSHOT_DIR, fname))

    # Phase 5: Cleanup
    print("\n[5/5] Cleaning up VM...")
    env.close()

    # Print results
    print("\n" + "=" * 60)
    print("DONE")
    print("=" * 60)
    print(f"  Snapshot files saved to: {SNAPSHOT_DIR}")
    total_size = sum(
        os.path.getsize(os.path.join(SNAPSHOT_DIR, f))
        for f in os.listdir(SNAPSHOT_DIR)
        if os.path.isfile(os.path.join(SNAPSHOT_DIR, f))
    )
    print(f"  Total size: {total_size / 1024 / 1024:.1f} MB")
    print(f"  Snapshot name: {SNAPSHOT_NAME}")
    print(f"\n  All future VM boots will use -loadvm {SNAPSHOT_NAME}")
    print(f"  Expected boot time: ~5s (vs ~50s cold boot)")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
