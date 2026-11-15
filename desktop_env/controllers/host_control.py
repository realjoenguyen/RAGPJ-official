"""Out-of-band guest service controls used by diagnostics."""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import time

logger = logging.getLogger(__name__)

_SSH_OPTIONS = [
    "-o",
    "BatchMode=no",
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "LogLevel=ERROR",
]


def _guest_ssh_command(
    vm_ip: str,
    ssh_port: int,
    remote: str,
    *,
    connect_timeout_s: float = 5.0,
) -> list[str]:
    return [
        "sshpass",
        "-p",
        "password",
        "ssh",
        "-p",
        str(ssh_port),
        *_SSH_OPTIONS,
        "-o",
        f"ConnectTimeout={max(1, int(connect_timeout_s))}",
        f"user@{vm_ip}",
        remote,
    ]


def _guest_http_control_script(action: str) -> str:
    if action not in {"restart", "stop", "start"}:
        raise ValueError(f"unsupported guest HTTP service action: {action!r}")
    return f"""
set +e
LOG=/tmp/osworld_server_restart.log
have_unit() {{
  systemctl list-unit-files "$1" 2>/dev/null | awk '{{print $1}}' | grep -Fxq "$1"
}}
control_unit_async() {{
  UNIT="$1"
  ACTION="$2"
  echo password | sudo -S timeout 3s systemctl --no-block "$ACTION" "$UNIT" >>"$LOG" 2>&1
  return $?
}}
kill_http_processes() {{
  echo password | sudo -S pkill -TERM -f '^/usr/bin/python3? /home/user/server/main\\.py$' >>"$LOG" 2>&1 || true
  sleep 0.2
  echo password | sudo -S pkill -KILL -f '^/usr/bin/python3? /home/user/server/main\\.py$' >>"$LOG" 2>&1 || true
}}
UNIT=""
if have_unit osworld.service; then
  UNIT=osworld.service
elif have_unit osworld_server.service; then
  UNIT=osworld_server.service
fi

if [ "{action}" = "stop" ]; then
  if [ -n "$UNIT" ]; then
    echo password | sudo -S timeout 2s systemctl --no-block stop "$UNIT" >>"$LOG" 2>&1 || true
    echo password | sudo -S timeout 2s systemctl kill --kill-who=all --signal=TERM "$UNIT" >>"$LOG" 2>&1 || true
    sleep 0.2
    echo password | sudo -S timeout 2s systemctl kill --kill-who=all --signal=KILL "$UNIT" >>"$LOG" 2>&1 || true
  fi
  kill_http_processes
  exit 0
fi

if [ -n "$UNIT" ]; then
  control_unit_async "$UNIT" {action}
  exit $?
fi

if [ "{action}" = "start" ]; then
  echo "no osworld systemd unit found; starting /home/user/server/main.py directly" >>"$LOG"
  nohup bash -lc 'cd /home/user && export DISPLAY=:0 XAUTHORITY=/home/user/.Xauthority; exec /usr/bin/python /home/user/server/main.py' >>"$LOG" 2>&1 &
  exit 0
fi

echo "no osworld systemd unit found; restarting /home/user/server/main.py directly" >>"$LOG"
kill_http_processes
nohup bash -lc 'cd /home/user && export DISPLAY=:0 XAUTHORITY=/home/user/.Xauthority; exec /usr/bin/python /home/user/server/main.py' >>"$LOG" 2>&1 &
exit 0
""".strip()


def _control_guest_http_server(
    vm_ip: str,
    ssh_port: int,
    *,
    action: str,
    context: str,
    wait_s: float = 0.0,
) -> bool:
    if action not in {"restart", "stop", "start"}:
        raise ValueError(f"unsupported guest HTTP service action: {action!r}")
    if not shutil.which("sshpass"):
        logger.info(
            "Guest HTTP %s skipped for %s: sshpass not installed", action, context
        )
        return False

    script = _guest_http_control_script(action)
    remote = f"bash -lc {shlex.quote(script)}"
    cmd = _guest_ssh_command(vm_ip, int(ssh_port), remote)
    logger.info(
        "Guest HTTP %s requested for %s on %s:%s", action, context, vm_ip, ssh_port
    )
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except Exception as exc:
        logger.warning("Guest HTTP %s failed for %s: %s", action, context, exc)
        return False
    if result.returncode != 0:
        logger.warning(
            "Guest HTTP %s failed for %s rc=%s stderr=%r",
            action,
            context,
            result.returncode,
            (result.stderr or "")[-300:],
        )
        return False
    if wait_s > 0:
        time.sleep(float(wait_s))
    return True


def restart_guest_http_server(
    vm_ip: str,
    ssh_port: int,
    *,
    context: str = "",
    wait_s: float = 0.0,
) -> bool:
    return _control_guest_http_server(
        vm_ip,
        ssh_port,
        action="restart",
        context=context,
        wait_s=wait_s,
    )


def stop_guest_http_server(
    vm_ip: str,
    ssh_port: int,
    *,
    context: str = "",
) -> bool:
    return _control_guest_http_server(
        vm_ip,
        ssh_port,
        action="stop",
        context=context,
        wait_s=0.0,
    )


def start_guest_http_server(
    vm_ip: str,
    ssh_port: int,
    *,
    context: str = "",
    wait_s: float = 0.0,
) -> bool:
    return _control_guest_http_server(
        vm_ip,
        ssh_port,
        action="start",
        context=context,
        wait_s=wait_s,
    )
