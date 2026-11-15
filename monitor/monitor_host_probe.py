#!/usr/bin/env python3
"""Standalone host pressure probe for the monitor.

Outputs JSON matching the shape of ``_get_monitor_host_info()`` in
``monitor/routes/route_helpers.py``. Designed for local use and for
``ssh <host> python3 <path>`` remote probes on shared NFS.
"""

from __future__ import annotations

import json

# Re-export low-level helpers for callers that imported them from this script.
from host_probe import (
    _CLK_TCK,
    _SLURM_JOB_CGROUP_RE,
    _SLURM_JOB_CGROUP_ROOT,
    _count_slurm_cpuset_cores,
    _find_user_slurm_job_ids,
    _read_diskstats,
    _read_host_mem_total_bytes,
    _read_int_file,
    _sample_disk_io_pressure,
    _sample_user_cpu_cores_blocking as _sample_user_cpu_cores,
    _sum_user_cpu_ticks,
    _sum_user_dev_shm_bytes,
    _sum_user_rss_bytes,
    _sum_user_slurm_allocation_bytes,
    _sum_user_slurm_usage_bytes,
    probe_host_pressure,
)


def probe():
    """Collect CPU/RAM/disk pressure for the current host."""
    return probe_host_pressure(
        wait_for_cpu_sample=True,
        prefer_slurm_cpuset=True,
    )


if __name__ == "__main__":
    print(json.dumps(probe()))
