#!/usr/bin/env python3
"""
Bake qemu-guest-agent into a new QEMU VM candidate.

The source image is never modified. The maintenance VM keeps its qcow2
read-only, captures guest writes in boot.qcow2, commits them into a private
candidate copy, verifies the result, and only then publishes the output path.

Usage:
    python scripts/python/bake_vm_packages.py \
      --vm_path path/to/source.qcow2 \
      --output-vm-path path/to/candidate.qcow2
"""

import argparse
import atexit
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import requests
from filelock import FileLock
from filelock import Timeout as FileLockTimeout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import desktop_env.providers.singularity.provider as provider_mod
import desktop_env.providers.singularity.launch as launch_mod
from desktop_env.desktop_config import GIMP_CACHE_WARM_MARKER_REL

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

PACKAGES = ["qemu-guest-agent"]
PASSWORD = "password"

QGA_VERIFY_COMMAND = f"""
set -eu
dpkg-query -W -f='${{Status}}\n' qemu-guest-agent | grep -qx 'install ok installed'
test -e /dev/virtio-ports/org.qemu.guest_agent.0
echo '{PASSWORD}' | sudo -S systemctl start qemu-guest-agent
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  if pgrep -x qemu-ga >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done
pgrep -x qemu-ga >/dev/null
systemctl is-active --quiet qemu-guest-agent
test -f /lib/udev/rules.d/60-qemu-guest-agent.rules
echo qemu-guest-agent-ready
""".strip()

DEFAULT_GIMP_CACHE_WARM_TIMEOUT_S = 60.0

# tinyproxy 1.11.0 (from Ubuntu apt) doesn't support "no upstream" directives.
# Build 1.11.3 from source to get proxy bypass support.
TINYPROXY_VERSION = "1.11.3"
TINYPROXY_BUILD_COMMANDS = f"""
set -e
cd /tmp
echo '{PASSWORD}' | sudo -S apt-get update -qq
echo '{PASSWORD}' | sudo -S DEBIAN_FRONTEND=noninteractive apt-get install -y -qq build-essential autoconf automake libtool asciidoc
curl -sL https://github.com/tinyproxy/tinyproxy/releases/download/{TINYPROXY_VERSION}/tinyproxy-{TINYPROXY_VERSION}.tar.gz -o tinyproxy.tar.gz
tar xzf tinyproxy.tar.gz
cd tinyproxy-{TINYPROXY_VERSION}
./configure --prefix=/usr --sysconfdir=/etc --enable-upstream 2>&1 | tail -3
make -j$(nproc) 2>&1 | tail -3
echo '{PASSWORD}' | sudo -S make install 2>&1 | tail -3
tinyproxy -v
""".strip()

ENABLE_SSHD_COMMANDS = f"""
set -e
echo '{PASSWORD}' | sudo -S apt-get update -qq
echo '{PASSWORD}' | sudo -S DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server
echo '{PASSWORD}' | sudo -S mkdir -p /etc/ssh
echo '{PASSWORD}' | sudo -S sed -i 's/^#*PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config
echo '{PASSWORD}' | sudo -S sed -i 's/^#*PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
grep -qE '^PasswordAuthentication yes' /etc/ssh/sshd_config || echo '{PASSWORD}' | sudo -S bash -c "echo 'PasswordAuthentication yes' >> /etc/ssh/sshd_config"
echo '{PASSWORD}' | sudo -S systemctl enable ssh
echo '{PASSWORD}' | sudo -S systemctl start ssh
sleep 1
systemctl is-active ssh
ss -tlnp 2>&1 | grep ':22 ' || true
""".strip()


REMOVE_FIREFOX_COMMANDS = f"""
set -e
if command -v snap >/dev/null 2>&1; then
  echo '{PASSWORD}' | sudo -S snap remove firefox || true
fi
echo '{PASSWORD}' | sudo -S DEBIAN_FRONTEND=noninteractive apt-get purge -y -qq firefox firefox-locale-en || true
echo '{PASSWORD}' | sudo -S DEBIAN_FRONTEND=noninteractive apt-get autoremove -y -qq || true
rm -f "$HOME/.local/share/applications/firefox.desktop" 2>/dev/null || true
python3 - <<'PY'
import ast
import subprocess

schema = "org.gnome.shell"
key = "favorite-apps"
try:
    raw = subprocess.check_output(["gsettings", "get", schema, key], text=True).strip()
    apps = ast.literal_eval(raw)
    filtered = [app for app in apps if "firefox" not in app.lower()]
    if filtered != apps:
        subprocess.run(["gsettings", "set", schema, key, str(filtered)], check=True)
        print("Updated GNOME favorites:", filtered)
    else:
        print("GNOME favorites already do not contain Firefox.")
except Exception as exc:
    print(f"Skipping GNOME favorites update: {{exc}}")
PY
xdg-settings set default-web-browser google-chrome.desktop || true
xdg-mime default google-chrome.desktop x-scheme-handler/http || true
xdg-mime default google-chrome.desktop x-scheme-handler/https || true
xdg-mime default google-chrome.desktop text/html || true
""".strip()

REMOVE_FIREFOX_VERIFY_COMMAND = r"""
bash -lc '
set +e
if command -v snap >/dev/null 2>&1; then
  snap list firefox >/dev/null 2>&1
  echo "snap_firefox_rc=$?"
else
  echo "snap_firefox_rc=no_snap"
fi
dpkg -s firefox >/dev/null 2>&1
echo "apt_firefox_rc=$?"
echo "favorites=$(gsettings get org.gnome.shell favorite-apps 2>/dev/null || true)"
echo "default_browser=$(xdg-settings get default-web-browser 2>/dev/null || true)"
'
""".strip()


def wait_for_vm(host: str, port: int, timeout: int = 120) -> bool:
    """Wait for VM HTTP server to be ready."""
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


def run_in_vm(host: str, port: int, cmd: str, timeout: int = 180) -> dict:
    """Execute a command inside the VM."""
    url = f"http://{host}:{port}/execute"
    r = requests.post(url, json={"command": cmd, "shell": True}, timeout=timeout)
    r.raise_for_status()
    return (
        r.json() if "json" in r.headers.get("content-type", "") else {"output": r.text}
    )


def require_vm_success(result: dict, operation: str) -> dict:
    """Reject a failed guest command before its overlay can reach the base image."""
    if result.get("returncode", 1) != 0:
        raise RuntimeError(
            f"{operation} failed: returncode={result.get('returncode')} "
            f"output={str(result.get('output', ''))[-500:]} "
            f"error={str(result.get('error', ''))[-500:]}"
        )
    return result


def build_package_install_command(packages: list[str]) -> str:
    package_list = " ".join(shlex.quote(package) for package in packages)
    return f"""
set -eu
packages={shlex.quote(package_list)}
apt_lock_wait_s=120
wait_for_apt_locks() {{
  start=$(date +%s)
  lock_files="/var/lib/apt/lists/lock /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/cache/apt/archives/lock"
  while true; do
    holders=""
    for lock_file in $lock_files; do
      if [ -e "$lock_file" ]; then
        lock_pids=$(echo '{PASSWORD}' | sudo -S fuser "$lock_file" 2>/dev/null || true)
        if [ -n "$lock_pids" ]; then
          holders="$holders $lock_file:$lock_pids"
        fi
      fi
    done
    if [ -z "$holders" ]; then
      return 0
    fi
    now=$(date +%s)
    if [ $((now - start)) -ge "$apt_lock_wait_s" ]; then
      echo "apt locks still held after ${{apt_lock_wait_s}}s:$holders" >&2
      return 1
    fi
    sleep 2
  done
}}
missing=""
for package in $packages; do
  if ! dpkg-query -W -f='${{Status}}' "$package" 2>/dev/null | grep -qx 'install ok installed'; then
    missing="$missing $package"
  fi
done
if [ -n "$missing" ]; then
  if systemctl list-unit-files packagekit.service >/dev/null 2>&1; then
    echo '{PASSWORD}' | sudo -S systemctl mask --runtime --now packagekit.service
  fi
  wait_for_apt_locks
  echo '{PASSWORD}' | sudo -S DEBIAN_FRONTEND=noninteractive \
    apt-get -o DPkg::Lock::Timeout=120 update -qq
  wait_for_apt_locks
  echo '{PASSWORD}' | sudo -S DEBIAN_FRONTEND=noninteractive \
    apt-get -o DPkg::Lock::Timeout=120 install -y -qq $missing
fi
for package in $packages; do
  dpkg-query -W -f='${{Status}}\n' "$package" | grep -qx 'install ok installed'
done
""".strip()


def verify_qemu_guest_agent(host: str, port: int) -> dict:
    result = run_in_vm(host, port, QGA_VERIFY_COMMAND, timeout=30)
    return require_vm_success(result, "qemu-guest-agent service verification")


def assert_vm_image_not_open(vm_path: str) -> None:
    """Fail closed when a local process currently has the image open."""
    lsof = shutil.which("lsof")
    if not lsof:
        raise RuntimeError("lsof is required for safe VM image baking")
    result = subprocess.run(
        [lsof, "-t", "--", os.path.realpath(vm_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    pids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if pids:
        raise RuntimeError(
            f"VM image is open by local process(es): {', '.join(pids)}; "
            "wait for them to exit before baking"
        )
    if result.returncode not in (0, 1):
        raise RuntimeError(
            f"could not verify VM image users with lsof: {result.stderr.strip()}"
        )


def resolve_candidate_paths(source_arg: str, output_arg: str) -> tuple[str, str]:
    """Resolve a source and a new, distinct output path without touching either."""
    source = os.path.realpath(os.path.abspath(os.path.expanduser(source_arg)))
    output = os.path.abspath(os.path.expanduser(output_arg))
    output_parent = os.path.realpath(os.path.dirname(output) or ".")
    output = os.path.join(output_parent, os.path.basename(output))

    if not os.path.isfile(source):
        raise RuntimeError(f"source VM image not found: {source}")
    if not os.path.isdir(output_parent):
        raise RuntimeError(f"candidate output directory not found: {output_parent}")
    if os.path.lexists(output):
        raise RuntimeError(
            f"candidate output already exists; refusing overwrite: {output}"
        )
    if os.path.realpath(output) == source:
        raise RuntimeError("candidate output must differ from the source VM image")
    source_parent = os.path.realpath(os.path.dirname(source))
    if output_parent != source_parent:
        raise RuntimeError(
            "candidate output must be beside the source VM image so relative "
            "qcow2 backing paths cannot change"
        )
    return source, output


def create_private_candidate_copy(source: str, output: str) -> str:
    """Copy source beside output under a private, unpublished temporary name."""
    output_parent = os.path.dirname(output)
    fd, working = tempfile.mkstemp(
        prefix=f".{os.path.basename(output)}.baking-",
        suffix=".qcow2",
        dir=output_parent,
    )
    os.close(fd)
    try:
        shutil.copyfile(source, working)
        shutil.copystat(source, working)
    except BaseException:
        os.unlink(working)
        raise
    if os.path.samefile(source, working):
        os.unlink(working)
        raise RuntimeError("candidate copy unexpectedly aliases the source image")
    return working


def same_file_state(before: os.stat_result, after: os.stat_result) -> bool:
    """Compare fields that must remain stable across a bake safety boundary."""
    return (
        after.st_dev == before.st_dev
        and after.st_ino == before.st_ino
        and after.st_size == before.st_size
        and after.st_mtime_ns == before.st_mtime_ns
    )


def publish_candidate(working: str, output: str) -> None:
    """Publish without overwriting a path created by another process."""
    try:
        os.link(working, output)
        dir_fd = os.open(os.path.dirname(output), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except FileExistsError:
        # os.link() is the atomic no-overwrite publication primitive. Never
        # remove a path that existed before this call.
        raise
    except BaseException:
        # Roll back only the hard link created by this invocation. The private
        # working name remains available for atexit cleanup.
        try:
            if os.path.lexists(output) and os.path.samefile(working, output):
                os.unlink(output)
        except OSError:
            logger.exception("Could not roll back candidate publication %s", output)
        raise


def _stat_manifest(path: str, stat_result: os.stat_result) -> dict:
    return {
        "path": os.path.realpath(path),
        "size": stat_result.st_size,
        "mtime_ns": stat_result.st_mtime_ns,
        "inode": stat_result.st_ino,
        "device": stat_result.st_dev,
    }


def sha256_file(path: str, chunk_size: int = 8 * 1024 * 1024) -> str:
    """Hash a finalized candidate for portable integrity verification."""
    digest = hashlib.sha256()
    with open(path, "rb") as candidate_file:
        while chunk := candidate_file.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def build_qga_bake_manifest(
    *,
    source_path: str,
    source_stat: os.stat_result,
    output_path: str,
    output_stat: os.stat_result,
    packages: list[str],
    qga_service_verified: bool,
    candidate_sha256: str,
) -> dict:
    """Build machine-verifiable provenance for a fully published candidate."""
    if not qga_service_verified:
        raise RuntimeError(
            "qemu-guest-agent service was not verified; refusing candidate publication"
        )
    if "qemu-guest-agent" not in packages:
        raise RuntimeError(
            "qemu-guest-agent package is absent; refusing candidate publication"
        )
    if len(candidate_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in candidate_sha256
    ):
        raise RuntimeError("candidate SHA256 is invalid; refusing publication")
    candidate_manifest = _stat_manifest(output_path, output_stat)
    candidate_manifest["sha256"] = candidate_sha256
    return {
        "schema_version": 1,
        "kind": "osworld-qga-bake",
        "candidate": candidate_manifest,
        "source": _stat_manifest(source_path, source_stat),
        "packages": list(packages),
        "verification": {
            "qemu_img_check": True,
            "qemu_guest_agent_package": True,
            "qemu_guest_agent_service": True,
            "qemu_guest_agent_device": True,
        },
    }


def publish_qga_bake_manifest(manifest: dict, manifest_path: str) -> None:
    """Atomically publish a durable manifest without replacing any path."""
    manifest_dir = os.path.dirname(os.path.abspath(manifest_path))
    fd, temporary_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(manifest_path)}.",
        suffix=".tmp",
        dir=manifest_dir,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as manifest_file:
            json.dump(manifest, manifest_file, sort_keys=True)
            manifest_file.write("\n")
            manifest_file.flush()
            os.fsync(manifest_file.fileno())
        os.link(temporary_path, manifest_path)
        dir_fd = os.open(manifest_dir, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except FileExistsError:
        # Preserve any manifest which existed before this invocation.
        raise
    except BaseException:
        try:
            if os.path.lexists(manifest_path) and os.path.samefile(
                temporary_path, manifest_path
            ):
                os.unlink(manifest_path)
        except OSError:
            logger.exception("Could not roll back bake manifest %s", manifest_path)
        raise
    finally:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass


def publish_verified_candidate(
    *,
    working: str,
    output: str,
    source_path: str,
    source_stat: os.stat_result,
    packages: list[str],
    qga_service_verified: bool,
    candidate_sha256: str,
) -> str:
    """Publish candidate and provenance as one fail-closed transaction."""
    manifest_path = output + ".qga-bake.json"
    publish_candidate(working, output)
    try:
        output_stat = os.stat(output)
        manifest = build_qga_bake_manifest(
            source_path=source_path,
            source_stat=source_stat,
            output_path=output,
            output_stat=output_stat,
            packages=packages,
            qga_service_verified=qga_service_verified,
            candidate_sha256=candidate_sha256,
        )
        publish_qga_bake_manifest(manifest, manifest_path)
    except BaseException:
        try:
            if os.path.lexists(output) and os.path.samefile(working, output):
                os.unlink(output)
        except OSError:
            logger.exception("Could not roll back candidate %s", output)
        raise
    return manifest_path


def wait_for_clean_provider_shutdown(provider, timeout_s: float = 60.0) -> None:
    """Require the local Singularity/QEMU process to exit before overlay copy."""
    process = getattr(provider, "_process", None)
    if process is None:
        raise RuntimeError("local bake has no provider process to verify")
    try:
        returncode = process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"guest did not shut down cleanly within {timeout_s:.0f}s; refusing bake"
        ) from exc
    if returncode != 0:
        raise RuntimeError(
            f"Singularity/QEMU exited with status {returncode}; refusing bake"
        )


@contextmanager
def managed_bake_provider(provider, vm_path: str):
    """Start a maintenance VM and always stop its process."""
    try:
        provider.start_emulator(vm_path, headless=True, os_type="Ubuntu")
        yield provider
    finally:
        logger.info("Stopping container...")
        provider.stop_emulator(vm_path)


@contextmanager
def managed_sigterm():
    """Turn SIGTERM into stack unwinding for the complete bake transaction."""
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def raise_on_sigterm(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, raise_on_sigterm)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)


def run_with_sigterm_guard(operation):
    """Run every bake phase under one SIGTERM cleanup scope."""
    with managed_sigterm():
        return operation()


def singularity_image_path() -> str:
    repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    return os.path.join(
        repo_root,
        "docker_vm_data",
        ".singularity-sif-cache",
        "happysixd_osworld-docker.sif",
    )


def run_qemu_img_check(vm_path: str) -> None:
    """Require qemu-img to accept the complete candidate backing chain."""
    vm_dir = os.path.dirname(os.path.abspath(vm_path))
    command = [
        "apptainer",
        "exec",
        "--bind",
        f"{vm_dir}:{vm_dir}:ro",
        "--bind",
        f"{os.path.abspath(vm_path)}:/System.qcow2:ro",
        singularity_image_path(),
        "qemu-img",
        "check",
        "/System.qcow2",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(
            f"qemu-img check failed (rc={result.returncode}): "
            f"{(result.stderr or result.stdout).strip()}"
        )
    logger.info("qemu-img check OK: %s", (result.stdout or "").strip())


def validate_overlay_backing(saved_overlay: str, vm_path: str) -> None:
    """Require boot.qcow2 to target only the private /System.qcow2 bind."""
    overlay_path = os.path.abspath(saved_overlay)
    overlay_dir = os.path.dirname(overlay_path)
    candidate_path = os.path.abspath(vm_path)
    vm_dir = os.path.dirname(candidate_path)
    command = [
        "apptainer",
        "exec",
        "--bind",
        f"{overlay_dir}:{overlay_dir}:ro",
        "--bind",
        f"{vm_dir}:{vm_dir}:ro",
        "--bind",
        f"{candidate_path}:/System.qcow2:ro",
        singularity_image_path(),
        "qemu-img",
        "info",
        "--output=json",
        overlay_path,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(
            f"could not inspect boot.qcow2 backing (rc={result.returncode}): "
            f"{(result.stderr or result.stdout).strip()}"
        )
    try:
        metadata = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("qemu-img returned invalid boot.qcow2 metadata") from exc
    if metadata.get("format") != "qcow2":
        raise RuntimeError(
            f"boot.qcow2 format is {metadata.get('format')!r}, expected 'qcow2'"
        )
    backing = metadata.get("backing-filename")
    if backing != "/System.qcow2":
        raise RuntimeError(
            f"boot.qcow2 backing is {backing!r}, expected exactly '/System.qcow2'"
        )


def build_qemu_commit_command(vm_path: str, saved_overlay: str) -> list[str]:
    """Build commit command with only private files writable in container."""
    candidate_path = os.path.abspath(vm_path)
    vm_dir = os.path.dirname(candidate_path)
    overlay_path = os.path.abspath(saved_overlay)
    overlay_dir = os.path.dirname(overlay_path)
    return [
        "apptainer",
        "exec",
        "--bind",
        f"{overlay_dir}:{overlay_dir}",
        "--bind",
        f"{vm_dir}:{vm_dir}:ro",
        "--bind",
        f"{candidate_path}:/System.qcow2",
        singularity_image_path(),
        "qemu-img",
        "commit",
        "-d",
        overlay_path,
    ]


def _format_shell_duration(seconds: float) -> str:
    value = float(seconds)
    if value.is_integer():
        return str(int(value))
    return f"{value:.3f}".rstrip("0").rstrip(".")


def build_gimp_cache_warm_command(timeout_s: float) -> str:
    """Return the in-guest command that persists GIMP first-run caches."""
    timeout_arg = _format_shell_duration(timeout_s)
    return f"""
set -u
export DISPLAY="${{DISPLAY:-:0}}"
marker="$HOME/{GIMP_CACHE_WARM_MARKER_REL}"
mkdir -p "$(dirname "$marker")" "$HOME/.cache/fontconfig"
if command -v fc-cache >/dev/null 2>&1; then
  fc-cache -f >/tmp/osworld_fc_cache.log 2>&1 || true
fi
if ! command -v gimp >/dev/null 2>&1; then
  echo "GIMP not installed; skipping first-run cache warm."
  exit 0
fi
pkill -9 -f gimp >/dev/null 2>&1 || true
timeout {timeout_arg} gimp --no-splash --new-instance --batch='(gimp-quit 0)' >/tmp/osworld_gimp_cache_warm.log 2>&1
rc=$?
pkill -9 -f gimp >/dev/null 2>&1 || true
if [ "$rc" -eq 0 ]; then
  touch "$marker"
  echo "GIMP first-run caches warmed; marker=$marker"
  exit 0
fi
echo "GIMP first-run cache warm failed with rc=$rc; tail of /tmp/osworld_gimp_cache_warm.log:" >&2
tail -50 /tmp/osworld_gimp_cache_warm.log >&2 || true
exit "$rc"
""".strip()


def warm_gimp_first_run_caches(
    host: str, port: int, timeout_s: float = DEFAULT_GIMP_CACHE_WARM_TIMEOUT_S
) -> dict:
    """Warm persistent GIMP/font/plugin caches in the guest image."""
    result = run_in_vm(
        host,
        port,
        build_gimp_cache_warm_command(timeout_s),
        timeout=int(timeout_s + 15),
    )
    if result.get("returncode", 0) != 0:
        raise RuntimeError(
            "GIMP first-run cache warm failed: "
            f"returncode={result.get('returncode')} "
            f"output={str(result.get('output', ''))[-500:]} "
            f"error={str(result.get('error', ''))[-500:]}"
        )
    return result


def main():
    parser = argparse.ArgumentParser(
        description="Bake packages into a separate VM qcow2 candidate"
    )
    parser.add_argument(
        "--vm_path",
        "--source-vm-path",
        dest="source_vm_path",
        default="docker_vm_data/Ubuntu_with_tinyproxy.qcow2",
        help="Read-only source qcow2 image.",
    )
    parser.add_argument(
        "--output-vm-path",
        required=True,
        help="New candidate path to publish after all verification passes.",
    )
    parser.add_argument("--packages", nargs="+", default=PACKAGES)
    parser.add_argument(
        "--upgrade-tinyproxy",
        action="store_true",
        help=f"Build tinyproxy {TINYPROXY_VERSION} from source (adds 'no upstream' support)",
    )
    parser.add_argument(
        "--remove-firefox",
        action="store_true",
        help="Purge Firefox from the image, remove Firefox dock favorites, and set Chrome as default browser.",
    )
    parser.add_argument(
        "--enable-sshd",
        action="store_true",
        help="Install and enable openssh-server on port 22 so `ssh -p <HOST_SSH_PORT> user@host` works.",
    )
    parser.add_argument(
        "--skip-gimp-cache-warm",
        action="store_true",
        help="Do not launch GIMP once to persist first-run plugin/font/config caches in the image.",
    )
    parser.add_argument(
        "--skip-mss-install",
        action="store_true",
        help="Do not reinstall python-mss; useful for a package-only maintenance bake.",
    )
    parser.add_argument(
        "--gimp-cache-timeout-s",
        type=float,
        default=DEFAULT_GIMP_CACHE_WARM_TIMEOUT_S,
        help="Hard timeout for the one-time GIMP cache warm during image baking.",
    )
    args = parser.parse_args()
    if args.gimp_cache_timeout_s <= 0:
        parser.error("--gimp-cache-timeout-s must be > 0")

    source_path, output_path = resolve_candidate_paths(
        args.source_vm_path, args.output_vm_path
    )
    bake_lock = FileLock(os.path.realpath(output_path) + ".bake.lock")
    try:
        bake_lock.acquire(timeout=0)
    except FileLockTimeout as exc:
        raise RuntimeError(f"another bake already holds {bake_lock.lock_file}") from exc
    atexit.register(bake_lock.release)

    # Re-check under the output lock, then copy to an unpublished path. Current
    # runs can continue reading source_path; this process never writes it.
    source_path, output_path = resolve_candidate_paths(source_path, output_path)
    source_before = os.stat(source_path)
    vm_path = create_private_candidate_copy(source_path, output_path)

    def cleanup_working_candidate() -> None:
        try:
            if os.path.exists(vm_path):
                os.unlink(vm_path)
        except OSError:
            logger.exception("Could not remove unpublished candidate %s", vm_path)

    atexit.register(cleanup_working_candidate)
    source_after_copy = os.stat(source_path)
    if not same_file_state(source_before, source_after_copy):
        raise RuntimeError(
            "source VM image changed during candidate copy; refusing bake"
        )
    assert_vm_image_not_open(vm_path)
    run_qemu_img_check(vm_path)

    logger.info("Source image (read-only): %s", source_path)
    logger.info(
        "Candidate work image: %s (%.1f MB)", vm_path, os.path.getsize(vm_path) / 1e6
    )
    logger.info("Candidate output: %s", output_path)
    logger.info("Packages: %s", args.packages)

    if "qemu-guest-agent" in args.packages:
        # Maintenance boot needs the virtio port so service startup can be
        # verified before the overlay is committed.
        os.environ["OSWORLD_GT_ROLLOUT_ACTIVE"] = "1"
        os.environ["OSWORLD_ENABLE_QGA"] = "1"

    bake_runtime_root = Path(
        tempfile.mkdtemp(prefix="osworld-bake-runtime-", dir="/tmp")
    )
    atexit.register(shutil.rmtree, bake_runtime_root, True)
    bake_session_id = f"qga-bake-{os.getpid()}-{time.time_ns()}"
    os.environ["OSWORLD_RUN_SESSION_ID"] = bake_session_id
    os.environ["OSWORLD_RUN_ID"] = bake_session_id
    os.environ["OSWORLD_QMP_VMSTATE_DIR"] = str(bake_runtime_root / "qmp-vmstate")

    class BakeProvider(provider_mod.SingularityProvider):
        def _prepare_instance_roots(self, vm_dir):
            del vm_dir
            roots = tuple(
                bake_runtime_root / name
                for name in ("storage", "overlays", "overrides")
            )
            for root in roots:
                root.mkdir(parents=True, exist_ok=True)
            _storage_root, overlays_root, _overrides_root = roots
            # Maintenance metadata is private. Also skip the generic orphan
            # sweep: this fresh directory cannot contain an orphan.
            launch_mod._orphan_swept_bases.add(str(overlays_root.parent))
            return roots

        def _ensure_vm_packages(self):
            """Skip the automatic package install — we'll do it manually."""
            pass

    # Keep /System.qcow2 read-only during the maintenance boot. Guest writes go
    # only to boot.qcow2 and reach the target image in the explicit commit step.
    provider = BakeProvider(region="local")
    if getattr(provider, "_remote_vm_host", None):
        raise RuntimeError(
            "VM image baking must run on the VM host itself; remote bake mode "
            "cannot safely inspect local image users or capture boot.qcow2"
        )
    os.environ["SINGULARITY_REMOTE_HOST"] = "localhost"

    logger.info("Starting VM (this takes ~30-60s)...")
    qga_service_verified = False
    with managed_bake_provider(provider, vm_path):
        host = "localhost"
        port = provider.server_port
        logger.info("VM server port: %s", port)

        if not wait_for_vm(host, port):
            raise RuntimeError("VM did not become ready; refusing bake")

        # Check existing packages
        pkg_str = " ".join(shlex.quote(package) for package in args.packages)
        logger.info("Checking existing packages...")
        result = run_in_vm(
            host, port, f"dpkg -s {pkg_str} 2>&1 | grep 'Status:'", timeout=30
        )
        logger.info("Current status: %s", result)

        # Install
        logger.info("Installing packages: %s", pkg_str)
        install_cmd = build_package_install_command(args.packages)
        result = run_in_vm(host, port, install_cmd, timeout=300)
        require_vm_success(result, "package installation")
        logger.info("Install result: %s", str(result)[:500])

        # Install python-mss for fast screenshot capture (direct X11 SHM,
        # ~20-50ms vs ~800ms for pyautogui's scrot subprocess path)
        if not args.skip_mss_install:
            logger.info("Installing python-mss for fast screenshots...")
            pip_cmd = "pip3 install --quiet mss"
            result = run_in_vm(host, port, pip_cmd, timeout=60)
            require_vm_success(result, "python-mss installation")
            logger.info("mss install: %s", str(result.get("output", ""))[:200])

        # Verify
        logger.info("Verifying...")
        result = run_in_vm(
            host, port, f"dpkg -s {pkg_str} 2>&1 | grep 'Status:'", timeout=30
        )
        require_vm_success(result, "package verification")
        logger.info("Verification: %s", result)

        if "qemu-guest-agent" in args.packages:
            logger.info("Verifying qemu-guest-agent service and virtio device...")
            result = verify_qemu_guest_agent(host, port)
            qga_service_verified = True
            logger.info("qemu-guest-agent verification: %s", result.get("output", ""))

        # Upgrade tinyproxy from source if requested
        if args.upgrade_tinyproxy:
            logger.info("Building tinyproxy %s from source...", TINYPROXY_VERSION)
            result = run_in_vm(host, port, TINYPROXY_BUILD_COMMANDS, timeout=300)
            logger.info("Build result: %s", str(result.get("output", ""))[-200:])
            if result.get("returncode", 1) != 0:
                logger.error("tinyproxy build failed: %s", result.get("error", ""))
                sys.exit(1)
            # Verify
            result = run_in_vm(host, port, "tinyproxy -v", timeout=10)
            logger.info(
                "tinyproxy version after upgrade: %s", result.get("output", "").strip()
            )

        if args.remove_firefox:
            logger.info(
                "Removing Firefox from the image and resetting browser defaults..."
            )
            result = run_in_vm(host, port, REMOVE_FIREFOX_COMMANDS, timeout=240)
            logger.info(
                "Firefox removal result: %s", str(result.get("output", ""))[-500:]
            )
            if result.get("returncode", 1) != 0:
                logger.error("Firefox removal failed: %s", result.get("error", ""))
                sys.exit(1)
            result = run_in_vm(host, port, REMOVE_FIREFOX_VERIFY_COMMAND, timeout=30)
            logger.info(
                "Firefox removal verification: %s", result.get("output", "").strip()
            )

        if args.enable_sshd:
            logger.info("Installing openssh-server and enabling sshd on :22...")
            result = run_in_vm(host, port, ENABLE_SSHD_COMMANDS, timeout=240)
            logger.info("sshd enable result: %s", str(result.get("output", ""))[-500:])
            if result.get("returncode", 1) != 0:
                logger.error("sshd enable failed: %s", result.get("error", ""))
                sys.exit(1)

        if not args.skip_gimp_cache_warm:
            logger.info(
                "Warming persistent GIMP first-run caches in the image "
                "(timeout %.1fs)...",
                args.gimp_cache_timeout_s,
            )
            result = warm_gimp_first_run_caches(
                host, port, timeout_s=args.gimp_cache_timeout_s
            )
            logger.info(
                "GIMP cache warm result: %s",
                str(result.get("output", "") or result)[-500:],
            )

        # Sync filesystem
        logger.info("Syncing guest filesystem...")
        result = run_in_vm(host, port, f"echo '{PASSWORD}' | sudo -S sync", timeout=30)
        require_vm_success(result, "guest filesystem sync")
        time.sleep(2)

        # Shut down guest cleanly so QEMU flushes writes to qcow2
        logger.info("Shutting down guest OS...")
        try:
            shutdown_result = run_in_vm(
                host, port, f"echo '{PASSWORD}' | sudo -S shutdown -h now", timeout=5
            )
            require_vm_success(shutdown_result, "guest shutdown request")
        except requests.RequestException as exc:
            # The HTTP connection normally drops while systemd powers off.
            logger.info("Guest shutdown disconnected HTTP as expected: %s", exc)
        logger.info("Waiting for verified guest/container shutdown...")
        wait_for_clean_provider_shutdown(provider, timeout_s=60)

        # CRITICAL: container creates /boot.qcow2 as an overlay with
        # /System.qcow2 as backing. All writes went to the overlay. We
        # copy only after the Singularity/QEMU process has exited. Calling
        # stop_emulator first would delete this overlay.
        overlay_dir = getattr(provider, "_overlay_dir", None)
        if not overlay_dir:
            raise RuntimeError("No _overlay_dir; refusing bake without boot.qcow2")
        else:
            overlay_copy_dir = tempfile.mkdtemp(
                prefix="osworld-bake-overlay-", dir="/tmp"
            )
            atexit.register(shutil.rmtree, overlay_copy_dir, True)
            saved_overlay = os.path.join(overlay_copy_dir, "boot.qcow2")
            src_overlay = os.path.join(overlay_dir, "upper", "boot.qcow2")
            if os.path.isfile(src_overlay):
                shutil.copy2(src_overlay, saved_overlay)
                logger.info(
                    "Copied overlay to %s (%.1f MB)",
                    saved_overlay,
                    os.path.getsize(saved_overlay) / 1e6,
                )
            else:
                saved_overlay = None
                raise RuntimeError(
                    f"Overlay not found at {src_overlay}; refusing incomplete bake"
                )

    # Commit AFTER stop_emulator so /System.qcow2 has no writer/lock holder.
    if "saved_overlay" in locals() and saved_overlay:
        validate_overlay_backing(saved_overlay, vm_path)

        # Close the check/commit race as far as local processes are concerned.
        assert_vm_image_not_open(vm_path)

        commit_cmd = build_qemu_commit_command(vm_path, saved_overlay)
        logger.info("Committing: %s", " ".join(commit_cmd))
        r = subprocess.run(commit_cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(
                f"qemu-img commit failed (rc={r.returncode}): {r.stderr.strip()}"
            )
        logger.info("qemu-img commit OK")
        os.remove(saved_overlay)
    else:
        raise RuntimeError("No saved boot.qcow2 overlay; target image was not updated")

    run_qemu_img_check(vm_path)
    source_final = os.stat(source_path)
    if not same_file_state(source_before, source_final):
        raise RuntimeError("source VM image changed during bake; refusing publication")

    with open(vm_path, "rb+") as candidate_file:
        os.fsync(candidate_file.fileno())
    logger.info("Hashing finalized candidate for portable integrity verification...")
    candidate_before_hash = os.stat(vm_path)
    candidate_sha256 = sha256_file(vm_path)
    candidate_after_hash = os.stat(vm_path)
    if not same_file_state(candidate_before_hash, candidate_after_hash):
        raise RuntimeError("candidate changed during SHA256; refusing publication")
    source_at_publication = os.stat(source_path)
    if not same_file_state(source_before, source_at_publication):
        raise RuntimeError("source VM image changed before publication; refusing bake")
    manifest_path = publish_verified_candidate(
        working=vm_path,
        output=output_path,
        source_path=source_path,
        source_stat=source_at_publication,
        packages=args.packages,
        qga_service_verified=qga_service_verified,
        candidate_sha256=candidate_sha256,
    )
    os.unlink(vm_path)
    logger.info("Done! Verified candidate published: %s", output_path)
    logger.info("Bake provenance published: %s", manifest_path)
    logger.info("Source image unchanged: %s", source_path)


if __name__ == "__main__":
    run_with_sigterm_guard(main)
