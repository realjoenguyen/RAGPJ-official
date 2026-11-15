"""Overlay creation helpers for cold parallel rollout VMs."""

from __future__ import annotations

import logging
import os
import shlex
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Tuple


logger = logging.getLogger("desktopenv.agent")


def _create_overlays(self, k: int) -> Tuple[List[str], List[List[str]]]:
    """Create k sets of qcow2 overlay files.

    Returns (overlay_disks, overlay_pflash_sets) with host paths.
    Uses chained source if available (Option 1), otherwise main VM's disk.
    """
    overlay_dir = self._cold_overlay_dir()
    registry = getattr(self, "_overlay_registry", None)
    if registry is not None:
        registry.clear()

    # Option 1: use chained source (VM_best's qcow2 from previous step)
    chained = self._chained_source
    if chained:
        # Move chained file to a retained location before cleaning overlay dir.
        # Delta overlays depend on this backing file until the rollout step
        # and any chained child overlays have been cleaned up.
        safe_path = self._next_retained_backing_path()
        self._run_on_host_nofail(f"mv {shlex.quote(chained)} {shlex.quote(safe_path)}")
        host_disk = safe_path
        self._chained_source = None  # Consumed
        self._retained_backing_sources.append(safe_path)
        if registry is not None:
            registry.register(safe_path, role="retained-backing", owned=True)
        logger.info("Parallel rollout: using chained source %s", chained)
    else:
        host_disk = self._container_to_host(self._disk_path)

    # Clean old overlay dir and recreate
    self._run_on_host_nofail(f"rm -rf {shlex.quote(overlay_dir)}")
    self._run_on_host(f"mkdir -p {shlex.quote(overlay_dir)}")
    self._overlay_dir = overlay_dir

    host_pflash = [self._container_to_host(p) for p in self._pflash_paths]

    overlay_disks: List[str] = []
    overlay_pflash_sets: List[List[str]] = []

    for i in range(k):
        od = os.path.join(overlay_dir, f"rollout_{i}_disk.qcow2")
        overlay_disks.append(od)
        if registry is not None:
            registry.register(od, role="candidate-disk", parent=host_disk, owned=True)

        pf_overlays: List[str] = []
        for j, pf in enumerate(host_pflash):
            opf = os.path.join(overlay_dir, f"rollout_{i}_pflash_{j}.qcow2")
            pf_overlays.append(opf)
            if registry is not None:
                registry.register(opf, role="candidate-pflash", parent=pf, owned=True)
        overlay_pflash_sets.append(pf_overlays)

    def _copy_set(i: int) -> None:
        self._copy_qcow2_overlay(host_disk, overlay_disks[i])
        for pf, opf in zip(host_pflash, overlay_pflash_sets[i]):
            self._copy_qcow2_overlay(pf, opf)

    try:
        max_copy_workers = int(os.environ.get("GT_ROLLOUT_COPY_WORKERS", "4"))
    except ValueError:
        max_copy_workers = 4
    max_copy_workers = max(1, min(k, max_copy_workers))
    if max_copy_workers == 1:
        for i in range(k):
            _copy_set(i)
    else:
        with ThreadPoolExecutor(max_workers=max_copy_workers) as ex:
            futures = [ex.submit(_copy_set, i) for i in range(k)]
            for fut in as_completed(futures):
                fut.result()

    return overlay_disks, overlay_pflash_sets


def supports_chaining(self) -> bool:
    """Return whether cold rollout disks can be promoted across steps."""
    return True


def _prewarm_page_cache(
    self,
    overlay_disks: List[str],
    overlay_pflash_sets: List[List[str]],
) -> None:
    """Pre-warm OS page cache by reading overlay files (Option 2).

    Reads reflink-copied qcow2 files into page cache so that QEMU's
    -loadvm reads hit RAM instead of SSD (~4s vs ~14s per VM).
    All reads run in parallel via background shell processes.
    """
    files_to_warm = list(overlay_disks)
    for pf_set in overlay_pflash_sets:
        files_to_warm.extend(pf_set)

    if not files_to_warm:
        return

    t0 = time.time()
    # Read all files in parallel using background cat processes
    cmds = " & ".join(f"cat {shlex.quote(f)} > /dev/null" for f in files_to_warm)
    cmds += " & wait"
    try:
        self._run_on_host(cmds, timeout=120)
    except Exception as e:
        logger.warning("Parallel rollout: page cache pre-warm failed: %s", e)
        return
    elapsed = time.time() - t0
    logger.info(
        "Parallel rollout: pre-warmed %d files in %.1fs",
        len(files_to_warm),
        elapsed,
    )
