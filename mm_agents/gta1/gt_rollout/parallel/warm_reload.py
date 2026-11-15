"""Warm VM pool reload orchestration."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import os
import re
import shlex
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from .shared import (
    add_parallel_timing,
    make_parallel_manager_timing,
)
from .warm_clock import time
from .vmstate import admit_host_copies, delete_candidate_vmstate_copy
from scripts.python.qemu import QMPQEMUSnapshotManager


logger = logging.getLogger("desktopenv.agent")


def _pool_artifact_token(self) -> str:
    """Return a process- and pool-unique token for host-side artifacts."""
    token = getattr(self, "_warm_pool_artifact_token", None)
    if not token:
        token = f"{os.getpid()}_{uuid.uuid4().hex}"
        self._warm_pool_artifact_token = token
    return token


def _warm_overlay_dir(self) -> str:
    """Return a unique host directory for this warm reload's delta disks."""
    configured_base = os.environ.get("GT_ROLLOUT_WARM_OVERLAY_BASE")
    if configured_base:
        leaf = os.path.basename(self.storage_base.rstrip("/")) or "storage"
        safe_leaf = re.sub(r"[^A-Za-z0-9_.-]+", "_", leaf)
        digest = hashlib.md5(self.storage_base.encode("utf-8")).hexdigest()[:8]
        root = os.path.join(configured_base, f"{safe_leaf}-{digest}")
    else:
        root = os.path.join(self.storage_base, "gt_rollout_warm_overlays")
    pool_root = os.path.join(root, f"pool_{_pool_artifact_token(self)}")
    return os.path.join(pool_root, f"reload_{self._reload_generation:04d}")


def _swap_active_disk_via_mirror(
    self,
    idx: int,
    qmp_port: int,
    target_path: str,
    timeout: float = 60.0,
) -> None:
    """Pivot ide0-hd0 onto the prepared candidate disk via drive-mirror.

    HMP ``change`` cannot replace the medium of a non-removable ide-hd
    (QEMU rejects it with "Device 'ide0-hd0' is not removable"), so swap at
    the block layer instead: a sync=none mirror job on the stopped VM is
    ready immediately, and block-job-complete pivots the device onto the
    prepared full copy without touching the device topology loadvm expects.
    """
    job_id = f"warm-disk-swap-{idx}"
    mgr = QMPQEMUSnapshotManager(
        host="localhost",
        port=int(qmp_port),
        ssh_host=self.ssh_host,
        timeout=10.0,
    )
    mgr.connect()
    try:
        mgr._qmp_execute(
            "drive-mirror",
            {
                "device": "ide0-hd0",
                "job-id": job_id,
                "target": target_path,
                "format": "qcow2",
                "mode": "existing",
                "sync": "none",
            },
            timeout=10.0,
        )
        deadline = time.time() + timeout
        while True:
            jobs = mgr._qmp_execute("query-block-jobs", timeout=5.0) or []
            job = next((j for j in jobs if j.get("device") == job_id), None)
            if job is None:
                raise RuntimeError(
                    f"warm VM {idx} disk mirror job disappeared before ready"
                )
            if job.get("ready"):
                break
            if time.time() >= deadline:
                raise RuntimeError(
                    f"warm VM {idx} disk mirror not ready after {timeout}s: {job!r}"
                )
            time.sleep(0.05)
        mgr._qmp_execute("block-job-complete", {"device": job_id}, timeout=10.0)
        while True:
            jobs = mgr._qmp_execute("query-block-jobs", timeout=5.0) or []
            if not any(j.get("device") == job_id for j in jobs):
                break
            if time.time() >= deadline:
                raise RuntimeError(
                    f"warm VM {idx} disk mirror pivot did not conclude "
                    f"within {timeout}s"
                )
            time.sleep(0.05)
    finally:
        mgr.close()


def warm_reload(
    self,
    main_qcow2_host_path: str,
    main_snapshot_mgr,
    *,
    pause_after_recovery: bool = False,
    main_released_event: Optional[threading.Event] = None,
) -> bool:
    """Refresh all warm VMs with main VM's new savevm snapshot."""
    k = len(self._pids)
    if k == 0:
        return False

    manager_timing = make_parallel_manager_timing()
    self._last_manager_timing = manager_timing
    t0 = time.time()

    try:
        t_phase = time.time()
        main_snapshot_mgr._send_command("stop")
        elapsed = time.time() - t_phase
        add_parallel_timing(
            manager_timing,
            "parallel_pause_main_s",
            elapsed,
        )
        logger.info("Warm reload: pause main VM: %.1fs", elapsed)

        success = self._reload_parallel(
            k,
            main_qcow2_host_path,
            main_snapshot_mgr,
            pause_after_recovery=pause_after_recovery,
            main_released_event=main_released_event,
        )

        elapsed = time.time() - t0
        ok_count = sum(success)
        logger.info("Warm reload: %d/%d VMs reloaded in %.1fs", ok_count, k, elapsed)

        if ok_count == k:
            return True
        logger.warning(
            "Warm reload: %d VMs failed, falling back to cold launch",
            k - ok_count,
        )
        self.shutdown()
        return False

    except Exception as e:
        logger.error("Warm reload failed: %s", e)
        try:
            main_snapshot_mgr._send_command("cont")
        except Exception:
            pass
        self.shutdown()
        return False

    finally:
        # Selection may be waiting to start its reference-main loadvm. Never
        # leave that waiter blocked, including early copy/load failures.
        if main_released_event is not None:
            main_released_event.set()


def resume_prefetched_candidates(self) -> bool:
    """Resume candidate VMs paused after async warm-reload prefetch."""
    k = len(self._pids)
    if k == 0:
        return False

    def _resume(idx: int) -> bool:
        try:
            self._hmp_commands(self._port_pairs[idx][1], ["cont"], timeout=10)
            return True
        except Exception as exc:
            logger.error("Warm prefetch VM %d resume failed: %s", idx, exc)
            return False

    with ThreadPoolExecutor(max_workers=k) as executor:
        resumed = list(executor.map(_resume, range(k)))
    if all(resumed):
        logger.info("Warm prefetch: resumed %d/%d candidate VMs", k, k)
        return True
    logger.error(
        "Warm prefetch: only %d/%d candidate VMs resumed",
        sum(resumed),
        k,
    )
    return False


def _ensure_ficlone_helper(self) -> str:
    """Install a FICLONE helper script on the host and return its path."""
    path = getattr(self, "_ficlone_helper", None)
    if path:
        return path

    body = (
        "import sys, os, fcntl, threading\n"
        "pairs = sys.argv[1:]\n"
        "def _clone(src, dst):\n"
        "    s = os.open(src, os.O_RDONLY)\n"
        "    d = os.open(dst, os.O_WRONLY | os.O_TRUNC)\n"
        "    fcntl.ioctl(d, 0x40049409, s)\n"
        "    os.fsync(d)\n"
        "    sz = os.fstat(d).st_size\n"
        "    os.posix_fadvise(d, 0, sz, os.POSIX_FADV_DONTNEED)\n"
        "    os.close(s); os.close(d)\n"
        "threads = []\n"
        "for i in range(0, len(pairs), 2):\n"
        "    t = threading.Thread(target=_clone, args=(pairs[i], pairs[i+1]))\n"
        "    t.start(); threads.append(t)\n"
        "for t in threads: t.join()\n"
    )
    encoded = base64.b64encode(body.encode()).decode()
    path = f"/tmp/warm_pool_ficlone_{_pool_artifact_token(self)}.py"
    self._run_on_host(
        f"echo {encoded} | base64 -d > {shlex.quote(path)}",
        timeout=10,
    )
    self._ficlone_helper = path
    return path


def _hmp_block_filename(info: str, device: str) -> Optional[str]:
    """Extract one device's exact active filename from HMP ``info block``."""
    clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", str(info or ""))
    clean = clean.replace("\r", "").replace("\x08", "").replace("\x7f", "")
    device_record = re.compile(rf"^{re.escape(device)}(?:\s+\([^)]*\))?:\s*(.*)$")
    for raw_line in clean.splitlines():
        match = device_record.match(raw_line.strip())
        if not match:
            continue
        payload = match.group(1).strip()
        try:
            fields = shlex.split(payload)
        except ValueError:
            fields = payload.split()
        for field in fields:
            if field.startswith("file="):
                return field.split("=", 1)[1]

        # Newer QEMU renders ``device (#node): /path (qcow2)`` instead of
        # key/value fields. Keep this anchored to the device record so an
        # echoed ``change ... /path`` command cannot satisfy verification.
        path_match = re.match(r"(.+?)\s+\([^)]*\)(?:\s|$)", payload)
        if path_match:
            raw_path = path_match.group(1).strip()
            try:
                parsed_path = shlex.split(raw_path)
            except ValueError:
                parsed_path = []
            if len(parsed_path) == 1:
                return parsed_path[0]
            return raw_path.strip("'\"")
        return None
    return None


def _verify_active_overlay(
    self,
    idx: int,
    monitor_port: int,
    expected_overlay: str,
) -> None:
    """Fail closed unless QEMU reports the expected active candidate disk."""
    responses = self._hmp_commands(
        monitor_port,
        ["info block ide0-hd0"],
        timeout=10.0,
    )
    raw = responses[0] if len(responses) == 1 else ""
    if "(qemu)" not in raw:
        raise RuntimeError(
            f"warm VM {idx} active-disk probe did not return an HMP prompt"
        )
    active_filename = _hmp_block_filename(raw, "ide0-hd0")
    if not active_filename:
        raise RuntimeError(
            f"warm VM {idx} active-disk probe did not report ide0-hd0: {raw[-300:]!r}"
        )
    expected = os.path.normpath(expected_overlay)
    actual = os.path.normpath(active_filename)
    if actual != expected:
        raise RuntimeError(
            f"warm VM {idx} active disk mismatch: expected {expected!r}, "
            f"reported {actual!r}"
        )
    logger.info("Warm reload VM %d: active disk verified: %s", idx, actual)


def _reload_parallel(
    self,
    k: int,
    main_qcow2: str,
    main_snapshot_mgr,
    *,
    pause_after_recovery: bool = False,
    main_released_event: Optional[threading.Event] = None,
) -> List[bool]:
    """Stop warm VMs → freeze main backing → resume main → loadvm + cont."""
    success = [False] * k
    self._force_serial_vmstate_load = False

    if self._env_flag("GT_ROLLOUT_REQUIRE_SCREENSHOT_DIVERGENCE", False):
        with ThreadPoolExecutor(max_workers=k) as ex:
            baseline_hashes: List[Optional[str]] = list(
                ex.map(
                    lambda i: self._warm_screenshot_hash(
                        i,
                        self._port_pairs[i][0],
                    ),
                    range(k),
                )
            )
        logger.info(
            "Warm reload: baseline hashes before stop: %s",
            [h or "?" for h in baseline_hashes],
        )
    else:
        # Recovery only consults these hashes when divergence checking is on.
        # Avoid K redundant QMP/HTTP captures (and remote SSH forwards) in the
        # default stable-frame recovery mode.
        baseline_hashes = [None] * k

    t_phase = time.time()

    def _stop_vm(idx: int) -> bool:
        try:
            self._hmp_commands(self._port_pairs[idx][1], ["stop"], timeout=10)
            return True
        except Exception as e:
            logger.error("Warm reload VM %d stop failed: %s", idx, e)
            return False

    with ThreadPoolExecutor(max_workers=k) as ex:
        stop_results = list(ex.map(_stop_vm, range(k)))
    elapsed = time.time() - t_phase
    add_parallel_timing(
        getattr(self, "_last_manager_timing", {}),
        "parallel_vm_stop_s",
        elapsed,
    )
    logger.info("Warm reload: phase1 stop warm VMs: %.1fs", elapsed)
    if not all(stop_results):
        try:
            main_snapshot_mgr._send_command("cont")
        except Exception:
            pass
        return success

    t_phase = time.time()
    old_disks = self._disk_paths[:k]
    overlay_dir = self._warm_overlay_dir()
    overlay_paths = [
        os.path.join(overlay_dir, f"warm_{i}_disk.qcow2") for i in range(k)
    ]
    registry = self._get_overlay_registry()
    # One reservation for the disk copies and the vmstate copies that follow:
    # admitting them separately lets workers hold disk space while each waits
    # for vmstate space that only another stuck worker could free.
    # ponytail: assumes overlays and vmstate copies share one filesystem (the
    # /dev/shm default); separate filesystems would need per-device ledgers.
    copy_space = contextlib.ExitStack()
    try:
        vmstate_master = (
            self._configured_vmstate_path()
            if self._configured_vmstate_device()
            else None
        )
        copy_space.enter_context(
            admit_host_copies(
                self,
                [(main_qcow2, k), (vmstate_master, k)],
                overlay_dir,
                copy_timeout_s=120 + 180,
                log_label="Warm reload",
            )
        )
        self._run_on_host(
            f"rm -rf {shlex.quote(overlay_dir)} && mkdir -p {shlex.quote(overlay_dir)}",
            timeout=30,
        )

        # Full copies of the paused main disk, not thin -b overlays: QMP
        # snapshot-load auto-targets every writable qcow2 device, so each
        # candidate disk must carry the main disk's internal snapshot table
        # itself — the same contract the cold-launch disk copies satisfy.
        def _copy_disk(dst: str) -> None:
            self._run_on_host(
                "cp --reflink=auto --sparse=always -- "
                f"{shlex.quote(main_qcow2)} {shlex.quote(dst)}",
                timeout=120,
            )

        with ThreadPoolExecutor(max_workers=k) as ex:
            list(ex.map(_copy_disk, overlay_paths))
        self._warm_overlay_dirs.add(overlay_dir)
        for overlay in overlay_paths:
            registry.register(overlay, role="warm-disk", owned=True)
        self._owned_disk_paths.update(overlay_paths)
    except Exception as e:
        copy_space.close()
        logger.error(
            "Warm reload: candidate disk copy failed; aborting reload: %s",
            e,
        )
        self._run_on_host_nofail(f"rm -rf {shlex.quote(overlay_dir)}")
        for overlay in overlay_paths:
            self._owned_disk_paths.discard(overlay)
            registry.discard(overlay)
        try:
            main_snapshot_mgr._send_command("cont")
        except Exception:
            pass
        return success
    elapsed = time.time() - t_phase
    add_parallel_timing(
        getattr(self, "_last_manager_timing", {}),
        "parallel_overlay_s",
        elapsed,
    )
    logger.info("Warm reload: phase2 create %d overlays: %.1fs", k, elapsed)

    t_phase = time.time()
    main_snapshot_mgr._send_command("cont")
    elapsed = time.time() - t_phase
    add_parallel_timing(
        getattr(self, "_last_manager_timing", {}),
        "parallel_resume_main_s",
        elapsed,
    )
    logger.info("Warm reload: phase3 resume main: %.1fs", elapsed)
    candidate_vmstates: List[str] = []
    try:
        t_phase = time.time()
        candidate_vmstates = self._prepare_candidate_vmstate_copies(k)
        self._validate_candidate_vmstate_paths(
            candidate_vmstates,
            k,
            log_label="Warm reload",
        )
        add_parallel_timing(
            getattr(self, "_last_manager_timing", {}),
            "parallel_vmstate_copy_s",
            time.time() - t_phase,
        )
        # The main disk and external vmstate inputs are now immutable in
        # per-candidate copies.  Selection may safely start reference-main
        # loadvm while candidate load/recovery continues below.
        if main_released_event is not None:
            main_released_event.set()
    except Exception as e:
        self._cleanup_candidate_vmstate_copies(candidate_vmstates)
        logger.error("Warm reload: candidate vmstate copy failed: %s", e)
        return success
    finally:
        copy_space.close()

    t_phase = time.time()
    loadvm_times = [0.0] * k
    recovery_times = [0.0] * k

    def _loadvm(idx: int) -> bool:
        try:
            t_loadvm = time.time()
            monitor_port = self._port_pairs[idx][1]
            qmp_port = self._qmp_ports[idx] if idx < len(self._qmp_ports) else None
            vmstate_path = (
                candidate_vmstates[idx] if idx < len(candidate_vmstates) else None
            )
            if qmp_port is None:
                raise RuntimeError(
                    f"warm VM {idx} has no QMP port; a non-removable ide-hd "
                    "medium can only be swapped via QMP drive-mirror"
                )
            _swap_active_disk_via_mirror(self, idx, qmp_port, overlay_paths[idx])
            if os.environ.get("OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE", "").strip():
                try:
                    self._load_snapshot_via_qmp(
                        idx,
                        qmp_port,
                        vmstate_path=vmstate_path,
                    )
                except Exception:
                    if self._serialize_vmstate_loads():
                        raise
                    self._force_serial_vmstate_load = True
                    logger.warning(
                        "Warm reload VM %d concurrent QMP load failed; "
                        "retrying serialized and using serialized vmstate loads "
                        "for the rest of this reload (resets next reload)",
                        idx,
                    )
                    self._load_snapshot_via_qmp(
                        idx,
                        qmp_port,
                        serialize=True,
                        vmstate_path=vmstate_path,
                    )
                # Loaded and detach verified: free this copy now.
                delete_candidate_vmstate_copy(self, vmstate_path)
            else:
                # The full disk copy carries the internal snapshot (vmstate
                # included when no external vmstate device is configured).
                self._hmp_commands(
                    monitor_port,
                    [
                        f"loadvm {self.snapshot_name}",
                        "cont",
                    ],
                    timeout=60,
                )
            _verify_active_overlay(
                self,
                idx,
                monitor_port,
                overlay_paths[idx],
            )
            # Keep the replacement disk tied to the existing launcher PID as
            # soon as QEMU proves it active; old disk records are discarded
            # only after every candidate has passed this verification.
            registry.bind_pid(overlay_paths[idx], self._pids[idx])
            loadvm_times[idx] = time.time() - t_loadvm
        except Exception as e:
            loadvm_times[idx] = time.time() - t_loadvm
            logger.error("Warm reload VM %d loadvm failed: %s", idx, e)
            return False
        server_port, monitor_port = self._port_pairs[idx]
        t_recovery = time.time()
        recovered = self._wait_for_guest_recovery(
            idx,
            server_port,
            monitor_port,
            baseline_hashes[idx],
            timeout=30.0,
        )
        recovery_times[idx] = time.time() - t_recovery
        if recovered and pause_after_recovery:
            try:
                self._hmp_commands(monitor_port, ["stop"], timeout=10)
                logger.info("Warm prefetch VM %d: recovered and paused", idx)
            except Exception as exc:
                logger.error("Warm prefetch VM %d pause failed: %s", idx, exc)
                return False
        return recovered

    try:
        with ThreadPoolExecutor(max_workers=k) as ex:
            success = list(ex.map(_loadvm, range(k)))
    finally:
        if candidate_vmstates and not all(success):
            logger.error(
                "Warm reload: candidate load/recovery failed; shutting down "
                "candidate VMs before deleting their vmstate generation"
            )
            self.shutdown()
        self._cleanup_candidate_vmstate_copies(candidate_vmstates)
    elapsed = time.time() - t_phase
    add_parallel_timing(
        getattr(self, "_last_manager_timing", {}),
        "loadvm_s",
        max(loadvm_times, default=0.0),
    )
    add_parallel_timing(
        getattr(self, "_last_manager_timing", {}),
        "recovery_s",
        max(recovery_times, default=0.0),
    )
    logger.info("Warm reload: phase4 loadvm+cont+recovery: %.1fs", elapsed)
    if all(success):
        self._disk_paths = overlay_paths
        self._reload_generation += 1
        for disk in old_disks:
            if disk not in overlay_paths:
                self._run_on_host_nofail(f"rm -f {shlex.quote(disk)}")
                self._owned_disk_paths.discard(disk)
                registry.discard(disk)
    return success
