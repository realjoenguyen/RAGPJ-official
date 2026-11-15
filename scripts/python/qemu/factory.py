"""Factory for choosing the configured QEMU snapshot manager."""

from __future__ import annotations

import os
from typing import Optional

from scripts.python.qemu.common import logger
from scripts.python.qemu.hmp import QEMUSnapshotManager
from scripts.python.qemu.qmp import QMPQEMUSnapshotManager


def _qmp_snapshots_enabled() -> bool:
    return os.environ.get("OSWORLD_QMP_SNAPSHOTS", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def make_qemu_snapshot_manager(
    *,
    host: str,
    monitor_port: int,
    ssh_host: Optional[str] = None,
    qmp_port: Optional[int] = None,
    timeout: float = 10.0,
):
    """Create the configured snapshot manager.

    QMP is the default when the provider exposes ``qmp_port``. Set
    ``OSWORLD_QMP_SNAPSHOTS=0`` to force the legacy HMP monitor path.
    """
    if _qmp_snapshots_enabled():
        if qmp_port is None:
            logger.warning(
                "OSWORLD_QMP_SNAPSHOTS=1 but provider has no qmp_port; falling back to HMP"
            )
        else:
            return QMPQEMUSnapshotManager(
                host=host,
                port=int(qmp_port),
                ssh_host=ssh_host,
                timeout=timeout,
            )
    return QEMUSnapshotManager(
        host=host,
        port=int(monitor_port),
        ssh_host=ssh_host,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# VM helpers (reuse from launch_manual_task_vm.py patterns)
# ---------------------------------------------------------------------------
