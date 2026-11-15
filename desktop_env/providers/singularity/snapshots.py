"""
Snapshot and loadvm fallback behavior for the Singularity provider.
"""

import logging
import os
import time


logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")


class SnapshotMixin:
    """Provider snapshot API and optional QEMU loadvm fast path."""

    def save_state(self, path_to_vm: str, snapshot_name: str):
        raise NotImplementedError("Snapshots not available for Singularity provider")

    def revert_to_snapshot(self, path_to_vm: str, snapshot_name: str):
        # Fast path: if QEMU monitor is reachable and snapshot exists, use loadvm
        # instead of killing and restarting the container (~7s vs ~60s).
        snapshot_name = snapshot_name or "init_state"
        if self._try_loadvm_revert(snapshot_name):
            self._last_revert_was_loadvm = True
            return
        # Fallback: kill and restart container (original behavior)
        self._last_revert_was_loadvm = False
        self.stop_emulator(path_to_vm)

    def _try_loadvm_revert(self, snapshot_name: str) -> bool:
        """Try to revert via QEMU monitor loadvm. Returns True on success.

        Set OSWORLD_LOADVM=1 to enable loadvm. By default, use cold container
        restart so each task setup starts from a clean VM process.
        """
        loadvm_setting = os.environ.get("OSWORLD_LOADVM", "0").strip().lower()
        if loadvm_setting in ("", "0", "false", "no", "off"):
            logger.info(
                "loadvm disabled (OSWORLD_LOADVM=%s); using cold restart",
                os.environ.get("OSWORLD_LOADVM", "<unset>"),
            )
            return False
        monitor_port = getattr(self, "monitor_port", None)
        if not monitor_port:
            return False
        try:
            from scripts.python.qemu import make_qemu_snapshot_manager

            ssh_host = getattr(self, "_remote_vm_host", None)
            if ssh_host == "local":
                ssh_host = None
            mgr = make_qemu_snapshot_manager(
                host="localhost",
                monitor_port=monitor_port,
                qmp_port=getattr(self, "qmp_port", None),
                ssh_host=ssh_host,
            )
            mgr.connect()
            # Slot gating happens inside mgr.loadvm (shared kind="snapshot"
            # pool with savevm/delvm).
            mgr.loadvm(snapshot_name)

            # Check if VM landed paused — 0.00s loadvm is a silent-failure telltale.
            # If paused, try cont; if still paused, fall back to cold restart.
            try:
                status = mgr.info_status()
                if "paused" in status:
                    logger.warning(
                        "loadvm '%s': VM paused after revert (%s), issuing cont",
                        snapshot_name,
                        status.strip(),
                    )
                    mgr.cont_vm()
                    time.sleep(0.5)
                    status2 = mgr.info_status()
                    if "paused" in status2:
                        logger.error(
                            "loadvm '%s': VM still paused after cont (%s); "
                            "falling back to cold restart",
                            snapshot_name,
                            status2.strip(),
                        )
                        mgr.close()
                        return False
            except Exception as _e:
                logger.warning(
                    "loadvm '%s': pause-check failed (%s)", snapshot_name, _e
                )

            # NIC reset: flush stale SLIRP/TCP state left over from the previous task.
            # Without this, Flask on port 5000 silently hangs (FIN-WAIT-2 buildup).
            try:
                mgr.reset_guest_network()
            except Exception as _e:
                logger.warning(
                    "loadvm '%s': NIC reset failed (%s); Flask may hang",
                    snapshot_name,
                    _e,
                )

            mgr.close()
            logger.info(
                "Fast revert via loadvm '%s' on monitor port %s succeeded",
                snapshot_name,
                monitor_port,
            )
            return True
        except Exception as e:
            logger.warning(
                "loadvm revert failed (%s), falling back to container restart", e
            )
            return False
