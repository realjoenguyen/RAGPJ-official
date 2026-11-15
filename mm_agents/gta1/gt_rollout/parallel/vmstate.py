"""External vmstate helpers for parallel rollout VMs."""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional, Tuple

from desktop_env.providers.singularity.constants import under_qmp_vmstate_reflink_root
from desktop_env.snapshot_gate import snapshot_slot

from .shared import (
    candidate_vmstate_copy_root,
    env_flag,
    per_candidate_vmstate_copies_enabled,
)
from scripts.python.qemu import QMPQEMUSnapshotManager


logger = logging.getLogger("desktopenv.agent")
_VMSTATE_LOAD_LOCK = threading.Lock()
COLD_LOAD_MAX_CONCURRENT_ENV = "GT_ROLLOUT_COLD_LOAD_MAX_CONCURRENT"
COLD_LOAD_DEFAULT_MAX_CONCURRENT = 8
COLD_LOAD_GATE_KIND = "gt-rollout-cold-load"


def cold_load_max_concurrent() -> int:
    """Return the safe cross-process limit for cold candidate restores."""
    raw = os.environ.get(
        COLD_LOAD_MAX_CONCURRENT_ENV,
        str(COLD_LOAD_DEFAULT_MAX_CONCURRENT),
    )
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        logger.warning(
            "Invalid %s=%r; using safe default %d",
            COLD_LOAD_MAX_CONCURRENT_ENV,
            raw,
            COLD_LOAD_DEFAULT_MAX_CONCURRENT,
        )
        return COLD_LOAD_DEFAULT_MAX_CONCURRENT


@contextlib.contextmanager
def cold_load_slot(ssh_host: Optional[str], vm_idx: int):
    """Gate one cold attach/load/detach transaction across worker processes."""
    limit = cold_load_max_concurrent()
    if limit <= 0:
        yield
        return

    started = time.monotonic()
    with snapshot_slot(
        ssh_host or "local",
        kind=COLD_LOAD_GATE_KIND,
        max_concurrent=limit,
        poll_s=0.1,
    ):
        waited = time.monotonic() - started
        logger.info(
            "Parallel rollout VM %d cold-load slot acquired in %.3fs (cap=%d)",
            vm_idx,
            waited,
            limit,
        )
        yield


def normalize_vmstate_path(path: str) -> str:
    """Return a stable lexical identity for a host vmstate path."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.abspath(os.path.expanduser(raw)))


def validate_candidate_vmstate_paths(
    owner,
    paths: List[str],
    k: int,
    *,
    log_label: str,
) -> None:
    """Fail closed unless an external-vmstate candidate manifest is isolated."""
    configured_device = getattr(owner, "_configured_vmstate_device", None)
    if callable(configured_device) and configured_device() is None:
        return

    if len(paths) != k:
        raise RuntimeError(
            f"{log_label}: external vmstate rollout requires exactly {k} "
            f"per-candidate paths, got {len(paths)}"
        )

    master = normalize_vmstate_path(owner._configured_vmstate_path() or "")
    seen = {}
    for idx, path in enumerate(paths):
        normalized = normalize_vmstate_path(path)
        if not normalized:
            raise RuntimeError(
                f"{log_label}: candidate {idx} has no isolated vmstate path"
            )
        if master and normalized == master:
            raise RuntimeError(
                f"{log_label}: candidate {idx} vmstate path aliases the configured "
                "master; refusing to load the shared external vmstate"
            )
        previous = seen.get(normalized)
        if previous is not None:
            raise RuntimeError(
                f"{log_label}: candidates {previous} and {idx} share vmstate "
                f"path {path!r}; every candidate requires a distinct copy"
            )
        seen[normalized] = idx


def _validate_candidate_vmstate_paths(
    self,
    paths: List[str],
    k: int,
    *,
    log_label: str,
) -> None:
    validate_candidate_vmstate_paths(self, paths, k, log_label=log_label)


def _configured_vmstate_device(self) -> Optional[str]:
    device = os.environ.get("OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE", "").strip()
    return device or None


def _external_vmstate_device(self, args: List[str]) -> Optional[str]:
    device = self._configured_vmstate_device()
    if not device:
        return None
    for arg in args:
        if (
            f"node-name={device}" in arg
            or f"id={device}" in arg
            or f"id={device}-drive" in arg
        ):
            return device
    return None


def _serialize_vmstate_loads(self) -> bool:
    if env_flag("GT_ROLLOUT_SERIAL_VMSTATE_LOAD", False):
        return True
    if getattr(self, "_force_serial_vmstate_load", False):
        return True
    if self._configured_vmstate_device() is not None:
        # QMP snapshot-load switches active qcow2 metadata. Independent QEMUs
        # may overlap only when each candidate has its own vmstate file.
        return not per_candidate_vmstate_copies_enabled()
    return False


def _vmstate_load_stagger_s() -> float:
    raw = os.environ.get("GT_ROLLOUT_VMSTATE_LOAD_STAGGER_S", "0.15")
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.15


def _load_snapshot_on_rollout_vm(
    self,
    vm_idx: int,
    qmp_port: int,
    serialize: Optional[bool] = None,
    vmstate_path: Optional[str] = None,
) -> None:
    """Restore an external-vmstate snapshot on a paused rollout VM."""
    timeout = float(os.environ.get("GT_ROLLOUT_QMP_LOAD_TIMEOUT", "180"))
    if self._configured_vmstate_device() and not vmstate_path:
        raise RuntimeError(
            f"rollout VM {vm_idx} requires an isolated per-candidate vmstate "
            "path; refusing to attach the shared external vmstate"
        )
    if self._configured_vmstate_device():
        validate_candidate_vmstate_paths(
            self,
            [vmstate_path],
            1,
            log_label=f"rollout VM {vm_idx}",
        )
    if serialize is None:
        serialize = self._serialize_vmstate_loads()
    connect_deadline = time.time() + float(
        os.environ.get("GT_ROLLOUT_QMP_CONNECT_TIMEOUT", "30")
    )
    mgr = QMPQEMUSnapshotManager(
        host="localhost",
        port=int(qmp_port),
        ssh_host=self.ssh_host,
        timeout=10.0,
    )
    while True:
        try:
            mgr.connect()
            break
        except Exception as exc:
            if time.time() >= connect_deadline:
                raise RuntimeError(
                    f"rollout VM {vm_idx} QMP did not become reachable "
                    f"on port {qmp_port}: {exc}"
                ) from exc
            time.sleep(0.5)
    try:
        lock = _VMSTATE_LOAD_LOCK if serialize else contextlib.nullcontext()
        with lock:
            with cold_load_slot(self.ssh_host, vm_idx):
                try:
                    self._ensure_vmstate_blockdev(mgr, vmstate_path=vmstate_path)
                    mgr.loadvm(
                        self.snapshot_name,
                        timeout=timeout,
                        include_vmstate_device=True,
                    )
                finally:
                    if self._configured_vmstate_device() and vmstate_path:
                        self._detach_vmstate_blockdev(mgr)
    finally:
        mgr.close()


def _configured_vmstate_path(self) -> Optional[str]:
    vmstate_dir = os.environ.get("OSWORLD_QMP_VMSTATE_DIR", "").strip()
    if vmstate_dir:
        return os.path.join(vmstate_dir, "vmstate.qcow2")
    cached_path = getattr(self, "_vmstate_path", None)
    if cached_path:
        return cached_path
    base_args = getattr(self, "_base_qemu_args", None)
    if base_args:
        path = self._extract_vmstate_path_from_args(base_args)
        if path:
            self._vmstate_path = path
            return path
    return None


def _extract_vmstate_path_from_args(self, args: List[str]) -> Optional[str]:
    device = self._configured_vmstate_device()
    if not device:
        return None

    def _to_host_path(path: str) -> str:
        converter = getattr(self, "_container_to_host", None)
        if callable(converter):
            return converter(path)
        return path

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "-blockdev" and i + 1 < len(args):
            val = args[i + 1]
            if f"node-name={device}-file" in val or (
                f"node-name={device}" in val and "filename=" in val
            ):
                match = re.search(r"(?:^|,)filename=([^,]+)", val)
                if match:
                    return _to_host_path(match.group(1))
            i += 2
            continue
        if arg == "-drive" and i + 1 < len(args):
            val = args[i + 1]
            if (
                f"node-name={device}" in val
                or f"id={device}" in val
                or f"id={device}-drive" in val
            ):
                match = re.search(r"(?:^|,)file=([^,]+)", val)
                if match:
                    return _to_host_path(match.group(1))
            i += 2
            continue
        i += 1
    return None


# Host-wide free-space admission for full-copy fan-outs on tmpfs (candidate
# vmstate copies, warm-reload disk copies).  Under one flock per destination
# filesystem (a host-local ledger keyed by device id) it waits until free
# bytes minus in-flight reservations cover the copies plus headroom, then
# records a reservation and releases the lock before copying.  Reservations
# are released when the copies finish (statvfs then accounts for them) and
# expire on their own if the worker dies.
# ponytail: a reservation keeps its full size while its copy is partly
# written, so admission is briefly conservative; subtract du of the
# destination if that ever costs throughput.
_SPACE_ADMISSION_SCRIPT = r"""
set -euo pipefail
base=$1 root=$2 headroom=$3 timeout=$4 hold=$5 rid=$6
shift 6
num() { [[ $1 =~ ^[0-9]+$ ]] || { echo "bad probe value: '$1'" >&2; exit 2; }; }
mkdir -p "$root"
dir="$base/osworld-copy-admission-$(id -u)/dev-$(stat -c %d "$root")"
mkdir -p "$dir"
copy=0
while (( $# )); do
  size=$(du -B1 "$1" | cut -f1); num "$size"
  copy=$(( copy + $2 * size )); shift 2
done
need=$(( copy + headroom ))
total=$(df -P -B1 "$root" | awk 'NR==2{print $2}'); num "$total"
if (( need > total )); then
  echo "TOOBIG need=$need total=$total"; exit 0
fi
start=$SECONDS
while :; do
  exec 9>>"$dir/lock"
  flock 9
  now=$(date +%s); reserved=0
  for f in "$dir"/*.res; do
    [ -e "$f" ] || continue
    if read -r bytes exp < "$f" && (( exp >= now )); then
      reserved=$(( reserved + bytes ))
    else
      rm -f "$f"
    fi
  done
  avail=$(df -P -B1 "$root" | awk 'NR==2{print $4}'); num "$avail"
  if (( avail - reserved >= need )); then
    echo "$copy $(( now + hold ))" > "$dir/$rid.res"
    exec 9>&-
    echo "OK $dir/$rid.res waited=$(( SECONDS - start )) copy=$copy avail=$avail reserved=$reserved"
    exit 0
  fi
  exec 9>&-
  if (( SECONDS - start >= timeout )); then
    echo "TIMEOUT need=$need avail=$avail reserved=$reserved"; exit 0
  fi
  sleep 1
done
"""

# Set while an admission is held so copies inside it (warm reload: disks,
# then vmstate) do not take a second reservation and wait on themselves.
_ADMISSION_HELD: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "copy_admission_held", default=False
)


@contextlib.contextmanager
def admit_host_copies(
    owner,
    sources: List[Tuple[str, int]],
    dest_dir: str,
    *,
    copy_timeout_s: int,
    log_label: str,
):
    """Hold one host-wide free-space reservation for k full copies of each src."""
    # Copies of a master on the reflink root share its blocks: nothing to admit
    # (only when the copies also land on the root: GT_ROLLOUT_VMSTATE_COPY_BASE
    # can move them to another filesystem, where they are full copies).
    sources = [
        (src, k)
        for src, k in sources
        if src and k > 0 and not (
            under_qmp_vmstate_reflink_root(src)
            and under_qmp_vmstate_reflink_root(candidate_vmstate_copy_root(src))
        )
    ]
    if (
        not sources
        or _ADMISSION_HELD.get()
        or not env_flag("GT_ROLLOUT_COPY_ADMISSION", True)
    ):
        yield
        return
    headroom = int(
        float(os.environ.get("GT_ROLLOUT_COPY_ADMISSION_HEADROOM_GB", "4")) * 2**30
    )
    timeout = int(os.environ.get("GT_ROLLOUT_COPY_ADMISSION_TIMEOUT_S", "900"))
    base = os.environ.get("GT_ROLLOUT_COPY_ADMISSION_DIR", "/tmp")
    # Outlive _run_on_host's four SSH attempts per copy before expiring.
    hold = 4 * copy_timeout_s + 60
    rid = f"{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
    args = [base, dest_dir, headroom, timeout, hold, rid]
    for src, k in sources:
        args += [src, k]
    cmd = "bash -c " + shlex.quote(_SPACE_ADMISSION_SCRIPT) + " admission "
    cmd += " ".join(shlex.quote(str(a)) for a in args)
    try:
        out = owner._run_on_host(cmd, timeout=timeout + 60).strip()
    except Exception as exc:
        # Fail open like snapshot_gate: a broken probe must not stop rollouts.
        logger.warning("%s: copy space admission unavailable: %s", log_label, exc)
        out = ""
    status, _, detail = out.partition(" ")
    if status in ("TOOBIG", "TIMEOUT"):
        raise RuntimeError(
            f"{log_label}: not enough free space on the host for copies of "
            f"{sources} in {dest_dir} ({status} {detail})"
        )
    reservation = detail.split(" ", 1)[0] if status == "OK" else ""
    if reservation and "waited=0 " not in detail:
        logger.warning("%s: waited for host copy space: %s", log_label, detail)
    token = _ADMISSION_HELD.set(True)
    try:
        yield
    finally:
        _ADMISSION_HELD.reset(token)
        if reservation:
            owner._run_on_host_nofail(f"rm -f {shlex.quote(reservation)}")


def delete_candidate_vmstate_copy(owner, path: Optional[str]) -> None:
    """Free one candidate copy as soon as its VM loaded and detached it."""
    if path:
        owner._run_on_host_nofail(f"rm -f {shlex.quote(path)}")


def _candidate_vmstate_copy_dir(self) -> Optional[str]:
    master = self._configured_vmstate_path()
    if not master:
        return None
    return candidate_vmstate_copy_root(master)


def prepare_candidate_vmstate_copies(
    owner,
    k: int,
    *,
    copy_dir_prefix: str,
    log_label: str,
) -> List[str]:
    configured_device = getattr(owner, "_configured_vmstate_device", None)
    if callable(configured_device) and configured_device() is None:
        return []
    if not per_candidate_vmstate_copies_enabled():
        raise RuntimeError(
            f"{log_label}: external vmstate rollout requires isolated "
            "per-candidate copies; set GT_ROLLOUT_VMSTATE_COPIES=per_candidate"
        )
    master = owner._configured_vmstate_path()
    copy_root = owner._candidate_vmstate_copy_dir()
    if not master or not copy_root:
        raise RuntimeError(
            f"{log_label}: per-candidate vmstate copies requested but the "
            f"vmstate copy source or destination is unavailable "
            f"(source={master!r}, destination={copy_root!r})"
        )
    copy_dir = os.path.join(
        copy_root,
        f"{copy_dir_prefix}_{os.getpid()}_{int(time.time() * 1000)}",
    )
    owner._run_on_host(f"mkdir -p {shlex.quote(copy_dir)}", timeout=10)
    paths = [os.path.join(copy_dir, f"rollout_{i}_vmstate.qcow2") for i in range(k)]

    t0 = time.time()

    def _copy(path: str) -> None:
        owner._run_on_host(
            "cp --reflink=auto --sparse=always "
            f"{shlex.quote(master)} {shlex.quote(path)}",
            timeout=180,
        )

    try:
        with admit_host_copies(
            owner,
            [(master, k)],
            copy_dir,
            copy_timeout_s=180,
            log_label=log_label,
        ):
            with ThreadPoolExecutor(max_workers=max(1, k)) as ex:
                futures = [ex.submit(_copy, path) for path in paths]
                for fut in as_completed(futures):
                    fut.result()
        validate_candidate_vmstate_paths(
            owner,
            paths,
            k,
            log_label=log_label,
        )
    except Exception:
        owner._run_on_host_nofail(f"rm -rf {shlex.quote(copy_dir)}")
        raise
    logger.info(
        "%s: copied vmstate to %d per-candidate files in %.1fs",
        log_label,
        k,
        time.time() - t0,
    )
    return paths


def _prepare_candidate_vmstate_copies(self, k: int) -> List[str]:
    return prepare_candidate_vmstate_copies(
        self,
        k,
        copy_dir_prefix=f"cold_{self._rollout_artifact_token()}",
        log_label="Parallel rollout",
    )


def cleanup_candidate_vmstate_copies(owner, paths: List[str]) -> None:
    if not paths:
        return
    parents = {os.path.dirname(path) for path in paths}
    for parent in parents:
        owner._run_on_host_nofail(f"rm -rf {shlex.quote(parent)}")


def _cleanup_candidate_vmstate_copies(self, paths: List[str]) -> None:
    cleanup_candidate_vmstate_copies(self, paths)


def _ensure_vmstate_blockdev(
    self,
    mgr: QMPQEMUSnapshotManager,
    vmstate_path: Optional[str] = None,
) -> bool:
    return ensure_owner_vmstate_blockdev(self, mgr, vmstate_path=vmstate_path)


def ensure_owner_vmstate_blockdev(
    owner,
    mgr: QMPQEMUSnapshotManager,
    vmstate_path: Optional[str] = None,
) -> bool:
    device = owner._configured_vmstate_device()
    path = vmstate_path or owner._configured_vmstate_path()
    if not device or not path:
        return False
    return ensure_vmstate_blockdev(mgr, device=device, path=path)


def ensure_vmstate_blockdev(
    mgr: QMPQEMUSnapshotManager,
    *,
    device: str,
    path: str,
) -> bool:
    try:
        blocks = mgr._qmp_execute("query-block", timeout=10.0) or []
        if any(
            ((block.get("inserted") or {}).get("node-name") == device)
            or block.get("node-name") == device
            for block in blocks
        ):
            return False
    except Exception:
        pass
    try:
        nodes = mgr._qmp_execute("query-named-block-nodes", timeout=10.0) or []
        if any(node.get("node-name") == device for node in nodes):
            return False
    except Exception:
        pass

    file_node = f"{device}-file"
    file_args = {
        "driver": "file",
        "node-name": file_node,
        "filename": path,
        "locking": "off",
    }
    if under_qmp_vmstate_reflink_root(path):
        # Same as config.sh: no page cache on top of the tmpfs-backed image.
        file_args["cache"] = {"direct": True}
    mgr._qmp_execute("blockdev-add", file_args, timeout=10.0)
    qcow2_args = {
        "driver": "qcow2",
        "node-name": device,
        "file": file_node,
    }
    mgr._qmp_execute("blockdev-add", qcow2_args, timeout=10.0)
    return True


def _detach_vmstate_blockdev(self, mgr: QMPQEMUSnapshotManager) -> None:
    detach_owner_vmstate_blockdev(self, mgr)


def detach_owner_vmstate_blockdev(owner, mgr: QMPQEMUSnapshotManager) -> None:
    device = owner._configured_vmstate_device()
    if not device:
        return
    detach_vmstate_blockdev(mgr, device=device)


def detach_vmstate_blockdev(mgr: QMPQEMUSnapshotManager, *, device: str) -> None:
    delete_errors = []
    for drive_id in (device, f"{device}-drive"):
        try:
            mgr._qmp_execute(
                "human-monitor-command",
                {"command-line": f"drive_del {drive_id}"},
                timeout=10.0,
            )
        except Exception as exc:
            delete_errors.append(f"drive_del {drive_id}: {exc}")
    for node in (device, f"{device}-file"):
        try:
            mgr._qmp_execute("blockdev-del", {"node-name": node}, timeout=10.0)
        except Exception as exc:
            delete_errors.append(f"blockdev-del {node}: {exc}")

    verification_errors = []
    present_nodes = set()
    try:
        blocks = mgr._qmp_execute("query-block", timeout=10.0) or []
        for block in blocks:
            node_name = block.get("node-name")
            inserted_name = (block.get("inserted") or {}).get("node-name")
            if node_name:
                present_nodes.add(node_name)
            if inserted_name:
                present_nodes.add(inserted_name)
    except Exception as exc:
        verification_errors.append(f"query-block: {exc}")
    try:
        nodes = mgr._qmp_execute("query-named-block-nodes", timeout=10.0) or []
        present_nodes.update(
            node.get("node-name") for node in nodes if node.get("node-name")
        )
    except Exception as exc:
        verification_errors.append(f"query-named-block-nodes: {exc}")

    if verification_errors:
        detail = "; ".join(verification_errors + delete_errors)
        raise RuntimeError(
            f"could not verify external vmstate detach for {device}: {detail}"
        )
    remaining = sorted(present_nodes.intersection({device, f"{device}-file"}))
    if remaining:
        detail = "; ".join(delete_errors) or "delete commands returned without error"
        raise RuntimeError(
            f"external vmstate detach incomplete for {device}; "
            f"nodes still present: {remaining} ({detail})"
        )
