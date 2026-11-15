import json
import logging
import os
import socket
import subprocess
import telnetlib
import time
from typing import Any, Dict, Optional

import requests

from desktop_env.qga_policy import qga_allowed_for_current_mode
from desktop_env.controllers.python_utils import _JSON_HEADERS

logger = logging.getLogger("desktopenv.pycontroller")


class PythonDiagnosticsMixin:
    _OOM_LOG_LINE_MAX_CHARS = 500
    _OOM_LOG_EXCERPT_MAX_CHARS = 1200

    _http: requests.Session
    _last_guest_memory_snapshot: Optional[Dict[str, Any]]
    _qemu_monitor_port: Optional[int]
    _qemu_qmp_port: Optional[int]
    _qemu_monitor_ssh_host: Optional[str]
    _qemu_snapshot_mgr: Any
    _vm_host: Optional[str]
    guest_memory_low_mb: float
    guest_memory_timeout: float
    http_server: str
    log_guest_memory_each_step: bool

    @staticmethod
    def _build_execute_payload(
        command: Any,
        *,
        shell: bool = False,
        server_timeout_s: Optional[float] = None,
    ) -> str:
        raise NotImplementedError

    @staticmethod
    def _guest_memory_probe_script() -> str:
        return r"""
import json
import os
import platform
import shutil
import subprocess
import time

result = {"timestamp": time.time(), "platform": platform.system()}

try:
    if platform.system() == "Linux" and os.path.exists("/proc/meminfo"):
        meminfo = {}
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if ":" not in line:
                    continue
                key, value = line.split(":", 1)
                token = value.strip().split()[0] if value.strip() else "0"
                try:
                    meminfo[key] = int(token)
                except Exception:
                    continue

        total_kb = int(meminfo.get("MemTotal", 0))
        avail_kb = int(meminfo.get("MemAvailable", meminfo.get("MemFree", 0)))
        free_kb = int(meminfo.get("MemFree", 0))
        swap_total_kb = int(meminfo.get("SwapTotal", 0))
        swap_free_kb = int(meminfo.get("SwapFree", 0))
        swap_used_kb = max(0, swap_total_kb - swap_free_kb)
        used_kb = max(0, total_kb - avail_kb)

        result["mem_total_mb"] = round(total_kb / 1024.0, 1)
        result["mem_used_mb"] = round(used_kb / 1024.0, 1)
        result["mem_available_mb"] = round(avail_kb / 1024.0, 1)
        result["mem_free_mb"] = round(free_kb / 1024.0, 1)
        result["swap_total_mb"] = round(swap_total_kb / 1024.0, 1)
        result["swap_used_mb"] = round(swap_used_kb / 1024.0, 1)
        if total_kb > 0:
            result["mem_used_percent"] = round((used_kb * 100.0) / total_kb, 1)

        pressure_path = "/proc/pressure/memory"
        if os.path.exists(pressure_path):
            with open(pressure_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    tokens = line.strip().split()
                    if not tokens:
                        continue
                    prefix = tokens[0]
                    for token in tokens[1:]:
                        if "=" not in token:
                            continue
                        key, value = token.split("=", 1)
                        if key == "total":
                            try:
                                result[f"psi_memory_{prefix}_{key}"] = int(value)
                            except Exception:
                                pass
                        else:
                            try:
                                result[f"psi_memory_{prefix}_{key}"] = float(value)
                            except Exception:
                                pass

        oom_excerpt = []
        oom_commands = [
            [
                "/bin/sh",
                "-lc",
                "journalctl -k --no-pager -n 200 2>/dev/null | grep -Ei 'out of memory|oom-killer|killed process' | tail -n 10 || true",
            ],
            [
                "/bin/sh",
                "-lc",
                "grep -Ei 'out of memory|oom-killer|killed process' /var/log/kern.log /var/log/syslog 2>/dev/null | tail -n 10 || true",
            ],
            [
                "/bin/sh",
                "-lc",
                "dmesg 2>/dev/null | grep -Ei 'out of memory|oom-killer|killed process' | tail -n 10 || true",
            ],
        ]
        for cmd in oom_commands:
            try:
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=2,
                )
                lines = [
                    line.strip()
                    for line in (proc.stdout or "").splitlines()
                    if line.strip()
                ]
                if lines:
                    oom_excerpt = lines[-10:]
                    break
            except Exception:
                continue
        if oom_excerpt:
            result["oom_log_excerpt"] = oom_excerpt

        ps_binary = shutil.which("ps")
        if ps_binary:
            try:
                proc = subprocess.run(
                    [ps_binary, "-eo", "pid,rss,pcpu,pmem,comm", "--sort=-rss"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=2,
                )
                top_rss = []
                for line in (proc.stdout or "").splitlines()[1:6]:
                    parts = line.split(None, 4)
                    if len(parts) != 5:
                        continue
                    pid, rss_kb, pcpu, pmem, comm = parts
                    try:
                        top_rss.append(
                            {
                                "pid": int(pid),
                                "rss_mb": round(int(rss_kb) / 1024.0, 1),
                                "pcpu": float(pcpu),
                                "pmem": float(pmem),
                                "comm": comm,
                            }
                        )
                    except Exception:
                        continue
                if top_rss:
                    result["top_rss"] = top_rss
            except Exception as exc:
                result["top_rss_error"] = str(exc)
except Exception as exc:
    result["probe_error"] = str(exc)

print(json.dumps(result, sort_keys=True))
"""

    @staticmethod
    def _guest_memory_summary(snapshot: Dict[str, Any]) -> str:
        total = snapshot.get("mem_total_mb")
        used = snapshot.get("mem_used_mb")
        available = snapshot.get("mem_available_mb")
        pct = snapshot.get("mem_used_percent")
        swap_used = snapshot.get("swap_used_mb")
        swap_total = snapshot.get("swap_total_mb")
        psi = snapshot.get("psi_memory_some_avg10")

        parts = []
        if used is not None and total is not None:
            if pct is not None:
                parts.append(f"used={used:.1f}MB/{total:.1f}MB ({pct:.1f}%)")
            else:
                parts.append(f"used={used:.1f}MB/{total:.1f}MB")
        if available is not None:
            parts.append(f"available={available:.1f}MB")
        if swap_used is not None and swap_total is not None:
            parts.append(f"swap={swap_used:.1f}/{swap_total:.1f}MB")
        if psi is not None:
            parts.append(f"psi_some_avg10={psi:.2f}")
        return ", ".join(parts) if parts else "<guest memory snapshot unavailable>"

    @staticmethod
    def _compact_text(text: str, max_chars: int) -> str:
        if len(text) <= max_chars:
            return text

        omitted = len(text) - max_chars
        suffix = f"... [truncated {omitted} chars]"
        if len(suffix) >= max_chars:
            return text[:max_chars]
        return text[: max_chars - len(suffix)] + suffix

    @classmethod
    def _compact_oom_log_line(cls, line: str) -> str:
        return cls._compact_text(line, cls._OOM_LOG_LINE_MAX_CHARS)

    @classmethod
    def _normalize_oom_log_excerpt(cls, lines: Any) -> list[str]:
        if not isinstance(lines, list):
            return []

        normalized = []
        for line in lines:
            if not isinstance(line, str):
                continue
            line = line.strip()
            if not line:
                continue
            lowered = line.lower()
            if "qemu-ga:" in lowered and "guest-exec called" in lowered:
                continue
            normalized.append(cls._compact_oom_log_line(line))
        return normalized

    @classmethod
    def _format_oom_log_excerpt(cls, lines: Any) -> str:
        text = " | ".join(cls._normalize_oom_log_excerpt(lines))
        return cls._compact_text(text, cls._OOM_LOG_EXCERPT_MAX_CHARS)

    def _normalize_guest_memory_snapshot(
        self, snapshot: Dict[str, Any], context: str
    ) -> Dict[str, Any]:
        oom_excerpt = snapshot.get("oom_log_excerpt")
        if isinstance(oom_excerpt, list):
            normalized_oom_excerpt = self._normalize_oom_log_excerpt(oom_excerpt)
            if normalized_oom_excerpt:
                snapshot["oom_log_excerpt"] = normalized_oom_excerpt
            else:
                snapshot.pop("oom_log_excerpt", None)
        snapshot["context"] = context
        self._last_guest_memory_snapshot = snapshot
        return snapshot

    @staticmethod
    def _format_top_rss(snapshot: Dict[str, Any]) -> str:
        entries = snapshot.get("top_rss")
        if not isinstance(entries, list) or not entries:
            return "<top RSS unavailable>"

        formatted = []
        for entry in entries[:3]:
            if not isinstance(entry, dict):
                continue
            comm = entry.get("comm", "?")
            rss_mb = entry.get("rss_mb")
            pid = entry.get("pid")
            if rss_mb is None or pid is None:
                continue
            formatted.append(f"{comm}(pid={pid}, rss={rss_mb:.1f}MB)")
        return ", ".join(formatted) if formatted else "<top RSS unavailable>"

    @staticmethod
    def _env_flag(name: str, default: bool = False) -> bool:
        raw = os.getenv(name)
        if raw is None:
            return default
        return raw.strip().lower() in {"1", "true", "yes", "on", "y"}

    def _qga_python_output(
        self,
        script: str,
        *,
        timeout: float,
        context: str,
    ) -> tuple[bool, Optional[str]]:
        """Return (handled, stdout) for a best-effort QGA diagnostic probe."""
        if not qga_allowed_for_current_mode():
            return False, None
        if not self._env_flag("OSWORLD_QGA_EXECUTE_FIRST", False):
            return False, None
        qga = getattr(self, "_qga_client", None)
        if qga is None:
            return False, None
        try:
            result = qga.execute_python(script, timeout=timeout)
            if int(result.get("returncode", 0)) != 0:
                logger.warning(
                    "QGA diagnostic probe failed for %s: rc=%s stderr=%r",
                    context,
                    result.get("returncode"),
                    (result.get("error") or "")[-500:],
                )
                return self._env_flag("OSWORLD_QGA_STRICT", False), None
            return True, result.get("output") or ""
        except Exception as e:
            logger.warning("QGA diagnostic probe failed for %s: %s", context, e)
            return self._env_flag("OSWORLD_QGA_STRICT", False), None

    def _is_low_memory_snapshot(self, snapshot: Dict[str, Any]) -> bool:
        available = snapshot.get("mem_available_mb")
        if available is None:
            return False
        try:
            return float(available) <= self.guest_memory_low_mb
        except Exception:
            return False

    def get_guest_memory_snapshot(self, context: str) -> Optional[Dict[str, Any]]:
        qga_handled, qga_output = self._qga_python_output(
            self._guest_memory_probe_script(),
            timeout=self.guest_memory_timeout,
            context=f"guest-memory:{context}",
        )
        if qga_output is not None:
            try:
                snapshot = json.loads(qga_output.strip())
                if isinstance(snapshot, dict):
                    return self._normalize_guest_memory_snapshot(snapshot, context)
                logger.warning(
                    "QGA guest memory probe returned non-dict output for %s: %r",
                    context,
                    snapshot,
                )
            except Exception as e:
                logger.warning(
                    "QGA guest memory probe parse failed for %s: %s", context, e
                )
        if qga_handled:
            return None

        payload = self._build_execute_payload(
            ["python", "-c", self._guest_memory_probe_script()]
        )
        try:
            response = self._http.post(
                self.http_server + "/execute",
                headers=_JSON_HEADERS,
                data=payload,
                timeout=self.guest_memory_timeout,
            )
            if response.status_code != 200:
                logger.warning(
                    "Guest memory probe failed for %s. Status code: %d",
                    context,
                    response.status_code,
                )
                return None
            probe_result = response.json()
            output = (probe_result.get("output") or "").strip()
            if not output:
                logger.warning(
                    "Guest memory probe returned empty output for %s", context
                )
                return None
            snapshot = json.loads(output)
            if not isinstance(snapshot, dict):
                logger.warning(
                    "Guest memory probe returned non-dict output for %s: %r",
                    context,
                    snapshot,
                )
                return None
            return self._normalize_guest_memory_snapshot(snapshot, context)
        except Exception as e:
            logger.warning("Guest memory probe failed for %s: %s", context, e)
            return None

    @staticmethod
    def _guest_cpu_io_probe_script() -> str:
        """Guest-side probe for CPU / I/O / PSI snapshot."""
        return r"""
import json, os, subprocess, time

result = {"ts": time.time()}

# loadavg
try:
    with open("/proc/loadavg") as f:
        result["loadavg"] = f.read().strip().split()[:3]
except Exception as e:
    result["loadavg_err"] = str(e)

# PSI cpu + io (some avg10)
for kind in ("cpu", "io"):
    p = f"/proc/pressure/{kind}"
    if not os.path.exists(p):
        continue
    try:
        with open(p) as f:
            for line in f:
                if line.startswith("some"):
                    for tok in line.split()[1:]:
                        if "=" in tok:
                            k, v = tok.split("=", 1)
                            if k == "avg10":
                                result[f"psi_{kind}_some_avg10"] = float(v)
                                break
                    break
    except Exception as e:
        result[f"psi_{kind}_err"] = str(e)

# /proc/stat delta (us/sy/id/wa) over 300ms window
def _read_stat():
    with open("/proc/stat") as f:
        line = f.readline()
    parts = line.split()[1:]
    return [int(x) for x in parts[:8]]

try:
    s1 = _read_stat()
    time.sleep(0.3)
    s2 = _read_stat()
    delta = [b - a for a, b in zip(s1, s2)]
    total = sum(delta) or 1
    us, ni, sy, idle, iowait, irq, soft, steal = (delta + [0]*8)[:8]
    result["cpu_pct_user"] = round(100 * (us + ni) / total, 1)
    result["cpu_pct_sys"]  = round(100 * (sy + irq + soft) / total, 1)
    result["cpu_pct_idle"] = round(100 * idle / total, 1)
    result["cpu_pct_iowait"] = round(100 * iowait / total, 1)
    result["cpu_pct_steal"] = round(100 * steal / total, 1)
except Exception as e:
    result["cpu_err"] = str(e)

# Top 5 CPU-using processes
try:
    out = subprocess.run(
        ["ps", "-eo", "pcpu,pmem,pid,comm", "--sort=-pcpu"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=2,
    ).stdout or ""
    lines = out.splitlines()[1:6]
    top = []
    for ln in lines:
        parts = ln.split(None, 3)
        if len(parts) == 4:
            top.append({"pcpu": float(parts[0]), "pid": int(parts[2]), "comm": parts[3]})
    result["top_cpu"] = top
except Exception as e:
    result["top_err"] = str(e)

print(json.dumps(result))
"""

    @staticmethod
    def _strip_hmp_ansi(text: str) -> str:
        import re

        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
        text = re.sub(r"[\x08\x7f]", "", text)
        text = re.sub(r" +", " ", text)
        return text.strip()

    @classmethod
    def _compact_hmp_info_status(cls, raw: str) -> str:
        """Extract the useful status line from a noisy HMP `info status` reply."""
        import re

        text = cls._strip_hmp_ansi(raw)
        text = re.sub(r"\(qemu\)\s*", " ", text)

        match = re.search(r"(VM status:\s*[^\r\n]+)", text)
        if match:
            compact = " ".join(match.group(1).split())
        else:
            lines = []
            for line in text.splitlines():
                line = " ".join(line.split())
                if not line or line == "info status":
                    continue
                lines.append(line)
            compact = " ".join(lines)
            if compact.startswith("info status "):
                compact = compact[len("info status ") :]

        if len(compact) > 400:
            compact = compact[:400] + "…"
        return compact

    def _snapshot_mgr_info_status(self, kind: str) -> Dict[str, Any]:
        mgr = self._qemu_snapshot_mgr
        if mgr is None:
            return {}
        try:
            try:
                raw = mgr.info_status(timeout=5.0)
            except TypeError:
                raw = mgr.info_status()
            compact = self._compact_hmp_info_status(raw)
            return {
                "monitor_kind": kind,
                "monitor_info_status": compact,
            }
        except Exception as e:
            return {"monitor_err": f"{kind.lower()}_snapshot_mgr: {e}"}

    def _qemu_qmp_info_status(self) -> Dict[str, Any]:
        """Query VM run state via QMP, preferring the reusable snapshot manager."""
        if not getattr(self, "_qemu_qmp_port", None):
            return {}

        status = self._snapshot_mgr_info_status("QMP")
        if status:
            return status

        ensure_mgr = getattr(self, "_ensure_qemu_screenshot_manager", None)
        if not callable(ensure_mgr):
            return {"monitor_err": "qmp_manager_unavailable"}

        if not ensure_mgr():
            return {"monitor_err": "qmp_manager_unavailable"}

        status = self._snapshot_mgr_info_status("QMP")
        if status:
            return status
        return {"monitor_err": "qmp_manager_unavailable"}

    def _qemu_hmp_info_status(self, *, use_snapshot_mgr: bool = True) -> Dict[str, Any]:
        """One-shot HMP `info status` on the main VM (liveness vs Flask/guest hang).

        If this responds but HTTP to the guest does not, the guest OS or Flask is
        wedged; if this times out, QEMU or the monitor path is wedged/unreachable.

        When a QEMUSnapshotManager is wired up (GT-rollout mode), the probe is
        routed through its existing telnet connection — avoiding the single-client
        port contention that made every probe time out during GT-rollout runs.
        """
        # Fast path: use the snapshot manager's existing monitor connection
        if use_snapshot_mgr:
            status = self._snapshot_mgr_info_status("HMP")
            if status.get("monitor_info_status") is not None:
                return {"hmp_info_status": status["monitor_info_status"]}
            if status.get("monitor_err"):
                return {"hmp_err": status["monitor_err"]}

        # Fallback: open a one-shot telnet connection (non-GT-rollout runs)
        port = self._qemu_monitor_port
        if not port:
            return {}
        ssh_host = self._qemu_monitor_ssh_host
        if ssh_host in (None, "", "local"):
            ssh_host = None

        local_port = port
        tunnel_proc: Optional[subprocess.Popen] = None
        try:
            if ssh_host:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.bind(("127.0.0.1", 0))
                local_port = s.getsockname()[1]
                s.close()
                tunnel_proc = subprocess.Popen(
                    [
                        "ssh",
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        "StrictHostKeyChecking=no",
                        "-N",
                        "-L",
                        f"{local_port}:localhost:{port}",
                        ssh_host,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                deadline = time.time() + 6.0
                ready = False
                while time.time() < deadline:
                    if tunnel_proc.poll() is not None:
                        return {"hmp_err": "ssh_tunnel_exited"}
                    try:
                        with socket.create_connection(
                            ("127.0.0.1", local_port), timeout=0.25
                        ):
                            ready = True
                            break
                    except OSError:
                        time.sleep(0.05)
                if not ready:
                    return {"hmp_err": "ssh_tunnel_connect_timeout"}

            tn = telnetlib.Telnet("127.0.0.1", local_port, timeout=4.0)
            try:
                tn.read_until(b"(qemu) ", timeout=4.0)
                tn.write(b"info status\n")
                raw = tn.read_until(b"(qemu) ", timeout=4.0)
                compact = self._compact_hmp_info_status(
                    raw.decode("utf-8", errors="replace")
                )
                return {"hmp_info_status": compact}
            finally:
                try:
                    tn.close()
                except Exception:
                    pass
        except Exception as e:
            return {"hmp_err": str(e)}
        finally:
            if tunnel_proc is not None:
                try:
                    tunnel_proc.terminate()
                    tunnel_proc.wait(timeout=4)
                except Exception:
                    try:
                        tunnel_proc.kill()
                    except Exception:
                        pass

    def _qemu_monitor_info_status(self) -> Dict[str, Any]:
        """Query QEMU status, preferring QMP and falling back to HMP."""
        qmp = self._qemu_qmp_info_status()
        if qmp.get("monitor_info_status") is not None:
            return qmp
        qmp_err = qmp.get("monitor_err")

        hmp = self._qemu_hmp_info_status(use_snapshot_mgr=False)
        if hmp.get("hmp_info_status") is not None:
            result = {
                "monitor_kind": "HMP",
                "monitor_info_status": hmp["hmp_info_status"],
            }
            if qmp_err:
                result["fallback_note"] = f"QMP unavailable: {qmp_err}"
            return result

        errors = []
        if qmp_err:
            errors.append(f"qmp={qmp_err}")
        if hmp.get("hmp_err"):
            errors.append(f"hmp={hmp['hmp_err']}")
        if errors:
            return {"monitor_err": "; ".join(errors)}
        return {}

    def _host_side_diag(self) -> Dict[str, Any]:
        """Host-side snapshot: iostat delta, QEMU thread CPU breakdown, socket states."""
        import subprocess as _subprocess

        out: Dict[str, Any] = {}

        # Parse server host+port out of self.http_server (e.g. "http://gpu-node10:5000")
        try:
            netloc = self.http_server.split("://", 1)[1]
            host, _, port_s = netloc.partition(":")
            port = int(port_s) if port_s else 80
            out["target_host"] = host
            out["target_port"] = port
        except Exception:
            host, port = None, None

        # Find the main QEMU pid by matching -netdev hostfwd=tcp::<port>-:5000
        # (Only works when this process runs on the same host as QEMU; if vm_host
        # is set, the worker is usually remote and pgrep stays empty — use HMP probe.)
        qemu_pid = None
        if port is not None:
            if self._vm_host:
                out["pgrep_note"] = "skipped_remote_vm_host"
            else:
                try:
                    proc = _subprocess.run(
                        ["pgrep", "-af", "qemu-system-x86_64"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        timeout=2,
                    )
                    for line in (proc.stdout or "").splitlines():
                        if f"tcp::{port}-" in line:
                            qemu_pid = int(line.split(None, 1)[0])
                            break
                except Exception as e:
                    out["pgrep_err"] = str(e)
        out["qemu_pid"] = qemu_pid

        if qemu_pid is not None:
            # /proc/<pid>/stat: total CPU time for the process
            try:
                with open(f"/proc/{qemu_pid}/stat") as f:
                    s = f.read().split()
                # Fields: utime=14 stime=15 (after comm which can have spaces)
                rparen = next(
                    i for i in range(len(s) - 1, -1, -1) if s[i].endswith(")")
                )
                utime = int(s[rparen + 12])
                stime = int(s[rparen + 13])
                state = s[rparen + 1]  # R/S/D/Z/T
                out["qemu_utime"] = utime
                out["qemu_stime"] = stime
                out["qemu_state"] = state
            except Exception as e:
                out["qemu_stat_err"] = str(e)

            # /proc/<pid>/status: VmRSS, VmSwap, ctxt switches (swap/IO pressure)
            try:
                status_fields = {}
                with open(f"/proc/{qemu_pid}/status") as f:
                    for line in f:
                        k, _, v = line.partition(":")
                        k = k.strip()
                        if k in (
                            "VmRSS",
                            "VmSwap",
                            "voluntary_ctxt_switches",
                            "nonvoluntary_ctxt_switches",
                        ):
                            status_fields[k] = v.strip()
                out["qemu_vm_rss_kb"] = (
                    status_fields.get("VmRSS", "").split()[0]
                    if status_fields.get("VmRSS")
                    else None
                )
                out["qemu_vm_swap_kb"] = (
                    status_fields.get("VmSwap", "").split()[0]
                    if status_fields.get("VmSwap")
                    else None
                )
                out["qemu_ctxt_vol"] = status_fields.get("voluntary_ctxt_switches")
                out["qemu_ctxt_invol"] = status_fields.get("nonvoluntary_ctxt_switches")
            except Exception as e:
                out["qemu_status_err"] = str(e)

            # /proc/<pid>/io: disk IO counters (detect IO storm)
            try:
                io_fields = {}
                with open(f"/proc/{qemu_pid}/io") as f:
                    for line in f:
                        k, _, v = line.partition(":")
                        io_fields[k.strip()] = v.strip()
                out["qemu_read_bytes"] = io_fields.get("read_bytes")
                out["qemu_write_bytes"] = io_fields.get("write_bytes")
            except Exception as e:
                out["qemu_io_err"] = str(e)

            # Per-thread breakdown: which threads are vcpu vs iothread
            try:
                threads = []
                task_dir = f"/proc/{qemu_pid}/task"
                for tid in os.listdir(task_dir):
                    try:
                        with open(f"{task_dir}/{tid}/comm") as f:
                            comm = f.read().strip()
                        with open(f"{task_dir}/{tid}/stat") as f:
                            ts = f.read().split()
                        rp = next(
                            i for i in range(len(ts) - 1, -1, -1) if ts[i].endswith(")")
                        )
                        tu = int(ts[rp + 12])
                        tst = int(ts[rp + 13])
                        threads.append(
                            {"tid": int(tid), "comm": comm, "u": tu, "s": tst}
                        )
                    except Exception:
                        continue
                # Sort by total CPU, top 4
                threads.sort(key=lambda t: -(t["u"] + t["s"]))
                out["top_threads"] = threads[:4]
            except Exception as e:
                out["threads_err"] = str(e)

        # iostat delta over 1s (requires sysstat; fall back to /proc/diskstats)
        try:
            proc = _subprocess.run(
                ["iostat", "-x", "-y", "1", "1"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            lines = [
                ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()
            ]
            # Keep only device rows with non-zero util
            hot = []
            header_seen = False
            for ln in lines:
                if ln.startswith("Device"):
                    header_seen = True
                    continue
                if not header_seen:
                    continue
                parts = ln.split()
                if len(parts) < 2:
                    continue
                try:
                    util = float(parts[-1])
                except Exception:
                    continue
                if util > 1.0:
                    hot.append({"dev": parts[0], "util_pct": util})
            out["iostat_hot"] = hot
        except FileNotFoundError:
            out["iostat_err"] = "iostat_not_installed"
        except Exception as e:
            out["iostat_err"] = str(e)

        # Count FIN-WAIT-2 sockets toward the target port (stuck-close indicator)
        if port is not None:
            try:
                proc = _subprocess.run(
                    ["ss", "-tan", f"dport = :{port}"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=2,
                )
                fw2 = sum(
                    1 for ln in (proc.stdout or "").splitlines() if "FIN-WAIT-2" in ln
                )
                if fw2 > 0:
                    out["fin_wait2"] = fw2
            except Exception:
                pass

        return out

    def log_step_diagnostics(
        self, step_no: int, trajectory_no: Optional[int] = None
    ) -> None:
        """Log guest CPU/IO snapshot + host iostat + QEMU thread breakdown."""
        if os.environ.get("STEP_DIAGNOSTICS", "1").strip().lower() in {
            "0",
            "false",
            "no",
            "off",
            "n",
        }:
            return
        ctx = (
            f"trajectory {trajectory_no}, step {step_no}"
            if trajectory_no is not None and trajectory_no >= 0
            else f"step {step_no}"
        )

        # --- Guest-side probe ---
        try:
            qga_handled, qga_output = self._qga_python_output(
                self._guest_cpu_io_probe_script(),
                timeout=5,
                context=f"guest-cpu:{ctx}",
            )
            if qga_output is not None:
                g = json.loads(qga_output.strip())
                logger.info(
                    "Guest CPU before %s via QGA: us=%s%% sy=%s%% id=%s%% wa=%s%% "
                    "psi_cpu=%s psi_io=%s load=%s top=%s",
                    ctx,
                    g.get("cpu_pct_user", "?"),
                    g.get("cpu_pct_sys", "?"),
                    g.get("cpu_pct_idle", "?"),
                    g.get("cpu_pct_iowait", "?"),
                    g.get("psi_cpu_some_avg10", "?"),
                    g.get("psi_io_some_avg10", "?"),
                    g.get("loadavg", "?"),
                    [(t.get("comm"), t.get("pcpu")) for t in g.get("top_cpu", [])[:3]],
                )
                raise StopIteration
            if qga_handled:
                raise StopIteration
            payload = self._build_execute_payload(
                ["python", "-c", self._guest_cpu_io_probe_script()]
            )
            r = self._http.post(
                self.http_server + "/execute",
                headers=_JSON_HEADERS,
                data=payload,
                timeout=5,
            )
            if r.status_code == 200:
                out = (r.json().get("output") or "").strip()
                if out:
                    g = json.loads(out)
                    logger.info(
                        "Guest CPU before %s: us=%s%% sy=%s%% id=%s%% wa=%s%% "
                        "psi_cpu=%s psi_io=%s load=%s top=%s",
                        ctx,
                        g.get("cpu_pct_user", "?"),
                        g.get("cpu_pct_sys", "?"),
                        g.get("cpu_pct_idle", "?"),
                        g.get("cpu_pct_iowait", "?"),
                        g.get("psi_cpu_some_avg10", "?"),
                        g.get("psi_io_some_avg10", "?"),
                        g.get("loadavg", "?"),
                        [
                            (t.get("comm"), t.get("pcpu"))
                            for t in g.get("top_cpu", [])[:3]
                        ],
                    )
            else:
                logger.info(
                    "Guest CPU probe failed for %s: HTTP %d", ctx, r.status_code
                )
        except StopIteration:
            pass
        except Exception as e:
            logger.info("Guest CPU probe failed for %s: %s", ctx, e)

        # --- Host-side probe ---
        try:
            h = self._host_side_diag()
            top_threads = h.get("top_threads") or []
            iostat_hot = h.get("iostat_hot") or []
            logger.info(
                "Host diag before %s: qemu_pid=%s pgrep_note=%s util_hot=%s fw2=%s "
                "top_threads=%s",
                ctx,
                h.get("qemu_pid"),
                h.get("pgrep_note"),
                iostat_hot or h.get("iostat_err"),
                h.get("fin_wait2", 0),
                [(t.get("comm"), t.get("u") + t.get("s")) for t in top_threads],
            )
            # Warn when host disk is saturated — sustained >=90% util on any
            # device means IO is the bottleneck and guests will start hanging
            # on disk-bound syscalls (savevm, screenshot, log flush). This
            # was the actual root cause of the 2026-04-10 run-wide meltdown:
            # sda pegged at 99% from minute 1 due to 20 parallel workers
            # writing VM overlays to /tmp on the local disk.
            if isinstance(iostat_hot, list):
                saturated = [
                    d
                    for d in iostat_hot
                    if isinstance(d, dict) and d.get("util_pct", 0) >= 90.0
                ]
                if saturated:
                    logger.warning(
                        "HOST DISK SATURATED before %s: %s — guest IO "
                        "will stall; consider reducing workers or moving "
                        "overlays to tmpfs (SINGULARITY_LOCAL_OVERLAY_BASE)",
                        ctx,
                        ", ".join(
                            f"{d.get('dev')}={d.get('util_pct'):.1f}%"
                            for d in saturated
                        ),
                    )
        except Exception as e:
            logger.info("Host diag failed for %s: %s", ctx, e)

        # --- QEMU monitor: distinguishes guest/Flask hang (monitor OK) vs QEMU wedged
        _hmp_env = os.environ.get("OSWORLD_STEP_DIAG_HMP", "1").strip().lower()
        if (
            self._qemu_monitor_port or getattr(self, "_qemu_qmp_port", None)
        ) and _hmp_env not in {
            "0",
            "false",
            "no",
            "off",
        }:
            try:
                hm = self._qemu_monitor_info_status()
                if hm.get("monitor_info_status") is not None:
                    extra = (
                        f" ({hm['fallback_note']})" if hm.get("fallback_note") else ""
                    )
                    logger.info(
                        "QEMU %s info status before %s: %s%s",
                        hm.get("monitor_kind", "monitor"),
                        ctx,
                        hm["monitor_info_status"],
                        extra,
                    )
                elif hm.get("monitor_err"):
                    logger.info(
                        "QEMU monitor probe failed before %s: %s",
                        ctx,
                        hm["monitor_err"],
                    )
            except Exception as e:
                logger.info("QEMU monitor probe exception before %s: %s", ctx, e)

    def log_guest_memory_snapshot_for_step(
        self, step_no: int, trajectory_no: Optional[int] = None
    ) -> None:
        if not self.log_guest_memory_each_step:
            return

        context = (
            f"trajectory {trajectory_no}, step {step_no}"
            if trajectory_no is not None and trajectory_no >= 0
            else f"step {step_no}"
        )
        snapshot = self.get_guest_memory_snapshot(context)
        if snapshot is None:
            logger.warning("Guest RAM snapshot unavailable before %s", context)
            return

        summary = self._guest_memory_summary(snapshot)
        if self._is_low_memory_snapshot(snapshot) or snapshot.get("oom_log_excerpt"):
            logger.warning("Guest RAM before %s: %s", context, summary)
        else:
            logger.info("Guest RAM before %s: %s", context, summary)

        oom_excerpt = snapshot.get("oom_log_excerpt")
        if isinstance(oom_excerpt, list) and oom_excerpt:
            logger.warning(
                "Guest OOM log excerpt before %s: %s",
                context,
                self._format_oom_log_excerpt(oom_excerpt),
            )

        if self._is_low_memory_snapshot(snapshot):
            logger.warning(
                "Top guest RSS processes before %s: %s",
                context,
                self._format_top_rss(snapshot),
            )

    def log_last_guest_memory_snapshot(self, reason: str) -> None:
        snapshot = self._last_guest_memory_snapshot
        if not isinstance(snapshot, dict):
            return

        context = snapshot.get("context")
        context_suffix = f" (last snapshot from {context})" if context else ""
        logger.error(
            "%s%s: %s",
            reason,
            context_suffix,
            self._guest_memory_summary(snapshot),
        )

        oom_excerpt = snapshot.get("oom_log_excerpt")
        if isinstance(oom_excerpt, list) and oom_excerpt:
            logger.error(
                "Last guest OOM log excerpt: %s",
                self._format_oom_log_excerpt(oom_excerpt),
            )

        top_rss = self._format_top_rss(snapshot)
        if top_rss != "<top RSS unavailable>":
            logger.error("Last guest top RSS processes: %s", top_rss)
