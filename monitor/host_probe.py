"""Shared host pressure probing helpers for the monitor."""

from __future__ import annotations

import os
import re
import shutil
import stat
import time
from typing import Optional


_SLURM_JOB_CGROUP_RE = re.compile(r"/system\.slice/slurmstepd\.scope/(job_\d+)")
_SLURM_JOB_CGROUP_ROOT = "/sys/fs/cgroup/system.slice/slurmstepd.scope"

try:
    _CLK_TCK = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
except (KeyError, OSError, AttributeError):
    _CLK_TCK = 100

# Last (cpu_ticks_sum, wall_time) sample per uid. The web request path uses this
# to compute CPU pressure from deltas across aggregate polls without sleeping.
_USER_CPU_SAMPLE_CACHE: dict[int, tuple[int, float]] = {}

_SLURM_CGROUP_UNDERCOUNT_MIN_RSS_BYTES = 1 * 1024**3


def _read_diskstats() -> dict:
    """Return disk I/O counters for top-level block devices."""
    out: dict = {}
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 14:
                    continue
                name = parts[2]
                if name.startswith(("loop", "ram", "dm-", "md")):
                    continue
                if name[-1].isdigit() and not name.startswith(("nvme", "mmc")):
                    continue
                if name.startswith("nvme") and "p" in name:
                    continue
                try:
                    io_ticks_ms = int(parts[12])
                    read_sectors = int(parts[5])
                    write_sectors = int(parts[9])
                    out[name] = (io_ticks_ms, read_sectors, write_sectors)
                except (ValueError, IndexError):
                    continue
    except OSError:
        pass
    return out


def _sample_disk_io_pressure(sample_interval_s: float = 0.5):
    """Compute live disk pressure via a /proc/diskstats delta."""
    snap1 = _read_diskstats()
    if not snap1:
        return None, None, None, None
    t1 = time.time()
    time.sleep(sample_interval_s)
    snap2 = _read_diskstats()
    t2 = time.time()
    dwall = max(0.001, t2 - t1)

    hottest_dev = None
    hottest_util = -1.0
    hottest_read_mbs = 0.0
    hottest_write_mbs = 0.0
    for dev, (ticks2, rs2, ws2) in snap2.items():
        if dev not in snap1:
            continue
        ticks1, rs1, ws1 = snap1[dev]
        dticks = max(0, ticks2 - ticks1)
        util_pct = min(100.0, 100.0 * (dticks / 1000.0) / dwall)
        read_mbs = max(0, rs2 - rs1) * 512 / (1 << 20) / dwall
        write_mbs = max(0, ws2 - ws1) * 512 / (1 << 20) / dwall
        if util_pct > hottest_util:
            hottest_dev = dev
            hottest_util = util_pct
            hottest_read_mbs = read_mbs
            hottest_write_mbs = write_mbs

    if hottest_dev is None:
        return None, None, None, None
    return (
        hottest_dev,
        round(hottest_util, 1),
        round(hottest_read_mbs, 1),
        round(hottest_write_mbs, 1),
    )


def _sum_user_rss_bytes(uid: int) -> tuple[int, int]:
    """Sum VmRSS across all processes owned by uid."""
    total = 0
    count = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0, 0
    for name in entries:
        if not name.isdigit():
            continue
        proc_dir = f"/proc/{name}"
        try:
            if os.stat(proc_dir).st_uid != uid:
                continue
            with open(os.path.join(proc_dir, "status"), "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        total += int(line.split()[1]) * 1024
                        count += 1
                        break
        except (OSError, ValueError):
            continue
    return total, count


def _sum_user_dev_shm_bytes(
    uid: int, *, paths: tuple[str, ...] = ("/dev/shm", "/run/shm")
) -> tuple[int, int]:
    """Sum allocated tmpfs blocks under shared-memory paths owned by uid."""
    total = 0
    count = 0
    seen_roots: set[str] = set()
    for path in paths:
        try:
            root = os.path.realpath(path)
        except OSError:
            continue
        if root in seen_roots or not os.path.isdir(path):
            continue
        seen_roots.add(root)
        for dirpath, _dirnames, filenames in os.walk(path):
            for filename in filenames:
                entry = os.path.join(dirpath, filename)
                try:
                    st = os.stat(entry, follow_symlinks=False)
                except OSError:
                    continue
                if st.st_uid != uid or not stat.S_ISREG(st.st_mode):
                    continue
                blocks = getattr(st, "st_blocks", None)
                total += (blocks * 512) if blocks is not None else st.st_size
                count += 1
    return total, count


def _sum_user_cpu_ticks(uid: int) -> int:
    """Sum utime + stime clock ticks across all processes owned by uid."""
    total = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0
    for name in entries:
        if not name.isdigit():
            continue
        proc_dir = f"/proc/{name}"
        try:
            if os.stat(proc_dir).st_uid != uid:
                continue
            with open(os.path.join(proc_dir, "stat"), "r", encoding="utf-8") as f:
                raw = f.read()
            rp = raw.rfind(")")
            if rp < 0:
                continue
            after = raw[rp + 1 :].split()
            if len(after) < 13:
                continue
            total += int(after[11]) + int(after[12])
        except (OSError, ValueError, IndexError):
            continue
    return total


def _sample_user_cpu_cores_cached(uid: int) -> Optional[float]:
    """Return CPU cores used since the previous sample for this uid."""
    now_ticks = _sum_user_cpu_ticks(uid)
    now_wall = time.time()
    prev = _USER_CPU_SAMPLE_CACHE.get(uid)
    _USER_CPU_SAMPLE_CACHE[uid] = (now_ticks, now_wall)
    if not prev:
        return None
    prev_ticks, prev_wall = prev
    d_ticks = now_ticks - prev_ticks
    d_wall = now_wall - prev_wall
    if d_wall <= 0 or d_ticks < 0 or _CLK_TCK <= 0:
        return None
    return (d_ticks / _CLK_TCK) / d_wall


def _sample_user_cpu_cores_blocking(
    uid: int, sample_interval_s: float = 0.5
) -> Optional[float]:
    """Return CPU cores used during a short blocking sample window."""
    t0_ticks = _sum_user_cpu_ticks(uid)
    t0 = time.time()
    time.sleep(sample_interval_s)
    t1_ticks = _sum_user_cpu_ticks(uid)
    t1 = time.time()
    d_ticks = t1_ticks - t0_ticks
    d_wall = t1 - t0
    if d_wall <= 0 or d_ticks < 0 or _CLK_TCK <= 0:
        return None
    return (d_ticks / _CLK_TCK) / d_wall


def _read_int_file(path: str) -> Optional[int]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        return None
    if not raw or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _find_user_slurm_job_ids(uid: int) -> set[str]:
    """Return slurm job IDs that have processes owned by uid on this host."""
    jobs: set[str] = set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return jobs
    for name in entries:
        if not name.isdigit():
            continue
        proc_dir = f"/proc/{name}"
        try:
            if os.stat(proc_dir).st_uid != uid:
                continue
            with open(os.path.join(proc_dir, "cgroup"), "r", encoding="utf-8") as f:
                for line in f:
                    match = _SLURM_JOB_CGROUP_RE.search(line)
                    if match:
                        jobs.add(match.group(1))
                        break
        except (OSError, ValueError):
            continue
    return jobs


def _sum_user_slurm_allocation_bytes(uid: int) -> tuple[Optional[int], int]:
    """Return summed slurm memory.max bytes and counted job count for uid."""
    job_ids = _find_user_slurm_job_ids(uid)
    if not job_ids:
        return None, 0
    total = 0
    counted = 0
    for job_id in job_ids:
        limit = _read_int_file(
            os.path.join(_SLURM_JOB_CGROUP_ROOT, job_id, "memory.max")
        )
        if limit is not None:
            total += limit
            counted += 1
    if counted == 0:
        return None, 0
    return total, counted


def _sum_user_slurm_usage_bytes(uid: int) -> tuple[Optional[int], int]:
    """Return summed slurm memory.current bytes and counted job count for uid."""
    job_ids = _find_user_slurm_job_ids(uid)
    if not job_ids:
        return None, 0
    total = 0
    counted = 0
    for job_id in job_ids:
        current = _read_int_file(
            os.path.join(_SLURM_JOB_CGROUP_ROOT, job_id, "memory.current")
        )
        if current is not None:
            total += current
            counted += 1
    if counted == 0:
        return None, 0
    return total, counted


def _read_host_meminfo_bytes() -> tuple[Optional[int], Optional[int]]:
    """Return the physical host's (MemAvailable, MemTotal) from /proc/meminfo."""
    mem_available = None
    mem_total = None
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    try:
                        mem_available = int(line.split()[1]) * 1024
                    except (ValueError, IndexError):
                        pass
                elif line.startswith("MemTotal:"):
                    try:
                        mem_total = int(line.split()[1]) * 1024
                    except (ValueError, IndexError):
                        pass
                if mem_available is not None and mem_total is not None:
                    break
    except OSError:
        pass
    return mem_available, mem_total


def _read_host_mem_total_bytes() -> Optional[int]:
    """Return the physical host's MemTotal from /proc/meminfo."""
    _mem_available, mem_total = _read_host_meminfo_bytes()
    return mem_total


def _slurm_cgroup_looks_underreported(
    slurm_used_bytes: int,
    user_rss_bytes: int,
) -> bool:
    """Return True when a Slurm cgroup is clearly missing user processes."""
    return (
        user_rss_bytes >= _SLURM_CGROUP_UNDERCOUNT_MIN_RSS_BYTES
        and slurm_used_bytes * 2 < user_rss_bytes
    )


def _count_slurm_cpuset_cores(uid: int) -> Optional[int]:
    """Read total CPU cores allocated by slurm for uid."""
    if not os.path.isdir(_SLURM_JOB_CGROUP_ROOT):
        return None
    job_ids = _find_user_slurm_job_ids(uid)
    if not job_ids:
        return None
    total = 0
    for job_id in job_ids:
        cpuset_path = os.path.join(
            _SLURM_JOB_CGROUP_ROOT, job_id, "cpuset.cpus.effective"
        )
        try:
            with open(cpuset_path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            continue
        for part in raw.split(","):
            if "-" in part:
                start, end = part.split("-", 1)
                total += int(end) - int(start) + 1
            elif part:
                total += 1
    return total if total > 0 else None


def _cpu_allocated(uid: int, *, prefer_slurm_cpuset: bool) -> int:
    cpu_allocated = None
    if prefer_slurm_cpuset:
        cpu_allocated = _count_slurm_cpuset_cores(uid)
    if cpu_allocated is None:
        try:
            cpu_allocated = len(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            cpu_allocated = os.cpu_count() or 0
    return cpu_allocated


def _username_for_uid(uid: int) -> Optional[str]:
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name
    except (KeyError, ImportError):
        return None


def probe_host_pressure(
    *,
    wait_for_cpu_sample: bool = False,
    prefer_slurm_cpuset: bool = False,
    sample_interval_s: float = 0.5,
    disk_path: str | None = None,
    sample_disk_io: bool = True,
) -> dict:
    """Collect CPU, RAM, and disk pressure for the current host."""
    uid = os.getuid()
    cpu_allocated = _cpu_allocated(uid, prefer_slurm_cpuset=prefer_slurm_cpuset)

    load1 = load5 = load15 = None
    try:
        load1, load5, load15 = os.getloadavg()
    except OSError:
        pass

    ram_rss_bytes, ram_proc_count = _sum_user_rss_bytes(uid)
    ram_used_bytes = ram_rss_bytes
    ram_used_source = "user_rss"
    ram_cgroup_escaped = False
    ram_shm_used_bytes = 0
    ram_shm_file_count = 0
    ram_host_available_bytes, ram_host_total_bytes = _read_host_meminfo_bytes()
    if wait_for_cpu_sample:
        user_cpu_cores_used = _sample_user_cpu_cores_blocking(uid, sample_interval_s)
    else:
        user_cpu_cores_used = _sample_user_cpu_cores_cached(uid)

    ram_slurm_used_bytes, _ram_slurm_usage_job_count = _sum_user_slurm_usage_bytes(uid)
    ram_total_bytes, ram_slurm_job_count = _sum_user_slurm_allocation_bytes(uid)
    ram_total_source = "slurm"
    if ram_total_bytes is None:
        ram_total_bytes = ram_host_total_bytes
        ram_total_source = "host_meminfo"
    slurm_cgroup_underreported = (
        ram_slurm_used_bytes is not None
        and _slurm_cgroup_looks_underreported(ram_slurm_used_bytes, ram_rss_bytes)
    )
    if ram_slurm_used_bytes is not None and not slurm_cgroup_underreported:
        ram_used_bytes = ram_slurm_used_bytes
        ram_used_source = "slurm_cgroup"
    else:
        ram_cgroup_escaped = slurm_cgroup_underreported
        ram_shm_used_bytes, ram_shm_file_count = _sum_user_dev_shm_bytes(uid)
        if ram_shm_used_bytes:
            ram_used_bytes += ram_shm_used_bytes
            ram_used_source = "user_rss_plus_dev_shm"

    disk_used_bytes = disk_total_bytes = None
    disk_path = disk_path or os.getcwd()
    try:
        du = shutil.disk_usage(disk_path)
        disk_used_bytes = du.used
        disk_total_bytes = du.total
    except OSError:
        pass

    io_hot_dev = io_hot_util_pct = io_hot_read_mbs = io_hot_write_mbs = None
    if sample_disk_io:
        try:
            io_hot_dev, io_hot_util_pct, io_hot_read_mbs, io_hot_write_mbs = (
                _sample_disk_io_pressure(sample_interval_s)
            )
        except Exception:
            pass

    try:
        hostname = os.uname().nodename
    except Exception:
        hostname = None

    return {
        "hostname": hostname,
        "cpu_allocated": cpu_allocated,
        "load1": round(load1, 2) if load1 is not None else None,
        "load5": round(load5, 2) if load5 is not None else None,
        "load15": round(load15, 2) if load15 is not None else None,
        "user_cpu_cores_used": round(user_cpu_cores_used, 2)
        if user_cpu_cores_used is not None
        else None,
        "ram_user": _username_for_uid(uid),
        "ram_used_bytes": ram_used_bytes,
        "ram_used_source": ram_used_source,
        "ram_rss_bytes": ram_rss_bytes,
        "ram_shm_used_bytes": ram_shm_used_bytes,
        "ram_shm_file_count": ram_shm_file_count,
        "ram_total_bytes": ram_total_bytes,
        "ram_total_source": ram_total_source,
        "ram_cgroup_escaped": ram_cgroup_escaped,
        "ram_host_available_bytes": ram_host_available_bytes,
        "ram_host_total_bytes": ram_host_total_bytes,
        "ram_slurm_job_count": ram_slurm_job_count,
        "ram_proc_count": ram_proc_count,
        "disk_used_bytes": disk_used_bytes,
        "disk_total_bytes": disk_total_bytes,
        "disk_path": disk_path,
        "io_hot_dev": io_hot_dev,
        "io_hot_util_pct": io_hot_util_pct,
        "io_hot_read_mbs": io_hot_read_mbs,
        "io_hot_write_mbs": io_hot_write_mbs,
    }
