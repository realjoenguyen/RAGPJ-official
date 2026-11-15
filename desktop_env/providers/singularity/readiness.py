"""
VM readiness and in-guest package checks for the Singularity provider.
"""

import logging
import os
from pathlib import Path
import time

import requests

from desktop_env.qga_policy import qga_allowed_for_current_mode
from desktop_env.providers.singularity.constants import (
    READINESS_CONNECT_TIMEOUT,
    READINESS_READ_TIMEOUT,
RETRY_INTERVAL,
)


logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")
_MAX_EARLY_EXIT_STDERR_BYTES = 64 * 1024


def _short_log_value(value, limit: int = 1000) -> str:
    return str(value or "")[:limit]


def _package_install_failure_detail(response, payload: dict) -> str:
    details = [
        f"status={response.status_code}",
        f"returncode={payload.get('returncode')}",
    ]
    has_payload_detail = False
    for key in ("message", "output", "error"):
        value = _short_log_value(payload.get(key))
        if value:
            details.append(f"{key}={value}")
            has_payload_detail = True
    if not has_payload_detail:
        body = _short_log_value(getattr(response, "text", ""))
        if body:
            details.append(f"body={body}")
    return " ".join(details)


class ReadinessMixin:
    """HTTP readiness checks against the OSWorld server inside the VM."""

    def _host_for_requests(self) -> str:
        """Host for HTTP requests (e.g. localhost or remote host if running via SSH)."""
        return os.environ.get("SINGULARITY_REMOTE_HOST", "localhost")

    def _ensure_guest_writable(self) -> None:
        """Reject VMs whose guest filesystem cannot support setup uploads."""
        host = self._host_for_requests()
        url = f"http://{host}:{self.server_port}/execute"
        try:
            request_timeout = max(
                5,
                int(float(os.environ.get("SINGULARITY_GUEST_WRITABLE_TIMEOUT", "20"))),
            )
        except (TypeError, ValueError):
            request_timeout = 20

        cmd = r"""
python3 - <<'PY'
import os
import tempfile

paths = [tempfile.gettempdir(), "/home/user"]
desktop = "/home/user/Desktop"
os.makedirs(desktop, exist_ok=True)
paths.append(desktop)

for path in paths:
    fd = None
    probe = None
    try:
        fd, probe = tempfile.mkstemp(prefix=".osworld-write-check-", dir=path)
        os.write(fd, b"ok")
    finally:
        if fd is not None:
            os.close(fd)
        if probe and os.path.exists(probe):
            os.unlink(probe)
print("guest-write-ok")
PY
"""
        last_detail = "no response"
        for attempt in range(3):
            try:
                response = requests.post(
                    url,
                    json={
                        "command": cmd,
                        "shell": True,
                        "timeout": request_timeout,
                    },
                    timeout=request_timeout,
                )
                try:
                    payload = response.json()
                except Exception:
                    payload = {}
                if response.status_code == 200 and payload.get("returncode") == 0:
                    logger.info("VM guest writable check OK")
                    return
                last_detail = (
                    f"status={response.status_code} "
                    f"returncode={payload.get('returncode')} "
                    f"output={str(payload.get('output', ''))[:1000]} "
                    f"error={str(payload.get('error', ''))[:1000]}"
                )
            except Exception as exc:
                last_detail = str(exc)

            if attempt < 2:
                logger.info(
                    "VM guest writable check attempt %d/3 failed: %s; retrying",
                    attempt + 1,
                    last_detail,
                )
                time.sleep(2)

        raise RuntimeError(
            f"Guest filesystem is not writable after HTTP readiness: {last_detail}"
        )

    def _wait_for_vm_ready(self, timeout: int = 120):
        """Wait for VM to be ready by checking the cheap platform endpoint.

        Default timeout is 120 seconds to avoid hanging too long when the
        Singularity VM fails to boot correctly.
        """
        start_time = time.time()
        host = self._host_for_requests()
        check_count = 0

        def check_platform():
            try:
                response = requests.get(
                    f"http://{host}:{self.server_port}/platform",
                    timeout=(READINESS_CONNECT_TIMEOUT, READINESS_READ_TIMEOUT),
                )
                return response.status_code == 200
            except Exception:
                return False

        while time.time() - start_time < timeout:
            # If the Singularity container process has exited, surface its stderr
            # immediately instead of waiting for the full timeout.
            if self._process is not None and self._process.poll() is not None:
                stderr = ""
                try:
                    if self._process.stderr:
                        stderr_bytes = self._process.stderr.read()  # type: ignore[arg-type]
                        stderr = (
                            stderr_bytes.decode("utf-8", errors="replace")
                            if isinstance(stderr_bytes, bytes)
                            else str(stderr_bytes)
                        )
                except Exception:
                    pass
                stderr_path = getattr(self, "_qemu_stderr_path", None)
                if not stderr and stderr_path:
                    try:
                        data = Path(stderr_path).read_bytes()
                        if len(data) > _MAX_EARLY_EXIT_STDERR_BYTES:
                            data = data[-_MAX_EARLY_EXIT_STDERR_BYTES:]
                        stderr = data.decode("utf-8", errors="replace")
                    except Exception:
                        pass
                stderr_location = (
                    f" (persistent stderr: {stderr_path})" if stderr_path else ""
                )
                logger.error(
                    "Singularity VM process exited while waiting for readiness "
                    "(server_port=%s, exit_code=%s)%s. Stderr:\n%s",
                    self.server_port,
                    self._process.returncode,
                    stderr_location,
                    stderr,
                )
                raise TimeoutError(
                    "Singularity VM process exited before becoming ready"
                )

            if check_platform():
                self._ensure_guest_writable()
                elapsed = time.time() - start_time
                logger.info(
                    "Singularity VM became ready (/platform endpoint OK) after %.1f seconds",
                    elapsed,
                )
                return True

            check_count += 1
            if check_count == 1 or check_count % 10 == 0:
                logger.info(
                    "Checking if virtual machine is ready... (attempt %d)",
                    check_count,
                )
            time.sleep(RETRY_INTERVAL)

        logger.error(
            "Timeout waiting for Singularity VM readiness on port %s after %.1fs",
            self.server_port,
            time.time() - start_time,
        )
        raise TimeoutError("VM failed to become ready within timeout period")

    def _ensure_vm_packages(self) -> None:
        """Install and validate required guest packages (once per boot)."""
        host = self._host_for_requests()
        url = f"http://{host}:{self.server_port}/execute"
        try:
            apt_lock_wait_s = max(
                0, int(float(os.environ.get("OSWORLD_APT_LOCK_WAIT_S", "120")))
            )
        except (TypeError, ValueError):
            apt_lock_wait_s = 120
        request_timeout = max(120, apt_lock_wait_s + 120)
        packages = ["xdotool", "xclip"]
        qga_enabled = qga_allowed_for_current_mode() and os.environ.get(
            "OSWORLD_ENABLE_QGA", "0"
        ).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
            "y",
        }
        if qga_enabled:
            packages.append("qemu-guest-agent")

        package_list = " ".join(packages)
        cmd = f"""
set -u
apt_lock_wait_s={apt_lock_wait_s}
packages="{package_list}"
wait_for_apt_locks() {{
  start=$(date +%s)
  lock_files="/var/lib/apt/lists/lock /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/cache/apt/archives/lock"
  while true; do
    holders=""
    if command -v fuser >/dev/null 2>&1; then
      for lock_file in $lock_files; do
        if [ -e "$lock_file" ]; then
          lock_pids="$(echo 'password' | sudo -S fuser "$lock_file" 2>/dev/null || true)"
          if [ -n "$lock_pids" ]; then
            holders="${{holders}}
$lock_file $lock_pids"
          fi
        fi
      done
    else
      return 0
    fi
    if [ -z "$holders" ]; then
      return 0
    fi
    now=$(date +%s)
    if [ $((now - start)) -ge "$apt_lock_wait_s" ]; then
      echo "apt locks still held after ${{apt_lock_wait_s}}s:" >&2
      echo "$holders" >&2
      return 1
    fi
    echo "waiting for apt locks:" >&2
    echo "$holders" | head -5 >&2
    sleep 3
  done
}}
apt_get() {{
  wait_for_apt_locks || return 1
  echo 'password' | sudo -S DEBIAN_FRONTEND=noninteractive \
    apt-get -o DPkg::Lock::Timeout="$apt_lock_wait_s" "$@"
}}
missing=""
for pkg in $packages; do
  if ! dpkg -s "$pkg" >/dev/null 2>&1; then
    missing="$missing $pkg"
  fi
done
resolve_guest_executable() {{
  name="$1"
  candidate="/usr/bin/$name"
  if [ -x "$candidate" ]; then
    printf '%s\\n' "$candidate"
    return 0
  fi
  candidate="$(command -v "$name" 2>/dev/null || true)"
  if [ -n "$candidate" ] && [ -x "$candidate" ]; then
    printf '%s\\n' "$candidate"
    return 0
  fi
  return 1
}}
desktop_tools_probe() {{
  xdotool_path="$(resolve_guest_executable xdotool || true)"
  xclip_path="$(resolve_guest_executable xclip || true)"
  if [ -z "$xdotool_path" ] || [ -z "$xclip_path" ]; then
    return 1
  fi
  "$xdotool_path" version >/dev/null 2>&1 || return 1
  "$xclip_path" -version >/dev/null 2>&1 || return 1
  return 0
}}
repair=""
if ! desktop_tools_probe; then
  for pkg in xdotool xclip; do
    if dpkg -s "$pkg" >/dev/null 2>&1; then
      repair="$repair $pkg"
    fi
  done
fi
if [ -n "$missing" ] || [ -n "$repair" ]; then
  installed=0
  for attempt in 1 2 3; do
    if apt_get update -qq \
      && {{ [ -z "$missing" ] || apt_get install -y -qq $missing; }} \
      && {{ [ -z "$repair" ] || apt_get install -y -qq --reinstall $repair; }}
    then
      installed=1
      break
    fi
    sleep 5
  done
  if [ "$installed" != "1" ]; then
    echo "failed to install or repair packages:$missing$repair" >&2
    exit 10
  fi
fi
for pkg in $packages; do
  if ! dpkg -s "$pkg" >/dev/null 2>&1; then
    echo "package still missing after install: $pkg" >&2
    exit 11
  fi
done
if ! desktop_tools_probe; then
  echo "guest xdotool/xclip resolution or version probe failed after package repair" >&2
  exit 14
fi
"""
        if qga_enabled:
            cmd += """
if [ ! -e /dev/virtio-ports/org.qemu.guest_agent.0 ]; then
  echo "qemu guest agent virtio port is missing" >&2
  exit 12
fi
qga_ready=0
if pgrep -x qemu-ga >/dev/null 2>&1; then
  qga_ready=1
else
  echo 'password' | sudo -S systemctl start qemu-guest-agent \
    || echo 'password' | sudo -S service qemu-guest-agent start \
    || echo 'password' | sudo -S /usr/sbin/qemu-ga -d \
    || true
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if pgrep -x qemu-ga >/dev/null 2>&1; then
      qga_ready=1
      break
    fi
    sleep 0.5
  done
fi
if [ "$qga_ready" != "1" ]; then
  echo "qemu-ga is not running after start attempt" >&2
  systemctl status qemu-guest-agent --no-pager -l >&2 || true
  exit 13
fi
"""
        cmd += f'echo "packages-ready: {package_list}"\n'
        last_detail = "no response"
        for attempt in range(3):
            try:
                r = requests.post(
                    url,
                    json={
                        "command": cmd,
                        "shell": True,
                        "timeout": request_timeout,
                    },
                    timeout=request_timeout,
                )
                try:
                    payload = r.json()
                except Exception:
                    payload = {}
                returncode = payload.get("returncode")
                if r.status_code == 200 and returncode == 0:
                    logger.info("VM packages OK (%s)", package_list)
                    return
                detail = _package_install_failure_detail(r, payload)
                last_detail = detail
                if attempt < 2:
                    logger.info(
                        "VM package install attempt %d/3 returned %s; retrying",
                        attempt + 1,
                        detail,
                    )
                else:
                    logger.error(
                        "VM package readiness failed after 3 attempts: %s",
                        detail,
                    )
            except Exception as e:
                last_detail = str(e)
                if attempt < 2:
                    logger.info(
                        "Failed to ensure VM packages (attempt %d/3): %s; retrying",
                        attempt + 1,
                        e,
                    )
                else:
                    logger.error(
                        "VM package readiness failed after 3 attempts: %s", e
                    )
            if attempt < 2:
                time.sleep(5)

        raise RuntimeError(
            f"VM package readiness failed after 3 attempts: {last_detail}"
        )
