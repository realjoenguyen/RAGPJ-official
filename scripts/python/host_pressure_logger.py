"""Per-host pressure logger for OSWorld runs.

Samples each VM host every N seconds via ssh (using the shared
ControlMaster) and writes:

  1. ${run_dir}/host_pressure_<host>.jsonl   — full per-host JSON timeseries
  2. host-pressure heartbeat lines into the run logger every N seconds

Designed around the constraints of this project:

  * gpub-4 is a slurm allocation — host-wide /proc/meminfo and iostat
    LIE about what we actually have. We use the slurm job cgroup
    (system.slice/slurmstepd.scope/job_<id>) when present, otherwise
    we fall back to per-process aggregation across our qemu-system-*
    processes (uid-scoped).
  * No PSI on these kernels (no /sys/fs/cgroup/*.pressure files).
    We log host load1 instead as a coarse pressure proxy.
  * SSH is multiplexed by ControlMaster from ~/.ssh/config — each
    sample is essentially free (one channel on an existing TCP).

Usage:

    from scripts.python.host_pressure_logger import HostPressureLogger

    logger = HostPressureLogger(
        hosts=["gpub-4", "vmhost1", "local"],
        run_dir=run_dir,
        interval_s=30,
    )
    logger.start()
    try:
        run_evaluation(...)
    finally:
        logger.stop()
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Iterable, Optional

logger = logging.getLogger("desktopenv.host_pressure")


# Bash script that runs ON each VM host. Aggregates resource usage for our
# qemu-system-* processes (uid-scoped). If we're inside a slurm job cgroup,
# also reports the job's memory budget. Outputs ONE line of key=value pairs.
#
# All file reads are wrapped to be silent on absence so a missing
# memory.max / loadavg / etc just yields "" instead of an error line.
_REMOTE_SH = r"""
set +e
ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
host=$(hostname -s)
uid=$(id -u)

# --- host loadavg (cheap, useful as context) -------------------------------
load1=$(awk '{print $1}' /proc/loadavg 2>/dev/null)

# --- cgroup v2 memory detection -------------------------------------------
# Strategy: first try slurm job cgroup pattern, then fall back to walking
# up the process's own cgroup tree to find the nearest memory.max limit.
job_cg=""
mem_cg_used=""
mem_cg_max=""
swap_cg_used=""
if [ -r /proc/self/cgroup ]; then
  cg=$(awk -F: '$2=="" {print $3}' /proc/self/cgroup 2>/dev/null)
  # Try 1: slurm slurmstepd.scope/job_* pattern
  case "$cg" in
    */slurmstepd.scope/job_*)
      job_cg="/sys/fs/cgroup$(echo "$cg" | sed -E 's|(.*/job_[0-9]+).*|\1|')"
      ;;
  esac
  # Try 2: walk up process's own cgroup tree to find nearest memory.max
  if [ -z "$job_cg" ] && [ -n "$cg" ]; then
    walk="/sys/fs/cgroup$(echo "$cg" | sed 's|/$||')"
    while [ -n "$walk" ] && [ "$walk" != "/sys/fs/cgroup" ] && [ "$walk" != "/" ]; do
      if [ -r "$walk/memory.max" ]; then
        raw=$(cat "$walk/memory.max" 2>/dev/null)
        if [ "$raw" != "max" ] && [ -n "$raw" ]; then
          job_cg="$walk"
          break
        fi
      fi
      walk=$(dirname "$walk")
    done
  fi
fi
if [ -n "$job_cg" ] && [ -d "$job_cg" ]; then
  mem_cg_used=$(cat "$job_cg/memory.current" 2>/dev/null)
  mem_cg_max=$(cat "$job_cg/memory.max" 2>/dev/null)
  swap_cg_used=$(cat "$job_cg/memory.swap.current" 2>/dev/null)
fi

# --- aggregate qemu+user processes via a single ps call -------------------
# The prior approach (pgrep + per-pid awk/cat/awk loop) spawned ~3 subprocesses
# per VM. With 16 VMs and load1=100+, each fork takes hundreds of ms, pushing
# total runtime past 25s. One ps invocation replaces all per-pid loops.
# Note: comm= is truncated by the kernel at 15 chars; args= gives the process
# argv. Match only argv[0] so this sampler's own shell/awk command line does
# not count itself just because the script text contains "qemu-system".
qemu_n=0
qemu_rss_kb=0
qemu_cpu_usec=0
qemu_io_read_b=0
qemu_io_write_b=0
user_rss_kb=0
user_proc_n=0
eval "$(ps -u "$uid" -o rss=,args= 2>/dev/null | awk '
  { user_rss_kb += $1; user_proc_n++ }
  $2 ~ /^qemu-system/ { qemu_n++; qemu_rss_kb += $1 }
  END {
    printf "qemu_n=%d qemu_rss_kb=%d user_rss_kb=%d user_proc_n=%d\n",
      qemu_n, qemu_rss_kb, user_rss_kb, user_proc_n
  }
')"
clk_tck=100

# --- NFS stats from mountstats (no NFS I/O) --------------------------------
# We intentionally do NOT stat() the NFS mount point: stat() on a hung NFS
# server enters D-state (uninterruptible kernel wait) and ignores SIGKILL,
# so even `timeout 3 stat ...` can block indefinitely. /proc/self/mountstats
# provides cumulative RTT counters from the kernel NFS client with zero NFS I/O.
nfs_latency_us=""
nfs_mount=""
nfs_read_bytes=""
nfs_write_bytes=""
nfs_read_ops=""
nfs_write_ops=""
nfs_read_rtt_ms=""
nfs_write_rtt_ms=""
nfs_probe_path="/path/to/share"
# Parse /proc/self/mountstats for NFS per-mount RTT (avg round-trip time)
if [ -r /proc/self/mountstats ]; then
  # Find the NFS mount covering our probe path
  nfs_mount=$(awk -v probe="$nfs_probe_path" '
    /^device .* mounted on .* with fstype nfs/ {
      split($0, a, " mounted on "); split(a[2], b, " with ");
      mnt=b[1];
      if (index(probe, mnt) == 1 && length(mnt) > length(best_mnt)) {
        best_mnt=mnt; best_dev=$2;
      }
    }
    END { if (best_mnt) print best_mnt }
  ' /proc/self/mountstats)
  if [ -n "$nfs_mount" ]; then
    # Extract READ/WRITE ops, bytes, and cumulative RTT from the per-op table
    eval "$(awk -v mnt="$nfs_mount" '
      /^device .* mounted on / { in_mnt=0 }
      /^device .* mounted on '"$nfs_mount"' / { in_mnt=1 }
      in_mnt && /^[[:space:]]+READ:/ {
        # fields: op ops(1) trans(2) timeouts(3) bytes_sent(4) bytes_recv(5) queue(6) rtt(7) execute(8)
        print "nfs_read_ops=" $2; print "nfs_read_bytes=" $6; print "nfs_read_rtt_ms=" $8
      }
      in_mnt && /^[[:space:]]+WRITE:/ {
        print "nfs_write_ops=" $2; print "nfs_write_bytes=" $6; print "nfs_write_rtt_ms=" $8
      }
    ' /proc/self/mountstats)"
  fi
fi

printf 'ts=%s host=%s load1=%s job_cg=%s mem_cg_used=%s mem_cg_max=%s swap_cg_used=%s qemu_n=%s qemu_rss_kb=%s qemu_cpu_ticks=%s clk_tck=%s qemu_io_read_b=%s qemu_io_write_b=%s user_rss_kb=%s user_proc_n=%s nfs_latency_us=%s nfs_mount=%s nfs_read_ops=%s nfs_read_bytes=%s nfs_write_ops=%s nfs_write_bytes=%s nfs_read_rtt_ms=%s nfs_write_rtt_ms=%s\n' \
  "$ts" "$host" "${load1:-}" "${job_cg:-}" "${mem_cg_used:-}" "${mem_cg_max:-}" "${swap_cg_used:-}" \
  "$qemu_n" "$qemu_rss_kb" "$qemu_cpu_usec" "$clk_tck" "$qemu_io_read_b" "$qemu_io_write_b" \
  "$user_rss_kb" "$user_proc_n" \
  "${nfs_latency_us:-}" "${nfs_mount:-}" "${nfs_read_ops:-}" "${nfs_read_bytes:-}" "${nfs_write_ops:-}" "${nfs_write_bytes:-}" "${nfs_read_rtt_ms:-}" "${nfs_write_rtt_ms:-}"
"""


def _parse_remote_line(line: str) -> dict:
    """Turn the key=value line emitted by _REMOTE_SH into a dict."""
    out: dict = {}
    for tok in line.strip().split(" "):
        if "=" not in tok:
            continue
        k, _, v = tok.partition("=")
        out[k] = v
    return out


def _safe_int(s, default=0):
    try:
        return int(s)
    except (TypeError, ValueError):
        return default


def _format_heartbeat(host: str, parsed: dict, prev: Optional[dict]) -> str:
    """Build a single-line summary suitable for the run log."""
    qemu_n = _safe_int(parsed.get("qemu_n"))
    rss_mb = _safe_int(parsed.get("qemu_rss_kb")) // 1024
    load1 = parsed.get("load1") or "?"

    # Show qemu RSS if visible, otherwise show total user RSS as fallback
    if qemu_n > 0:
        mem_part = f"qemu_rss={rss_mb}MB"
    else:
        user_rss_mb = _safe_int(parsed.get("user_rss_kb")) // 1024
        user_proc_n = _safe_int(parsed.get("user_proc_n"))
        mem_part = f"user_rss={user_rss_mb}MB({user_proc_n}procs)"
    cg_max = parsed.get("mem_cg_max") or ""
    cg_used = parsed.get("mem_cg_used") or ""
    if cg_max and cg_max != "max" and cg_used:
        try:
            used_g = int(cg_used) / (1 << 30)
            max_g = int(cg_max) / (1 << 30)
            mem_part = f"cg_mem={used_g:.0f}/{max_g:.0f}G {mem_part}"
        except ValueError:
            pass

    swap_used = parsed.get("swap_cg_used") or ""
    swap_part = ""
    if swap_used:
        try:
            sw_g = int(swap_used) / (1 << 30)
            if sw_g >= 0.1:
                swap_part = f" swap={sw_g:.1f}G"
        except ValueError:
            pass

    cpu_part = ""
    if prev:
        d_ticks = _safe_int(parsed.get("qemu_cpu_ticks")) - _safe_int(
            prev.get("qemu_cpu_ticks")
        )
        d_t = _safe_int(parsed.get("_recv_ts")) - _safe_int(prev.get("_recv_ts"))
        clk = _safe_int(parsed.get("clk_tck"), 100) or 100
        if d_t > 0 and d_ticks >= 0:
            d_sec = d_ticks / clk
            cpu_pct = (d_sec / d_t) * 100.0  # % of one CPU
            cpu_part = f" qemu_cpu={cpu_pct:.0f}%"  # >100% means multi-core

    io_part = ""
    if prev:
        try:
            d_r = _safe_int(parsed.get("qemu_io_read_b")) - _safe_int(
                prev.get("qemu_io_read_b")
            )
            d_w = _safe_int(parsed.get("qemu_io_write_b")) - _safe_int(
                prev.get("qemu_io_write_b")
            )
            d_t = _safe_int(parsed.get("_recv_ts")) - _safe_int(prev.get("_recv_ts"))
            if d_t > 0:
                rmb = d_r / (1 << 20) / d_t
                wmb = d_w / (1 << 20) / d_t
                io_part = f" io_r={rmb:.1f}MB/s io_w={wmb:.1f}MB/s"
        except Exception:
            pass

    # NFS latency (stat() roundtrip) and delta throughput
    nfs_part = ""
    nfs_lat = _safe_int(parsed.get("nfs_latency_us"))
    if nfs_lat > 0:
        nfs_part = f" nfs_lat={nfs_lat}us"
        if nfs_lat >= 50000:  # >=50ms is concerning
            nfs_part = f" NFS_SLOW={nfs_lat / 1000:.0f}ms"
    if prev:
        try:
            d_t = _safe_int(parsed.get("_recv_ts")) - _safe_int(prev.get("_recv_ts"))
            if d_t > 0:
                d_nfs_r = _safe_int(parsed.get("nfs_read_bytes")) - _safe_int(
                    prev.get("nfs_read_bytes")
                )
                d_nfs_w = _safe_int(parsed.get("nfs_write_bytes")) - _safe_int(
                    prev.get("nfs_write_bytes")
                )
                d_nfs_rops = _safe_int(parsed.get("nfs_read_ops")) - _safe_int(
                    prev.get("nfs_read_ops")
                )
                d_nfs_wops = _safe_int(parsed.get("nfs_write_ops")) - _safe_int(
                    prev.get("nfs_write_ops")
                )
                if d_nfs_r > 0 or d_nfs_w > 0:
                    nfs_part += (
                        f" nfs_r={d_nfs_r / (1 << 20) / d_t:.1f}MB/s({d_nfs_rops // d_t}ops)"
                        f" nfs_w={d_nfs_w / (1 << 20) / d_t:.1f}MB/s({d_nfs_wops // d_t}ops)"
                    )
                # Delta NFS RTT: cumulative ms / cumulative ops = avg ms per op
                d_rtt = _safe_int(parsed.get("nfs_read_rtt_ms")) - _safe_int(
                    prev.get("nfs_read_rtt_ms")
                )
                if d_nfs_rops > 0 and d_rtt > 0:
                    avg_rtt = d_rtt / d_nfs_rops
                    nfs_part += f" nfs_avg_rtt={avg_rtt:.1f}ms"
        except Exception:
            pass

    return f"[host-pressure] {host} qemu_n={qemu_n} {mem_part}{swap_part}{cpu_part}{io_part}{nfs_part} load1={load1}"


def _sample_local_native() -> str:
    """Collect local host-pressure stats without forking bash.

    Uses direct Python file reads for all /proc data and a single ps subprocess.
    fork()+exec(bash) from a large Python process is O(page-table-size) and takes
    seconds under load1=100+; this implementation avoids that entirely.
    """
    import re

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        with open("/proc/sys/kernel/hostname") as _f:
            host = _f.read().strip().split(".")[0]
    except Exception:
        host = "unknown"

    uid = os.getuid()

    load1 = ""
    try:
        with open("/proc/loadavg") as _f:
            load1 = _f.read().split()[0]
    except Exception:
        pass

    # cgroup v2 memory — direct reads, no subprocesses
    job_cg = mem_cg_used = mem_cg_max = swap_cg_used = ""
    try:
        cg = ""
        with open("/proc/self/cgroup") as _f:
            for _line in _f:
                _parts = _line.strip().split(":", 2)
                if len(_parts) == 3 and _parts[1] == "":
                    cg = _parts[2]
                    break
        if cg:
            _m = re.search(r"(.*)/slurmstepd\.scope/(job_\d+)", cg)
            if _m:
                job_cg = f"/sys/fs/cgroup{_m.group(1)}/slurmstepd.scope/{_m.group(2)}"
            else:
                _walk = "/sys/fs/cgroup" + cg.rstrip("/")
                while _walk and _walk not in ("/sys/fs/cgroup", "/"):
                    try:
                        with open(f"{_walk}/memory.max") as _f:
                            _raw = _f.read().strip()
                        if _raw and _raw != "max":
                            job_cg = _walk
                            break
                    except (FileNotFoundError, PermissionError):
                        pass
                    _walk = os.path.dirname(_walk)
        if job_cg and os.path.isdir(job_cg):
            for _fname, _dst in [
                ("memory.current", "mem_cg_used"),
                ("memory.max", "mem_cg_max"),
                ("memory.swap.current", "swap_cg_used"),
            ]:
                try:
                    with open(f"{job_cg}/{_fname}") as _f:
                        _v = _f.read().strip()
                    if _dst == "mem_cg_used":
                        mem_cg_used = _v
                    elif _dst == "mem_cg_max":
                        mem_cg_max = _v
                    else:
                        swap_cg_used = _v
                except Exception:
                    pass
    except Exception:
        pass

    # Process stats — three fast operations, no slow cmdline reads
    # ps -o rss=,args= reads /proc/PID/cmdline for all processes which is ~3s
    # under memory pressure (pages may be swapped). Instead:
    #   1. pgrep -f: reads /proc/PID/cmdline but only ~30ms (kernel-optimised)
    #   2. per-qemu /proc/PID/status: ~15 reads of local kernel data
    #   3. ps -o rss= (no args): reads only /proc/PID/stat, ~90ms
    qemu_n = qemu_rss_kb = user_rss_kb = user_proc_n = 0
    try:
        _pg = subprocess.run(
            ["pgrep", "-u", str(uid), "-f", "qemu-system"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        _qemu_pids = [
            int(_p) for _p in (_pg.stdout or "").split() if _p.strip().isdigit()
        ]
    except Exception:
        _qemu_pids = []
    qemu_n = len(_qemu_pids)
    for _pid in _qemu_pids:
        try:
            with open(f"/proc/{_pid}/status") as _f:
                for _sl in _f:
                    if _sl.startswith("VmRSS:"):
                        qemu_rss_kb += int(_sl.split()[1])
                        break
        except Exception:
            pass
    try:
        _ps = subprocess.run(
            ["ps", "-u", str(uid), "-o", "rss="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
        for _line in (_ps.stdout or "").splitlines():
            try:
                user_rss_kb += int(_line.strip())
                user_proc_n += 1
            except ValueError:
                pass
    except Exception:
        pass

    # NFS stats from mountstats — reads /proc (no NFS I/O, no subprocess)
    nfs_probe_path = "/path/to/share"
    nfs_mount = nfs_read_ops = nfs_read_bytes = nfs_write_ops = ""
    nfs_write_bytes = nfs_read_rtt_ms = nfs_write_rtt_ms = ""
    try:
        with open("/proc/self/mountstats") as _f:
            _ms = _f.read()
        _best = ""
        for _m in re.finditer(
            r"^device \S+ mounted on (\S+) with fstype nfs",
            _ms,
            re.MULTILINE,
        ):
            _mnt = _m.group(1)
            if nfs_probe_path.startswith(_mnt) and len(_mnt) > len(_best):
                _best = _mnt
        if _best:
            nfs_mount = _best
            _in_mnt = False
            for _line in _ms.splitlines():
                if "mounted on" in _line:
                    _in_mnt = f" mounted on {_best} " in _line
                if _in_mnt:
                    _s = _line.strip()
                    if _s.startswith("READ:"):
                        _p = _s.split()
                        if len(_p) >= 8:
                            nfs_read_ops, nfs_read_bytes, nfs_read_rtt_ms = (
                                _p[1],
                                _p[5],
                                _p[7],
                            )
                    elif _s.startswith("WRITE:"):
                        _p = _s.split()
                        if len(_p) >= 8:
                            nfs_write_ops, nfs_write_bytes, nfs_write_rtt_ms = (
                                _p[1],
                                _p[5],
                                _p[7],
                            )
    except Exception:
        pass

    return (
        f"ts={ts} host={host} load1={load1} job_cg={job_cg} "
        f"mem_cg_used={mem_cg_used} mem_cg_max={mem_cg_max} "
        f"swap_cg_used={swap_cg_used} "
        f"qemu_n={qemu_n} qemu_rss_kb={qemu_rss_kb} "
        f"qemu_cpu_ticks=0 clk_tck=100 "
        f"qemu_io_read_b=0 qemu_io_write_b=0 "
        f"user_rss_kb={user_rss_kb} user_proc_n={user_proc_n} "
        f"nfs_latency_us= nfs_mount={nfs_mount} "
        f"nfs_read_ops={nfs_read_ops} nfs_read_bytes={nfs_read_bytes} "
        f"nfs_write_ops={nfs_write_ops} nfs_write_bytes={nfs_write_bytes} "
        f"nfs_read_rtt_ms={nfs_read_rtt_ms} nfs_write_rtt_ms={nfs_write_rtt_ms}"
    )


class HostPressureLogger:
    def __init__(
        self,
        hosts: Iterable[str],
        run_dir: str,
        interval_s: int = 30,
        ssh_options: Optional[list[str]] = None,
    ):
        # Deduplicate while preserving order; "local" is special-cased.
        seen = set()
        self.hosts: list[str] = []
        for h in hosts:
            if not h or h in seen:
                continue
            seen.add(h)
            self.hosts.append(h)
        self.run_dir = run_dir
        self.interval_s = max(5, int(interval_s))
        self.ssh_options = ssh_options or [
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=30",
        ]
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def _per_host_log_path(self, host: str) -> str:
        safe = host.replace("/", "_")
        return os.path.join(self.run_dir, f"host_pressure_{safe}.jsonl")

    def _sample_local(self) -> Optional[str]:
        """Collect local host-pressure stats without forking bash.

        Forking the large Python process via subprocess.run(["bash", ...]) is
        O(process-memory) and takes seconds under high CPU load (load1=100+).
        This implementation reads /proc files directly and runs exactly one
        subprocess (ps) which forks a small, fresh process instead.
        """
        try:
            return _sample_local_native()
        except Exception as e:
            logger.warning("[host-pressure] local sample failed: %s", e)
            return None

    def _sample_remote(self, host: str) -> Optional[str]:
        try:
            cmd = ["ssh", *self.ssh_options, host, "bash", "-s"]
            proc = subprocess.run(
                cmd,
                check=False,
                input=_REMOTE_SH,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=30,
            )
            return (proc.stdout or "").strip().splitlines()[-1] if proc.stdout else None
        except Exception as e:
            logger.warning("[host-pressure] %s sample failed: %s", host, e)
            return None

    def _host_loop(self, host: str) -> None:
        log_path = self._per_host_log_path(host)
        prev: Optional[dict] = None
        is_local = host == "local"
        while not self._stop.is_set():
            t0 = time.time()
            line = self._sample_local() if is_local else self._sample_remote(host)
            if line:
                parsed = _parse_remote_line(line)
                parsed["_recv_ts"] = str(int(time.time()))
                # Persist full record
                try:
                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(parsed) + "\n")
                except Exception as e:
                    logger.warning("[host-pressure] write %s failed: %s", log_path, e)
                # Heartbeat into run logger
                logger.info(_format_heartbeat(host, parsed, prev))
                prev = parsed
            # Sleep until next tick (interruptible by stop event)
            elapsed = time.time() - t0
            self._stop.wait(max(0.1, self.interval_s - elapsed))

    def start(self) -> None:
        if self._threads:
            return
        os.makedirs(self.run_dir, exist_ok=True)
        for host in self.hosts:
            t = threading.Thread(
                target=self._host_loop,
                args=(host,),
                name=f"host-pressure-{host}",
                daemon=True,
            )
            t.start()
            self._threads.append(t)
        logger.info(
            "[host-pressure] started for hosts=%s interval=%ss run_dir=%s",
            self.hosts,
            self.interval_s,
            self.run_dir,
        )

    def stop(self, timeout: float = 2.0) -> None:
        if not self._threads:
            return
        self._stop.set()
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads.clear()
        logger.info("[host-pressure] stopped")
