#!/usr/bin/env python3
"""Bake fast-screenshot support into the VM image.

1. Boots the VM from qcow2 (read-write via Singularity overlay)
2. Uploads the updated desktop_env/server/main.py to /home/user/server/main.py
3. pip install mss (direct X11 SHM screen capture, ~30ms vs ~800ms scrot)
4. Restarts the osworld_server.service
5. Verifies /screenshot?fast=1 works
6. Shuts down + commits overlay to base image

Usage:
    python scripts/python/bake_fast_screenshot.py
    python scripts/python/bake_fast_screenshot.py --vm_path docker_vm_data/Ubuntu_with_tinyproxy.qcow2
"""
import argparse
import os
import sys
import time
import logging

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import desktop_env.providers.singularity.provider as provider_mod

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

PASSWORD = "password"


def wait_for_vm(host, port, timeout=120):
    for i in range(timeout):
        try:
            r = requests.get(f"http://{host}:{port}/screenshot", timeout=2)
            if r.status_code == 200:
                logger.info("VM ready after %ds", i)
                return True
        except Exception:
            pass
        if i % 10 == 0 and i > 0:
            logger.info("Still waiting... (%ds)", i)
        time.sleep(1)
    return False


def run_in_vm(host, port, cmd, timeout=180, retries=3, retry_delay=5):
    url = f"http://{host}:{port}/execute"
    for attempt in range(retries):
        try:
            r = requests.post(url, json={"command": cmd, "shell": True}, timeout=timeout)
            r.raise_for_status()
            return r.json() if "json" in r.headers.get("content-type", "") else {"output": r.text}
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt < retries - 1:
                logger.warning("run_in_vm attempt %d failed (%s), retrying in %ds...", attempt + 1, e, retry_delay)
                time.sleep(retry_delay)
            else:
                raise


def upload_to_vm(host, port, local_path, remote_path, timeout=30):
    url = f"http://{host}:{port}/setup/upload"
    with open(local_path, "rb") as f:
        r = requests.post(
            url,
            data={"file_path": remote_path},
            files={"file_data": (os.path.basename(local_path), f)},
            timeout=timeout,
        )
    r.raise_for_status()
    return r.text


def main():
    parser = argparse.ArgumentParser(description="Bake fast-screenshot support into VM")
    parser.add_argument(
        "--vm_path",
        default="docker_vm_data/Ubuntu_with_tinyproxy.qcow2",
    )
    parser.add_argument(
        "--server-main",
        default="desktop_env/server/main.py",
        help="Path to updated server/main.py on host",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Boot VM and verify but don't commit changes",
    )
    args = parser.parse_args()

    vm_path = os.path.abspath(args.vm_path)
    server_main = os.path.abspath(args.server_main)

    if not os.path.isfile(vm_path):
        logger.error("VM image not found: %s", vm_path)
        sys.exit(1)
    if not os.path.isfile(server_main):
        logger.error("server/main.py not found: %s", server_main)
        sys.exit(1)

    logger.info("VM image: %s (%.1f MB)", vm_path, os.path.getsize(vm_path) / 1e6)
    logger.info("server/main.py: %s", server_main)

    class RWProvider(provider_mod.SingularityProvider):
        def start_emulator(self, path_to_vm, headless, os_type):
            path_to_vm = os.path.abspath(os.path.expanduser(path_to_vm))
            if not os.path.isfile(path_to_vm):
                raise FileNotFoundError(f"VM image not found: {path_to_vm}")
            self._vm_image_path = path_to_vm
            import subprocess
            orig_popen = subprocess.Popen

            class PatchedPopen(orig_popen):
                def __init__(self, cmd, *a, **kw):
                    if isinstance(cmd, list):
                        cmd = [
                            c.replace(":/System.qcow2:ro", ":/System.qcow2")
                            if "System.qcow2:ro" in str(c) else c
                            for c in cmd
                        ]
                    super().__init__(cmd, *a, **kw)

            subprocess.Popen = PatchedPopen
            try:
                super().start_emulator(path_to_vm, headless, os_type)
            finally:
                subprocess.Popen = orig_popen

        def _ensure_vm_packages(self):
            pass

    provider = RWProvider(region="local")
    logger.info("Starting VM (this takes ~30-60s)...")
    provider.start_emulator(vm_path, headless=True, os_type="Ubuntu")

    host = "localhost"
    port = provider.server_port
    logger.info("VM server port: %s", port)

    if not wait_for_vm(host, port):
        logger.error("VM did not become ready")
        provider.stop_emulator(vm_path)
        sys.exit(1)

    try:
        # Step 1: Check current guest server
        logger.info("=" * 60)
        logger.info("STEP 1: Check current guest server")
        result = run_in_vm(host, port, "head -5 /home/user/server/main.py", timeout=10)
        logger.info("Current server head: %s", result.get("output", "")[:200])

        # Step 2: Install mss (BEFORE uploading new server that imports it)
        logger.info("=" * 60)
        logger.info("STEP 2: Install python-mss")
        result = run_in_vm(host, port, "pip3 install --quiet mss 2>&1", timeout=120)
        logger.info("pip install mss: %s", result.get("output", "")[:300])

        # Verify mss is importable
        result = run_in_vm(host, port, "python3 -c 'import mss; print(mss.__version__)'", timeout=10)
        logger.info("mss version: %s", result.get("output", "").strip())

        # Step 3: Upload updated server/main.py
        logger.info("=" * 60)
        logger.info("STEP 3: Upload updated server/main.py")
        resp = upload_to_vm(host, port, server_main, "/home/user/server/main.py")
        logger.info("Upload result: %s", resp[:200])

        # Step 4: Restart the server (schedule delayed restart so the
        # response comes back before the server dies)
        logger.info("=" * 60)
        logger.info("STEP 4: Restart osworld_server.service")
        restart_cmd = (
            f"nohup bash -c 'sleep 2 && echo {PASSWORD} | sudo -S systemctl restart osworld_server.service' "
            f">/tmp/restart.log 2>&1 &"
        )
        try:
            run_in_vm(host, port, restart_cmd, timeout=10)
        except Exception as e:
            logger.info("Restart command sent (may have dropped connection): %s", e)
        logger.info("Waiting for server to restart...")
        time.sleep(8)

        if not wait_for_vm(host, port, timeout=60):
            logger.error("Server did not come back after restart!")
            sys.exit(1)
        logger.info("Server is back up!")

        # Step 5: Verify fast screenshot works
        logger.info("=" * 60)
        logger.info("STEP 5: Verify /screenshot?fast=1")
        t0 = time.time()
        r = requests.get(f"http://{host}:{port}/screenshot?fast=1", timeout=15)
        fast_ms = (time.time() - t0) * 1000
        logger.info(
            "Fast screenshot: status=%d size=%dKB time=%.0fms headers=[capture=%s encode=%s method=%s]",
            r.status_code,
            len(r.content) // 1024,
            fast_ms,
            r.headers.get("X-Capture-Ms", "N/A"),
            r.headers.get("X-Encode-Ms", "N/A"),
            r.headers.get("X-Capture-Method", "N/A"),
        )

        # Compare with old path
        t0 = time.time()
        r_old = requests.get(f"http://{host}:{port}/screenshot", timeout=15)
        old_ms = (time.time() - t0) * 1000
        logger.info(
            "Old screenshot:  status=%d size=%dKB time=%.0fms",
            r_old.status_code,
            len(r_old.content) // 1024,
            old_ms,
        )

        if fast_ms > 0 and old_ms > 0:
            speedup = old_ms / fast_ms
            logger.info("Speedup: %.1fx faster (%.0fms saved per screenshot)", speedup, old_ms - fast_ms)

        # Step 6: Verify /screenshot_profile endpoint exists
        logger.info("=" * 60)
        logger.info("STEP 6: Verify /screenshot_profile")
        try:
            r_prof = requests.get(f"http://{host}:{port}/screenshot_profile?iterations=3", timeout=60)
            if r_prof.status_code == 200:
                prof = r_prof.json()
                logger.info("Profile results:")
                logger.info("  Old path (PNG+cursor+disk): %.0fms", prof.get("_total_old_path_ms", -1))
                logger.info("  Fast (pyautogui+JPEG):      %.0fms", prof.get("_total_fast_pyautogui_jpeg70_ms", -1))
                mss_total = prof.get("_total_fast_mss_jpeg70_ms", -1)
                if isinstance(mss_total, str):
                    logger.info("  Fast (mss+JPEG):            %s", mss_total)
                else:
                    logger.info("  Fast (mss+JPEG):            %.0fms", mss_total)
            else:
                logger.warning("/screenshot_profile returned %d", r_prof.status_code)
        except Exception as e:
            logger.warning("Profile endpoint error: %s", e)

        if args.dry_run:
            logger.info("=" * 60)
            logger.info("DRY RUN — skipping commit. Changes will be lost.")
            return

        # Sync and shut down
        logger.info("=" * 60)
        logger.info("STEP 7: Sync and shut down")
        run_in_vm(host, port, f"echo '{PASSWORD}' | sudo -S sync", timeout=30)
        time.sleep(2)
        try:
            run_in_vm(host, port, f"echo '{PASSWORD}' | sudo -S shutdown -h now", timeout=5)
        except Exception:
            pass
        logger.info("Waiting for guest to shut down...")
        time.sleep(15)

        # Save overlay for commit
        overlay_dir = getattr(provider, "_overlay_dir", None)
        saved_overlay = None
        if overlay_dir:
            src_overlay = os.path.join(overlay_dir, "upper", "boot.qcow2")
            if os.path.isfile(src_overlay):
                import shutil
                saved_overlay = "/tmp/bake_fast_screenshot_overlay.qcow2"
                shutil.copy2(src_overlay, saved_overlay)
                logger.info("Overlay saved: %s (%.1f MB)", saved_overlay, os.path.getsize(saved_overlay) / 1e6)
            else:
                logger.error("Overlay not found: %s", src_overlay)
        else:
            logger.error("No _overlay_dir found on provider")

    finally:
        logger.info("Stopping container...")
        provider.stop_emulator(vm_path)

    # Commit overlay to base image
    if saved_overlay and os.path.isfile(saved_overlay):
        import subprocess as _sp
        sif = os.path.abspath("docker_vm_data/.singularity-sif-cache/happysixd_osworld-docker.sif")
        vm_dir = os.path.dirname(os.path.abspath(vm_path))
        commit_cmd = [
            "apptainer", "exec",
            "--bind", "/tmp",
            "--bind", vm_dir,
            "--bind", f"{os.path.abspath(vm_path)}:/System.qcow2",
            sif,
            "qemu-img", "commit", "-d", saved_overlay,
        ]
        logger.info("Committing overlay to base image...")
        logger.info("  cmd: %s", " ".join(commit_cmd))
        r = _sp.run(commit_cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            logger.error("qemu-img commit failed (rc=%d): %s", r.returncode, r.stderr)
            sys.exit(1)
        logger.info("qemu-img commit OK — image updated!")
        os.remove(saved_overlay)
        logger.info("New image size: %.1f MB", os.path.getsize(vm_path) / 1e6)
    else:
        logger.error("No overlay to commit — changes NOT persisted!")
        sys.exit(1)

    logger.info("=" * 60)
    logger.info("DONE! Fast screenshot baked into: %s", vm_path)


if __name__ == "__main__":
    main()
