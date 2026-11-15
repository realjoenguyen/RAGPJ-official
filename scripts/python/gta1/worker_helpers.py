"""Utility helpers for worker modules: env creation, monitor labels, task I/O, cleanup."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import inspect
import json
import logging
import os
import re
import requests
import shlex
import signal
import socket
import subprocess
import sys
import time
from typing import Callable, Optional, Tuple
from multiprocessing import current_process
from pathlib import Path

from desktop_env.desktop_env import DesktopEnv
from desktop_env.providers.base import DEFAULT_RAM_SIZE, resolve_task_cpu_cores
from desktop_env.utils.logging_utils import create_simple_pacific_time_formatter
from gta1.aws_utils import (
    _register_aws_instance,
)
from gta1.preflight import (
    docker_host_running_container_count as _docker_host_running_container_count,
    docker_host_max_containers as _docker_host_max_containers,
    singularity_host_running_vm_count as _singularity_host_running_vm_count,
    singularity_host_max_vms as _singularity_host_max_vms,
)

logger = logging.getLogger("desktopenv.worker")

# Constants
DEFAULT_SCREEN_SIZE = (1920, 1080)
TASK_QUEUE_TIMEOUT = 5
ENV_RESET_SLEEP = 15
RESUMED_ERROR_SINGULARITY_RAM_SIZE = "7G"
_RUNTIME_LOG_FMT = (
    "[%(asctime)s %(levelname)s %(module)s/%(lineno)d-%(processName)s] %(message)s"
)
_RUNTIME_MIRROR_EXCLUDED_LOGGERS = {
    "desktopenv.setup",
    "desktopenv.getters.chrome",
    "desktopenv.metrics.chrome",
    "desktopenv.metrics.utils",
}


class _BestEffortRuntimeFileHandler(logging.FileHandler):
    """Task runtime log mirror that drops transient logging I/O failures."""

    _SUPPRESSED_LOG_IO_ERRORS = (
        BrokenPipeError,
        BlockingIOError,
        ValueError,
        OSError,
    )

    def handleError(self, record: logging.LogRecord) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, self._SUPPRESSED_LOG_IO_ERRORS):
            return
        super().handleError(record)

    def flush(self) -> None:
        try:
            super().flush()
        except self._SUPPRESSED_LOG_IO_ERRORS:
            return

    def close(self) -> None:
        try:
            super().close()
        except self._SUPPRESSED_LOG_IO_ERRORS:
            return


# Lock for thread-safe writes to vm_manifest*.jsonl
try:
    import threading as _threading

    _vm_manifest_lock = _threading.Lock()
except Exception:
    _vm_manifest_lock = None


# ---------------------------------------------------------------------------
# VM manifest & registration
# ---------------------------------------------------------------------------


def _safe_manifest_session_id(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id.strip())
    return safe[:128] or "session"


def _cleanup_marker_raw_session_id(session_id: str | None = None) -> str | None:
    """Return the trimmed run session identifier for exact payload matching."""
    if session_id is None:
        session_id = os.environ.get("OSWORLD_RUN_SESSION_ID")
    session_id = str(session_id or "").strip()
    return session_id or None


def _cleanup_marker_session_id(session_id: str | None = None) -> str | None:
    """Return the filename-safe run session identifier, if one exists."""
    raw_session_id = _cleanup_marker_raw_session_id(session_id)
    return _safe_manifest_session_id(raw_session_id) if raw_session_id else None


def _cleanup_marker_filename_token(session_id: str | None = None) -> str | None:
    """Return readable, collision-resistant filename token for run session."""
    raw_session_id = _cleanup_marker_raw_session_id(session_id)
    if not raw_session_id:
        return None
    digest = hashlib.sha256(raw_session_id.encode("utf-8")).hexdigest()[:12]
    return f"{_cleanup_marker_session_id(raw_session_id)}-{digest}"


def _register_vm_to_manifest(env, args, run_dir: str) -> None:
    """Write VM identity to a run manifest for session-scoped cleanup.

    Each line is a JSON object with provider, host, and provider-specific IDs
    (singularity instance_dir/pid, docker container_id, etc.).
    """
    if not run_dir:
        return
    try:
        provider_name = getattr(args, "provider_name", "") or ""
        entry = {"provider": provider_name, "pid": os.getpid()}
        session_id = (os.environ.get("OSWORLD_RUN_SESSION_ID") or "").strip()
        if session_id:
            entry["session_id"] = session_id

        if provider_name == "singularity":
            prov = getattr(env, "provider", None)
            remote_base = getattr(prov, "_remote_instance_base", None)
            instance_dir = getattr(prov, "_instance_dir", None)
            overlay_dir = getattr(prov, "_overlay_dir", None)
            storage_dir = getattr(prov, "_storage_dir", None)
            qmp_vmstate_dir = getattr(prov, "_qmp_vmstate_dir", None)
            remote_host = getattr(prov, "_remote_vm_host", None)
            entry["host"] = remote_host or "local"
            if remote_base:
                entry["remote_instance_base"] = str(remote_base)
            if instance_dir:
                entry["instance_dir"] = str(instance_dir)
            if overlay_dir:
                entry["overlay_dir"] = str(overlay_dir)
            if storage_dir:
                entry["storage_dir"] = str(storage_dir)
            if qmp_vmstate_dir:
                entry["qmp_vmstate_dir"] = str(qmp_vmstate_dir)
            reflink_info = getattr(prov, "_reflink_clone_info", None)
            if isinstance(reflink_info, dict):
                entry["reflink_clone"] = reflink_info
            port_attrs = {
                "server_port": "server_port",
                "vnc_port": "vnc_port",
                "chromium_port": "chromium_port",
                "vlc_port": "vlc_port",
                "monitor_port": "monitor_port",
                "qmp_port": "qmp_port",
                "qga_port": "qga_port",
                "ssh_port": "ssh_port",
                "rdp_port": "rdp_port",
                "websocket_port": "websocket_port",
            }
            for entry_key, attr_name in port_attrs.items():
                port_value = getattr(prov, attr_name, None)
                if isinstance(port_value, int) and port_value > 0:
                    entry[entry_key] = port_value
            process = getattr(prov, "_process", None)
            process_pid = getattr(process, "pid", None)
            if process_pid:
                entry["process_pid"] = str(int(process_pid))
                try:
                    entry["process_sid"] = str(int(os.getsid(int(process_pid))))
                except Exception:
                    pass
        elif provider_name == "docker":
            container = getattr(getattr(env, "provider", None), "container", None)
            if container:
                entry["container_id"] = container.id
            entry["host"] = "docker"

        manifest_name = "vm_manifest.jsonl"
        if session_id:
            manifest_name = f"vm_manifest_{_safe_manifest_session_id(session_id)}.jsonl"
        manifest_path = os.path.join(run_dir, manifest_name)
        lock = _vm_manifest_lock
        if lock:
            lock.acquire()
        try:
            with open(manifest_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        finally:
            if lock:
                lock.release()
    except Exception as e:
        logger.debug("Failed to write VM manifest entry: %s", e)


def _register_env_for_run(
    env: DesktopEnv,
    args: argparse.Namespace,
    run_instance_ids,
    run_dir: str | None,
) -> None:
    """Record provider-specific VM identity for cleanup and monitor display."""
    _register_aws_instance(env, args, run_instance_ids, run_dir)
    _register_vm_to_manifest(env, args, run_dir)


# ---------------------------------------------------------------------------
# Signal handling
# ---------------------------------------------------------------------------


class WorkerShutdown(BaseException):
    """Owner-thread shutdown marker; top-level worker finally owns cleanup."""


@contextmanager
def _shutdown_signals_blocked(logger, *, already_blocked=False):
    """Keep owner-thread teardown contiguous after shutdown is requested.

    The signal handler only raises ``WorkerShutdown``; this narrow mask keeps a
    second signal from interrupting snapshot/pool reap or ``env.close()``. The
    pending signal is delivered after the mask is restored, once ownership has
    either been closed or been recorded as unresolved.
    """
    if already_blocked:
        yield
        return
    pthread_sigmask = getattr(signal, "pthread_sigmask", None)
    if not callable(pthread_sigmask):
        logger.warning(
            "POSIX signal masking is unavailable; final teardown remains fail-closed"
        )
        yield
        return

    shutdown_signals = {
        sig
        for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None))
        if sig is not None
    }
    setup_error = None
    try:
        previous_mask = pthread_sigmask(signal.SIG_BLOCK, shutdown_signals)
    except BaseException as exc:  # noqa: BLE001 - finish teardown then re-raise
        setup_error = exc
        logger.critical(
            "Unable to mask worker shutdown signals during final teardown: %s",
            exc,
        )
    if setup_error is not None:
        try:
            # The signal raced with mask installation. Continue all teardown
            # attempts; the original owner-thread shutdown is re-raised only
            # after the body has recorded/closed ownership.
            yield
        finally:
            raise setup_error
    else:
        try:
            yield
        finally:
            # Do not swallow a pending owner-thread shutdown delivered while
            # the mask is restored. All teardown attempts have completed by
            # then.
            pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def _cleanup_marker_path(
    run_dir: str | None,
    worker_index: int,
    marker_kind: str,
    session_id: str | None = None,
):
    if not run_dir:
        return None
    # Include the owner pid so a replacement worker cannot overwrite or clear
    # an unresolved marker belonging to the previous VM/disk owner.
    filename_token = _cleanup_marker_filename_token(session_id)
    session_suffix = f"_{filename_token}" if filename_token else ""
    return os.path.join(
        run_dir,
        f"worker_{worker_index}_{marker_kind}{session_suffix}_{os.getpid()}.json",
    )


def _unresolved_cleanup_marker_path(run_dir: str | None, worker_index: int):
    return _cleanup_marker_path(run_dir, worker_index, "unresolved_cleanup")


def _pending_cleanup_marker_path(run_dir: str | None, worker_index: int):
    return _cleanup_marker_path(run_dir, worker_index, "cleanup_in_progress")


def _is_shutdown_exception(exc: BaseException) -> bool:
    """Identify owner-shutdown exceptions without importing worker modules."""
    return isinstance(exc, (KeyboardInterrupt, SystemExit)) or (
        exc.__class__.__name__ == "WorkerShutdown"
    )


def _string_values(values) -> list[str]:
    if values is None or isinstance(values, (str, bytes)):
        values = [values]
    elif not isinstance(values, (list, tuple, set)):
        values = [values]
    result = []
    for value in values or []:
        if value is None:
            continue
        text = str(value).strip()
        if text and text not in result:
            result.append(text)
    return result


def _port_values(values) -> list[int]:
    result = []
    for value in _string_values(values):
        try:
            port = int(value)
        except (TypeError, ValueError):
            continue
        if port > 0 and port not in result:
            result.append(port)
    return result


def _first_nonempty_attribute(sources, *names):
    for source in sources:
        if source is None:
            continue
        for name in names:
            try:
                value = getattr(source, name, None)
            except Exception:
                continue
            if value not in (None, "", [], (), set()):
                return value
    return None


_BROAD_CLEANUP_ARTIFACT_NAMES = frozenset(
    {
        "",
        ".",
        "..",
        "storage",
        "instance",
        "overlay",
        "vmstate",
        "upper",
        "gt_rollout_overlays",
        "gt_rollout_warm_overlays",
        "gt_rollout_vmstate_copies",
        "qmp_vmstate",
        "tmp",
        "var",
        "run",
    }
)


def _exact_cleanup_artifact_paths(values) -> list[str]:
    """Return absolute, unique artifact paths safe for process identity.

    Provider roots remain in ``identity``/``overlay_dirs`` metadata. They are
    never QEMU ownership tokens: substring matching a shared root can select a
    different manager's process.
    """
    paths = set()
    for value in _string_values(values):
        normalized = os.path.normpath(value)
        basename = normalized.rsplit(os.sep, 1)[-1]
        if (
            not os.path.isabs(normalized)
            or "\x00" in normalized
            or "|" in normalized
            or basename.lower() in _BROAD_CLEANUP_ARTIFACT_NAMES
            or (
                "." not in basename
                and any(
                    marker in basename.lower()
                    for marker in ("storage", "instance", "overlay", "vmstate")
                )
            )
            or normalized in {"/", "/storage", "/instance", "/overlay", "/vmstate"}
        ):
            continue
        paths.add(normalized)
    return sorted(paths)


def _collect_cleanup_ownership(agent, env, worker_index: int) -> dict:
    """Capture all owner inputs needed for a host-specific safe reaper."""
    manager = getattr(agent, "_parallel_mgr", None)
    pool = getattr(manager, "_warm_pool", None) if manager is not None else None
    provider = getattr(env, "provider", None) if env is not None else None
    # The manager owns GT candidates, while the provider owns the main VM and
    # its remote process/storage identifiers. Capture both before env.close()
    # can discard provider state.
    candidate_sources = [manager, pool]
    sources = [manager, pool, provider, env]

    pids = []
    port_pairs = []
    qga_ports = []
    qmp_ports = []
    disk_paths = []
    reap_disk_paths = []
    owned_paths = []
    overlay_dirs = []
    reap_overlay_dirs = []
    provider_listener_ports = []
    for source in candidate_sources:
        if source is None:
            continue
        for name in ("_rollout_pids", "_pids", "pids"):
            try:
                pids.extend(_string_values(getattr(source, name, None)))
            except Exception:
                pass

    for source in sources:
        if source is None:
            continue
        for name in ("_port_pairs", "port_pairs"):
            try:
                values = getattr(source, name, None)
                for pair in values or []:
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        try:
                            port_pairs.append([int(pair[0]), int(pair[1])])
                        except (TypeError, ValueError):
                            continue
            except Exception:
                pass
        for name in ("_qga_ports", "qga_ports"):
            try:
                qga_ports.extend(_port_values(getattr(source, name, None)))
            except Exception:
                pass
        for name in ("_qmp_ports", "qmp_ports"):
            try:
                qmp_ports.extend(_port_values(getattr(source, name, None)))
            except Exception:
                pass
        for name in (
            "server_port",
            "vnc_port",
            "chromium_port",
            "vlc_port",
            "monitor_port",
            "qmp_port",
            "qga_port",
            "ssh_port",
            "rdp_port",
            "websocket_port",
        ):
            try:
                provider_listener_ports.extend(
                    _port_values(getattr(source, name, None))
                )
            except Exception:
                pass
        for name in (
            "_overlay_disks",
            "_disk_paths",
            "disk_paths",
            "_owned_disk_paths",
        ):
            try:
                values = _string_values(getattr(source, name, None))
                disk_paths.extend(values)
                reap_disk_paths.extend(values)
            except Exception:
                pass
        for name in (
            "_warm_overlay_dirs",
            "overlay_dir",
            "_overlay_dir",
            "_instance_dir",
            "instance_dir",
            "_storage_dir",
            "storage_dir",
            "_qmp_vmstate_dir",
            "qmp_vmstate_dir",
        ):
            try:
                values = _string_values(getattr(source, name, None))
                overlay_dirs.extend(values)
                if name in ("_warm_overlay_dirs", "overlay_dir", "_overlay_dir"):
                    for value in values:
                        normalized = os.path.normpath(value)
                        components = set(normalized.split(os.sep))
                        if name == "_warm_overlay_dirs" or any(
                            component.startswith("pool_")
                            and len(component) > len("pool_")
                            for component in components
                        ):
                            reap_overlay_dirs.append(value)
            except Exception:
                pass
        registry = getattr(source, "_overlay_registry", None)
        if registry is not None:
            try:
                owned_paths.extend(_string_values(registry.owned_paths()))
            except Exception:
                pass

    # Registry entries and disk paths are exact artifacts. Do not add
    # _instance_dir/_storage_dir/_qmp_vmstate_dir or configured vmstate roots:
    # those are shared identity metadata, not this manager's QEMU tokens.
    owned_paths = _exact_cleanup_artifact_paths([*owned_paths, *disk_paths])
    candidate_pid_identities = {}
    for source in (manager, pool):
        registry = getattr(source, "_overlay_registry", None)
        pid_identity_fn = getattr(registry, "pid_identities", None)
        if not callable(pid_identity_fn):
            continue
        try:
            for pid, tokens in pid_identity_fn().items():
                exact_tokens = sorted(set(tokens) & set(owned_paths))
                if exact_tokens:
                    candidate_pid_identities.setdefault(str(pid), []).extend(
                        exact_tokens
                    )
        except Exception:
            pass
    candidate_pid_identities = {
        pid: sorted(set(tokens))
        for pid, tokens in candidate_pid_identities.items()
        if str(pid).strip().isdigit() and tokens
    }

    provider = getattr(env, "provider", None) if env is not None else None
    remote_host = _first_nonempty_attribute(
        [manager, pool, provider, env],
        "ssh_host",
        "_remote_vm_host",
        "remote_vm_host",
    )
    remote_host = str(remote_host).strip() if remote_host else ""
    host = remote_host or os.environ.get("SINGULARITY_SSH_HOST", "").strip()
    identity_names = {
        "storage_base": ("storage_base", "_storage_base"),
        "instance_base": ("instance_base", "_instance_base"),
        "sif_path": ("sif_path", "_sif_path"),
        "vm_image_path": ("vm_image_path", "_vm_image_path"),
        "overlay_dir": ("overlay_dir", "_overlay_dir"),
        "snapshot_name": ("snapshot_name", "_snapshot_name"),
        "remote_instance_base": (
            "remote_instance_base",
            "_remote_instance_base",
        ),
        "instance_dir": ("instance_dir", "_instance_dir"),
        "storage_dir": ("storage_dir", "_storage_dir"),
        "qmp_vmstate_dir": ("qmp_vmstate_dir", "_qmp_vmstate_dir"),
    }
    identity = {
        name: _first_nonempty_attribute(sources, *names)
        for name, names in identity_names.items()
    }
    identity = {
        name: str(value) if value not in (None, "") else None
        for name, value in identity.items()
    }
    listener_ports = list(provider_listener_ports)
    for pair in port_pairs:
        listener_ports.extend(pair)
    listener_ports.extend(qga_ports)
    listener_ports.extend(qmp_ports)

    return {
        "worker_index": worker_index,
        "worker_pid": os.getpid(),
        "process_name": current_process().name,
        "host": host or "local",
        "remote_host": remote_host or None,
        "candidate_pids": sorted(set(pids)),
        "candidate_pid_identities": candidate_pid_identities,
        "port_pairs": port_pairs,
        "qga_ports": sorted(set(qga_ports)),
        "qmp_ports": sorted(set(qmp_ports)),
        "listener_ports": sorted(set(listener_ports)),
        "disk_paths": sorted(set(disk_paths)),
        "reap_disk_paths": sorted(set(reap_disk_paths)),
        "owned_paths": sorted(set(owned_paths)),
        "overlay_dirs": sorted(set(overlay_dirs)),
        "reap_overlay_dirs": sorted(set(reap_overlay_dirs)),
        "identity": identity,
    }


def _minimal_cleanup_ownership(agent, env, worker_index: int) -> dict:
    """Return durable owner metadata even if detailed discovery is interrupted."""
    manager = getattr(agent, "_parallel_mgr", None)
    provider = getattr(env, "provider", None) if env is not None else None
    remote_host = _first_nonempty_attribute(
        [manager, provider, env],
        "ssh_host",
        "_remote_vm_host",
        "remote_vm_host",
    )
    remote_host = str(remote_host).strip() if remote_host else ""
    host = remote_host or os.environ.get("SINGULARITY_SSH_HOST", "").strip()
    return {
        "worker_index": worker_index,
        "worker_pid": os.getpid(),
        "process_name": current_process().name,
        "host": host or "local",
        "remote_host": remote_host or None,
        "candidate_pids": [],
        "candidate_pid_identities": {},
        "port_pairs": [],
        "qga_ports": [],
        "qmp_ports": [],
        "listener_ports": [],
        "disk_paths": [],
        "reap_disk_paths": [],
        "owned_paths": [],
        "overlay_dirs": [],
        "reap_overlay_dirs": [],
        "identity": {},
    }


def _write_cleanup_marker(
    path: str | None,
    *,
    status: str,
    ownership: dict,
    logger,
    context: str,
    error=None,
    external_reap=None,
) -> bool:
    if path is None:
        logger.critical(
            "UNRESOLVED GT-ROLLOUT CLEANUP: no run directory for durable "
            "ownership marker (%s)",
            context,
        )
        return False
    payload = {
        "status": status,
        "reap_required": status != "clean",
        "context": context,
        "ownership": ownership,
        "worker_index": ownership.get("worker_index"),
        "worker_pid": ownership.get("worker_pid"),
        "host": ownership.get("host"),
        "updated_at": time.time(),
    }
    raw_session_id = _cleanup_marker_raw_session_id()
    if raw_session_id:
        payload["session_id"] = raw_session_id
    if error is not None:
        payload["error"] = repr(error)
    if external_reap is not None:
        payload["external_reap"] = external_reap
    tmp_path = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as marker_file:
            json.dump(payload, marker_file, sort_keys=True)
            marker_file.flush()
            os.fsync(marker_file.fileno())
        os.replace(tmp_path, path)
        # File fsync makes marker contents durable; directory fsync makes the
        # atomic rename durable across a worker SIGKILL/power loss. If this
        # fails, keep the renamed marker and report failure so callers do not
        # clear the only ownership evidence.
        _fsync_marker_directory(path)
        log = logger.critical if status == "unresolved" else logger.info
        log("GT-Rollout cleanup marker written: %s status=%s", path, status)
        return True
    except BaseException as exc:  # noqa: BLE001 - original cleanup stays fatal
        if _is_shutdown_exception(exc):
            raise
        logger.critical(
            "UNRESOLVED GT-ROLLOUT CLEANUP: marker %s was not fully persisted: %s",
            path,
            exc,
        )
        return False


def _remove_cleanup_marker(path: str | None, logger) -> bool:
    if path is None:
        return True
    try:
        os.remove(path)
    except FileNotFoundError:
        return True
    except BaseException as exc:
        if _is_shutdown_exception(exc):
            raise
        logger.critical(
            "UNRESOLVED GT-ROLLOUT CLEANUP: unable to clear in-progress marker %s: %s",
            path,
            exc,
        )
        return False
    try:
        _fsync_marker_directory(path)
    except BaseException as exc:
        if _is_shutdown_exception(exc):
            raise
        logger.critical(
            "UNRESOLVED GT-ROLLOUT CLEANUP: unable to durably clear "
            "in-progress marker %s: %s",
            path,
            exc,
        )
        return False
    return True


def _write_unresolved_cleanup_marker(
    run_dir: str | None,
    worker_index: int,
    context: str,
    error,
    logger,
    *,
    ownership=None,
    external_reap=None,
) -> bool:
    """Persist complete ownership for an external host-specific reaper."""
    path = _unresolved_cleanup_marker_path(run_dir, worker_index)
    if ownership is None:
        ownership = {"worker_index": worker_index, "worker_pid": os.getpid()}
    return _write_cleanup_marker(
        path,
        status="unresolved",
        ownership=ownership,
        logger=logger,
        context=context,
        error=error,
        external_reap=external_reap,
    )


def _attempt_host_specific_reap(agent, ownership: dict, logger, context: str):
    """Run the existing verified reaper against the captured owner host."""
    manager = getattr(agent, "_parallel_mgr", None)
    pool = getattr(manager, "_warm_pool", None) if manager is not None else None
    runner = None
    for source in (manager, pool):
        candidate = (
            getattr(source, "_run_on_host", None) if source is not None else None
        )
        if callable(candidate):
            runner = candidate
            break
    pids = ownership.get("candidate_pids", [])
    owned_paths = set(ownership.get("owned_paths", []))
    ports = ownership.get("listener_ports", [])
    pid_identities = ownership.get("candidate_pid_identities")
    result = {
        "attempted": False,
        "confirmed": False,
        "host": ownership.get("host") or "local",
    }
    if not callable(runner):
        result["reason"] = "no owner host command runner"
        return result
    if not owned_paths:
        result["reason"] = "no owned paths for verified reaper"
        return result
    try:
        from mm_agents.gta1.gt_rollout.parallel.process_ownership import (
            REAP_HOST_TIMEOUT_S,
            build_rollout_vm_reap_script,
        )

        reap_script = build_rollout_vm_reap_script(
            pids,
            owned_paths,
            ports,
            pid_identities=pid_identities,
        )
        output = runner(reap_script, timeout=REAP_HOST_TIMEOUT_S)
        result.update(
            {
                "attempted": True,
                "confirmed": True,
                "output_tail": str(output or "")[-500:],
            }
        )
        logger.warning(
            "%s: verified host-specific ownership reap completed on %s",
            context,
            result["host"],
        )
    except BaseException as exc:  # noqa: BLE001 - shutdown must propagate
        if _is_shutdown_exception(exc):
            raise
        result["attempted"] = True
        result["error"] = repr(exc)
        logger.error(
            "%s: verified host-specific ownership reap failed on %s: %s",
            context,
            result["host"],
            exc,
        )
    return result


def _run_marker_reap_command(ownership: dict, script: str):
    """Run verified marker ownership reap on recorded host, without agent state."""
    host = str(ownership.get("host") or ownership.get("remote_host") or "").strip()
    if not host:
        raise RuntimeError("cleanup marker has no owner host")
    if host in ("local", "localhost", "127.0.0.1"):
        command = ["bash", "-c", script]
    else:
        command = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            host,
            "bash",
            "-c",
            shlex.quote(script),
        ]
    from mm_agents.gta1.gt_rollout.parallel.process_ownership import (
        REAP_HOST_TIMEOUT_S,
    )

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=REAP_HOST_TIMEOUT_S,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"host reap failed on {host} (rc={result.returncode}): "
            f"{(result.stderr or result.stdout or '')[-500:]}"
        )
    return result.stdout or ""


def _marker_reap_script(ownership: dict) -> str:
    """Build process, listener, and explicitly-owned disk cleanup script."""
    from mm_agents.gta1.gt_rollout.parallel.process_ownership import (
        build_rollout_vm_reap_script,
    )

    disk_paths = _exact_cleanup_artifact_paths(
        ownership.get("reap_disk_paths") or ownership.get("disk_paths")
    )
    # Do not use legacy broad storage/instance directories as deletion targets.
    # New markers distinguish candidate overlay directories from provider roots.
    overlay_dirs = _exact_cleanup_artifact_paths(ownership.get("reap_overlay_dirs"))
    unsafe_roots = {
        "/",
        "/tmp",
        "/var",
        "/var/tmp",
        "/run",
        "/dev",
        "/etc",
        "/home",
        "/root",
        "/storage",
    }
    for label, paths in (("disk", disk_paths), ("overlay directory", overlay_dirs)):
        for path in paths:
            normalized = os.path.normpath(path)
            if not os.path.isabs(path) or normalized in unsafe_roots or "\x00" in path:
                raise RuntimeError(
                    f"cleanup marker has unsafe {label} reap path: {path!r}"
                )
    identity_paths = (
        _exact_cleanup_artifact_paths(ownership.get("owned_paths")) or disk_paths
    )
    if not disk_paths and not overlay_dirs:
        raise RuntimeError("cleanup marker has no explicitly-owned reap paths")
    if not identity_paths:
        raise RuntimeError("cleanup marker has no explicitly-owned reap paths")
    script_parts = [
        build_rollout_vm_reap_script(
            ownership.get("candidate_pids", []),
            identity_paths,
            ownership.get("listener_ports", []),
            pid_identities=ownership.get("candidate_pid_identities"),
        )
    ]
    if disk_paths:
        disk_words = " ".join(shlex.quote(path) for path in disk_paths)
        script_parts.append(f'for path in {disk_words}; do rm -f -- "$path"; done')
    if overlay_dirs:
        dir_words = " ".join(shlex.quote(path) for path in overlay_dirs)
        script_parts.append(f'for path in {dir_words}; do rm -rf -- "$path"; done')
    for path in disk_paths + overlay_dirs:
        quoted = shlex.quote(path)
        script_parts.append(
            f"if [ -e {quoted} ]; then "
            f"echo 'owned path survived reap: {quoted}' >&2; exit 1; fi"
        )
    return "; ".join(script_parts)


def _fsync_marker_directory(path: str) -> None:
    marker_dir = os.path.dirname(os.path.abspath(path)) or "."
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    directory_fd = os.open(marker_dir, directory_flags)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _remove_reaped_cleanup_marker(path: Path, payload: dict, logger) -> bool:
    """Remove marker only after reap; restore evidence if directory sync fails."""
    try:
        os.remove(path)
    except FileNotFoundError:
        return True
    except BaseException as exc:
        if _is_shutdown_exception(exc):
            raise
        logger.critical(
            "UNRESOLVED GT-ROLLOUT CLEANUP: consumed marker %s could not be "
            "durably removed: %s",
            path,
            exc,
        )
        # Best-effort restoration keeps ownership evidence when remove or
        # directory fsync was interrupted. A failed restoration is reported by
        # the caller and the run remains failed closed.
        try:
            ownership = payload.get("ownership") or {}
            _write_cleanup_marker(
                str(path),
                status="unresolved",
                ownership=ownership,
                logger=logger,
                context="marker reap removal failure",
                error=exc,
            )
        except BaseException as restore_error:
            if _is_shutdown_exception(restore_error):
                raise
            logger.critical(
                "UNRESOLVED GT-ROLLOUT CLEANUP: failed to restore marker %s: %s",
                path,
                restore_error,
            )
        return False
    try:
        _fsync_marker_directory(str(path))
        return True
    except BaseException as exc:
        if _is_shutdown_exception(exc):
            raise
        logger.critical(
            "UNRESOLVED GT-ROLLOUT CLEANUP: consumed marker %s could not be "
            "durably removed: %s",
            path,
            exc,
        )
        try:
            ownership = payload.get("ownership") or {}
            _write_cleanup_marker(
                str(path),
                status="unresolved",
                ownership=ownership,
                logger=logger,
                context="marker reap removal failure",
                error=exc,
            )
        except BaseException as restore_error:
            if _is_shutdown_exception(restore_error):
                raise
            logger.critical(
                "UNRESOLVED GT-ROLLOUT CLEANUP: failed to restore marker %s: %s",
                path,
                restore_error,
            )
        return False


def _cleanup_marker_paths(
    run_dir: str | None, session_id: str | None = None
) -> list[Path]:
    if not run_dir or not os.path.isdir(run_dir):
        return []
    marker_paths = sorted(
        set(Path(run_dir).glob("worker_*_unresolved_cleanup*.json"))
        | set(Path(run_dir).glob("worker_*_cleanup_in_progress*.json"))
    )
    if session_id is None:
        return marker_paths
    filename_token = _cleanup_marker_filename_token(session_id)
    if not filename_token:
        return []
    marker_suffix = re.compile(
        rf"_(?:unresolved_cleanup|cleanup_in_progress)_"
        rf"{re.escape(filename_token)}_\d+\.json$"
    )
    return [path for path in marker_paths if marker_suffix.search(path.name)]


def reap_cleanup_markers(
    run_dir: str | None,
    logger=None,
    context: str = "",
    session_id: str | None = None,
) -> dict:
    """Reap dead-worker ownership markers and consume only verified results."""
    logger = logger or globals()["logger"]
    result = {"found": 0, "reaped": 0, "failed": []}
    marker_paths = _cleanup_marker_paths(run_dir, session_id=session_id)
    result["found"] = len(marker_paths)
    for marker_path in marker_paths:
        try:
            payload = json.loads(marker_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("marker payload is not an object")
            if session_id is not None:
                requested_session_id = _cleanup_marker_raw_session_id(session_id)
                marker_session_id = payload.get("session_id")
                if (
                    not isinstance(marker_session_id, str)
                    or not marker_session_id.strip()
                ):
                    raise ValueError("marker has no session_id")
                if marker_session_id.strip() != requested_session_id:
                    # Sanitized filename collisions are possible; a marker
                    # carrying another raw session remains untouched.
                    continue
            ownership = payload.get("ownership")
            if not isinstance(ownership, dict):
                raise ValueError("marker has no ownership payload")
            reap_script = _marker_reap_script(ownership)
            output = _run_marker_reap_command(ownership, reap_script)
            if not _remove_reaped_cleanup_marker(marker_path, payload, logger):
                raise RuntimeError("marker removal was not durable")
            result["reaped"] += 1
            logger.warning(
                "%s: verified cleanup marker reaped on %s: %s",
                context or "GT-Rollout marker reaper",
                ownership.get("host") or ownership.get("remote_host") or "?",
                marker_path.name,
            )
            if output:
                logger.debug(
                    "Marker reap output for %s: %s", marker_path, output[-500:]
                )
        except BaseException as exc:
            if _is_shutdown_exception(exc):
                raise
            result["failed"].append(f"{marker_path.name}: {exc}")
            logger.error(
                "%s: cleanup marker %s remains unresolved: %s",
                context or "GT-Rollout marker reaper",
                marker_path,
                exc,
            )
    return result


def _reap_after_shutdown(agent, ownership: dict, logger, context: str):
    """Attempt verified host cleanup while preserving the owner shutdown."""
    manager = getattr(agent, "_parallel_mgr", None)
    if manager is not None:
        setattr(manager, "_warm_pool_invalidated", True)
    try:
        external_reap = _attempt_host_specific_reap(
            agent,
            ownership,
            logger,
            context,
        )
    except BaseException as reap_error:
        external_reap = {
            "attempted": True,
            "confirmed": False,
            "reason": repr(reap_error),
            "host": ownership.get("host") or "local",
        }
        logger.critical(
            "UNRESOLVED GT-ROLLOUT CLEANUP: shutdown host reap was interrupted: %s",
            reap_error,
        )
    try:
        setattr(agent, "_gt_last_cleanup_external_reap", external_reap)
    except Exception:
        pass
    return external_reap


def _final_snapshot_cleanup_with_retry(agent, logger, context: str) -> bool:
    """Retry final GT cleanup before allowing worker shutdown to close env.

    ``cleanup_snapshot(final=True)`` keeps its manager attached when teardown
    fails. The invalidation call below therefore retries the same owner/reap
    path without ever handing a possibly-live pool to a replacement task.
    """
    cleanup_snapshot = getattr(agent, "cleanup_snapshot", None)
    if not callable(cleanup_snapshot):
        return True

    ownership = getattr(agent, "_gt_cleanup_ownership", None)
    if not isinstance(ownership, dict):
        ownership = _collect_cleanup_ownership(agent, None, 0)
    last_error = None
    external_reap = None
    for attempt in range(2):
        try:
            try:
                parameters = inspect.signature(cleanup_snapshot).parameters.values()
                accepts_final = any(
                    parameter.name == "final"
                    or parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters
                )
            except (TypeError, ValueError):
                accepts_final = True
            if accepts_final:
                cleanup_snapshot(final=True)
            else:
                cleanup_snapshot()
            return True
        except BaseException as e:  # noqa: BLE001 - teardown must never succeed
            manager = getattr(agent, "_parallel_mgr", None)
            if manager is not None:
                # Even an owner-shutdown exception invalidates any registered
                # pool before it is re-raised to the owner-thread finally.
                setattr(manager, "_warm_pool_invalidated", True)
            if _is_shutdown_exception(e):
                # A shutdown raised from snapshot cleanup must not bypass the
                # owner reaper. The caller will re-raise the original shutdown
                # only after manager cleanup and the verified host-specific
                # reap have had a chance to run.
                invalidate = getattr(agent, "invalidate_warm_pool", None)
                if manager is not None and callable(invalidate):
                    try:
                        invalidate(f"{context} shutdown cleanup")
                    except BaseException as reap_error:
                        if _is_shutdown_exception(reap_error):
                            _reap_after_shutdown(agent, ownership, logger, context)
                        else:
                            logger.error(
                                "%s: shutdown warm-pool invalidation failed: %s",
                                context,
                                reap_error,
                            )
                if manager is not None:
                    try:
                        manager.cleanup_all()
                    except BaseException as reap_error:
                        if _is_shutdown_exception(reap_error):
                            _reap_after_shutdown(agent, ownership, logger, context)
                        else:
                            logger.error(
                                "%s: shutdown warm-pool reap failed: %s",
                                context,
                                reap_error,
                            )
                external_reap = _reap_after_shutdown(
                    agent,
                    ownership,
                    logger,
                    context,
                )
                raise
            last_error = e

        manager = getattr(agent, "_parallel_mgr", None)
        if manager is not None:
            # Keep ownership attached and make every later retention check
            # fail closed while the bounded reap retry runs.
            setattr(manager, "_warm_pool_invalidated", True)
        if attempt == 0:
            invalidate = getattr(agent, "invalidate_warm_pool", None)
            if callable(invalidate):
                try:
                    invalidate(f"{context} final cleanup retry")
                except BaseException as e:  # noqa: BLE001 - continue to reap
                    if _is_shutdown_exception(e):
                        _reap_after_shutdown(agent, ownership, logger, context)
                        raise
                    logger.warning(
                        "%s: explicit GT warm-pool invalidation failed: %s",
                        context,
                        e,
                    )
            if manager is not None:
                try:
                    manager.cleanup_all()
                except BaseException as e:  # noqa: BLE001 - report unresolved
                    if _is_shutdown_exception(e):
                        _reap_after_shutdown(agent, ownership, logger, context)
                        raise
                    logger.warning(
                        "%s: explicit GT warm-pool reap failed: %s",
                        context,
                        e,
                    )
            external_reap = _attempt_host_specific_reap(
                agent,
                ownership,
                logger,
                context,
            )
            try:
                setattr(agent, "_gt_last_cleanup_external_reap", external_reap)
            except Exception:
                pass

    if external_reap is None or not external_reap.get("confirmed", False):
        external_reap = _attempt_host_specific_reap(
            agent,
            ownership,
            logger,
            context,
        )
        try:
            setattr(agent, "_gt_last_cleanup_external_reap", external_reap)
        except Exception:
            pass

    logger.error(
        "UNRESOLVED GT-ROLLOUT CLEANUP: %s; external reaping unavailable; "
        "proceeding to env.close(): %s",
        context,
        last_error,
    )
    return False


def process_signal_handler(signum, frame, env_idx):
    """Raise owner-thread shutdown; caller's finally owns resource teardown."""
    logger.warning(
        "Process %d received signal %s; unwinding to top-level cleanup",
        env_idx + 1,
        signum,
    )
    raise WorkerShutdown(f"process {env_idx + 1} received signal {signum}")


# ---------------------------------------------------------------------------
# Desktop env creation
# ---------------------------------------------------------------------------


def _create_desktop_env(
    args: argparse.Namespace,
    *,
    on_launch_accepted: Optional[Callable[..., None]] = None,
    save_init_snapshot: bool = True,
) -> DesktopEnv:
    """Create and configure a DesktopEnv instance."""
    screen_size = (args.screen_width, args.screen_height)

    if args.provider_name == "aws":
        from desktop_env.providers.aws.manager import IMAGE_ID_MAP

        REGION = args.region
        ami_id = IMAGE_ID_MAP[REGION].get(
            screen_size, IMAGE_ID_MAP[REGION][DEFAULT_SCREEN_SIZE]
        )
    else:
        REGION = ""
        ami_id = ""

    from eval_harness.benchmarks import get_benchmark

    return get_benchmark(getattr(args, "dataset", None)).make_env(
        path_to_vm=args.path_to_vm,
        action_space=args.action_space,
        provider_name=args.provider_name,
        region=REGION,
        snapshot_name=ami_id,
        screen_size=screen_size,  # type: ignore[arg-type]
        headless=args.headless,
        os_type="Ubuntu",
        require_a11y_tree=args.observation_type
        in ["a11y_tree", "screenshot_a11y_tree", "som"],
        enable_proxy=True,
        client_password=args.client_password,
        on_launch_accepted=on_launch_accepted,
        save_init_snapshot=save_init_snapshot,
        adaptive_settle_per_step=getattr(args, "adaptive_settle_per_step", True),
        adaptive_settle_setup=getattr(args, "adaptive_settle_setup", True),
        adaptive_settle_post_task=getattr(args, "adaptive_settle_post_task", True),
        run_id=os.environ.get("OSWORLD_RUN_ID"),
    )


# ---------------------------------------------------------------------------
# Model naming — canonical definitions live in run_setup to avoid pulling
# heavy deps (torch/easyocr) into the orchestrator process.  Re-exported
# here so existing callers keep working.
# ---------------------------------------------------------------------------

from gta1.run_setup import (  # noqa: E402
    _build_combined_model_name,
    _get_combined_model_name,
)


def _get_example_result_dir(
    args: argparse.Namespace,
    domain: str,
    example_id: str,
) -> str:
    """Return the per-task result dir without emitting extra task logs."""
    combined_model_name, _, _ = _build_combined_model_name(args)
    return os.path.join(
        args.result_dir,
        args.action_space,
        args.observation_type,
        combined_model_name,
        args.run_name,
        domain,
        example_id,
    )


def _ensure_result_dir(path: str) -> None:
    """Create a task result dir, tolerating NFS/symlink mkdir races."""
    path = os.path.abspath(path)
    parent = os.path.dirname(path)
    last_error: Exception | None = None
    for attempt in range(8):
        try:
            os.makedirs(path, exist_ok=True)
            return
        except FileExistsError:
            if os.path.isdir(path) or os.path.islink(path):
                return
            last_error = None
        except FileNotFoundError:
            last_error = None
            if parent and parent != path:
                try:
                    os.makedirs(parent, exist_ok=True)
                except FileExistsError:
                    if not (os.path.isdir(parent) or os.path.islink(parent)):
                        last_error = None
                except FileNotFoundError:
                    last_error = None
        time.sleep(min(1.0, 0.2 * (attempt + 1)))

    if os.path.isdir(path) or os.path.islink(path):
        return
    if last_error is not None:
        raise last_error
    os.makedirs(path, exist_ok=True)


class _TaskRuntimeMirrorFilter(logging.Filter):
    """Keep only task-relevant OSWorld loggers for the mirrored runtime.log stream."""

    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name or ""
        if not (name == "desktopenv" or name.startswith("desktopenv.")):
            return False
        if name == "desktopenv.example" or name.startswith("desktopenv.example."):
            return False
        if name in _RUNTIME_MIRROR_EXCLUDED_LOGGERS:
            return False
        return True


@contextmanager
def _mirror_desktopenv_logs_to_runtime_log(example_result_dir: str):
    """Mirror the current worker process's desktopenv.* logs into this task's runtime.log."""
    _ensure_result_dir(example_result_dir)
    runtime_log = os.path.join(example_result_dir, "runtime.log")
    with open(runtime_log, "a", encoding="utf-8"):
        pass

    handler = _BestEffortRuntimeFileHandler(runtime_log, encoding="utf-8")
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(create_simple_pacific_time_formatter(fmt=_RUNTIME_LOG_FMT))
    handler.addFilter(_TaskRuntimeMirrorFilter())

    desktopenv_logger = logging.getLogger("desktopenv")
    desktopenv_logger.addHandler(handler)
    try:
        yield runtime_log
    finally:
        desktopenv_logger.removeHandler(handler)
        handler.close()


# ---------------------------------------------------------------------------
# Monitor / worker-task tracking
# ---------------------------------------------------------------------------


def _write_worker_current_task(
    run_dir: str,
    worker_index: int,
    task_type: str,
    task_id: str,
    phase: str = "stepping",
    provider: str = "",
) -> None:
    """Write current task to run_dir so monitor can show only currently running tasks (resume).

    phase: 'preparing' (claimed / VM startup), 'stepping' (agent executing
    actions), or 'evaluating' (post-task evaluation).
    provider: provider name (e.g. 'singularity', 'aws', 'docker') for monitor breakdown.
    """
    if not run_dir:
        return
    path = os.path.join(run_dir, f"worker_{worker_index}_task.json")
    try:
        now = time.time()
        started_at = now
        try:
            with open(path, encoding="utf-8") as existing_f:
                existing = json.load(existing_f)
            if (
                isinstance(existing, dict)
                and existing.get("task_type") == task_type
                and existing.get("task_id") == task_id
                and isinstance(existing.get("started_at"), (int, float))
            ):
                started_at = existing["started_at"]
        except (OSError, json.JSONDecodeError):
            pass

        payload: dict = {
            "task_type": task_type,
            "task_id": task_id,
            "phase": phase,
            "pid": os.getpid(),
            "process_name": current_process().name,
            "host": os.environ.get("CURRENT_SERVER") or socket.gethostname(),
            "pid_host": socket.gethostname(),
            "started_at": started_at,
            "updated_at": now,
        }
        if provider:
            payload["provider"] = provider
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except OSError:
        pass


def _clear_worker_current_task(run_dir: str, worker_index: int) -> None:
    """Clear current-task file when worker finishes or starts (so monitor Active count is accurate)."""
    if not run_dir:
        return
    path = os.path.join(run_dir, f"worker_{worker_index}_task.json")
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Provider / host helpers
# ---------------------------------------------------------------------------


def _normalize_monitor_host_label(host: Optional[str]) -> Optional[str]:
    label = (host or "").strip()
    if not label:
        return None
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", label):
        return label
    if ":" in label and re.fullmatch(r"[0-9a-fA-F:]+", label):
        return label
    return label.split(".", 1)[0] or None


def _get_provider_name(env: DesktopEnv | None, args: argparse.Namespace) -> str:
    """Return the normalised provider name from env or args."""
    return (
        (
            getattr(env, "provider_name", None)
            or getattr(args, "provider_name", None)
            or ""
        )
        .strip()
        .lower()
    )


def _get_task_vm_host_label(env: DesktopEnv, args: argparse.Namespace) -> Optional[str]:
    provider_name = _get_provider_name(env, args)

    if provider_name == "docker":
        return "docker"

    if provider_name == "singularity":
        remote_host = getattr(getattr(env, "provider", None), "_remote_vm_host", None)
        if remote_host:
            return _normalize_monitor_host_label(remote_host)
        return _normalize_monitor_host_label(
            getattr(args, "current_server", None)
            or os.environ.get("CURRENT_SERVER")
            or os.uname().nodename
        )

    return _normalize_monitor_host_label(getattr(env, "vm_ip", None))


def _get_worker_ram_summary() -> str:
    """Return local worker RAM from the Slurm cgroup or /proc/meminfo.

    On slurm hosts /proc/meminfo reflects the whole node, not the job cgroup,
    so we prefer cgroup memory.current/memory.max. This is the worker host,
    not necessarily the VM host for remote Singularity providers.
    """
    try:
        from osworld_runner.diagnostics import _read_cgroup_memory

        cg = _read_cgroup_memory()
        if cg is not None:
            used_mb, limit_mb, _src = cg
            if limit_mb:
                return f"worker_ram={used_mb}/{limit_mb}MB"
            return f"worker_ram={used_mb}MB(no_max)"
    except Exception:
        pass
    try:
        with open("/proc/meminfo", "r") as f:
            meminfo = f.read()
        avail_mb = total_mb = None
        for line in meminfo.splitlines():
            if line.startswith("MemAvailable:"):
                avail_mb = int(line.split()[1]) // 1024
            elif line.startswith("MemTotal:"):
                total_mb = int(line.split()[1]) // 1024
        if avail_mb is not None and total_mb is not None:
            return f"worker_ram_avail={avail_mb}/{total_mb}MB(node)"
    except Exception:
        pass
    return ""


def _get_vm_host_pressure_summary(env: DesktopEnv) -> str:
    """Return pressure for the real remote VM host, if this is a remote VM."""
    try:
        remote_host = getattr(getattr(env, "provider", None), "_remote_vm_host", None)
        normalized = (remote_host or "").strip().lower()
        if not normalized or normalized in {"local", "localhost", "127.0.0.1"}:
            return ""

        from osworld_runner.diagnostics import _sample_host_pressure

        pressure = _sample_host_pressure(env)
        if pressure:
            return f"vm_host_pressure={pressure}"
    except Exception:
        pass
    return ""


def _get_vm_host_ram_summary(env: DesktopEnv) -> str:
    """Return physical RAM availability from the real remote VM host."""
    try:
        remote_host = getattr(getattr(env, "provider", None), "_remote_vm_host", None)
        normalized = (remote_host or "").strip().lower()
        if not normalized or normalized in {"local", "localhost", "127.0.0.1"}:
            return ""

        meminfo_cmd = (
            "awk '/MemAvailable:/{a=$2} /MemTotal:/{t=$2} "
            "END{print a, t}' /proc/meminfo"
        )
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                remote_host,
                meminfo_cmd,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode != 0:
            return ""
        parts = (proc.stdout or "").strip().split()
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return ""
        avail_mb = int(parts[0]) // 1024
        total_mb = int(parts[1]) // 1024
        return f"vm_host_ram_avail={avail_mb}/{total_mb}MB"
    except Exception:
        return ""


def _get_guest_vm_ram_summary(env: DesktopEnv) -> str:
    """Return 'vm_ram=<MB>MB' from the guest VM's /proc/meminfo, or '' on failure."""
    try:
        server_port = getattr(env, "server_port", 5000)
        vm_ip = getattr(env, "vm_ip", None)
        if not vm_ip:
            return ""
        controller = getattr(env, "controller", None)
        url = (
            getattr(controller, "http_server", None) or f"http://{vm_ip}:{server_port}"
        ) + "/execute"
        resp = requests.post(
            url,
            headers={"Content-Type": "application/json"},
            json={
                "command": [
                    "bash",
                    "-c",
                    "awk '/MemAvailable/{a=$2} /MemTotal/{t=$2} END{print a, t}' /proc/meminfo",
                ],
                "shell": False,
            },
            timeout=5,
        )
        if resp.status_code == 200:
            out = resp.json().get("output", "").strip().split()
            if len(out) == 2 and out[0].isdigit() and out[1].isdigit():
                avail_mb = int(out[0]) // 1024
                total_mb = int(out[1]) // 1024
                return f"vm_ram_avail={avail_mb}/{total_mb}MB"
    except Exception:
        pass
    return ""


def _get_vm_count_summary(env: DesktopEnv, args: argparse.Namespace) -> str:
    """Return a short string like
    'host=gpub-4, active_vms=38/40, worker_ram=..., vm_ram_avail=...'
    for error messages.
    """
    try:
        host_label = _get_task_vm_host_label(env, args)
        provider_name = _get_provider_name(env, args)
        remote_host = None
        if provider_name == "singularity":
            remote_host = getattr(
                getattr(env, "provider", None), "_remote_vm_host", None
            )
            count = _singularity_host_running_vm_count(remote_host)
            cap = _singularity_host_max_vms(remote_host)
            base = f"host={host_label}, active_vms={count}/{cap}"
        elif provider_name == "docker":
            count = _docker_host_running_container_count()
            cap = _docker_host_max_containers()
            base = f"host=docker, active_containers={count}/{cap}"
        else:
            base = f"host={host_label}"
        parts = [base]
        worker_ram = _get_worker_ram_summary()
        if worker_ram:
            parts.append(worker_ram)
        if provider_name == "singularity" and remote_host:
            vm_host_ram = _get_vm_host_ram_summary(env)
            if vm_host_ram:
                parts.append(vm_host_ram)
            vm_host_pressure = _get_vm_host_pressure_summary(env)
            if vm_host_pressure:
                parts.append(vm_host_pressure)
        vm_ram = _get_guest_vm_ram_summary(env)
        if vm_ram:
            parts.append(vm_ram)
        return ", ".join(parts)
    except Exception:
        return ""


def _write_task_vm_host(
    example_result_dir: str, env: DesktopEnv, args: argparse.Namespace
) -> None:
    host_label = _get_task_vm_host_label(env, args)
    if not host_label:
        return
    try:
        with open(
            os.path.join(example_result_dir, "vm_host.txt"), "w", encoding="utf-8"
        ) as f:
            f.write(host_label + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Traj error formatting (used by worker_task on task failure)
# ---------------------------------------------------------------------------


_SOCKET_LEVEL_ERRORS = (
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
    ConnectionRefusedError,
)


def _is_socket_level_error(e: BaseException) -> bool:
    if isinstance(e, _SOCKET_LEVEL_ERRORS):
        return True
    import errno as _errno

    return getattr(e, "errno", None) in {
        _errno.EPIPE,
        _errno.ECONNRESET,
        _errno.ECONNABORTED,
        _errno.ENOTCONN,
        _errno.ECONNREFUSED,
    }


def _format_cause_chain(e: BaseException, max_depth: int = 3) -> str:
    """Return 'caused by: <Type>: <msg> <- ...' walking __cause__ then __context__.

    Returns '' if there is no underlying cause. Walks at most ``max_depth`` links
    so deeply nested chains stay readable in monitor.
    """
    seen = {id(e)}
    parts = []
    current: Optional[BaseException] = e.__cause__ or e.__context__
    depth = 0
    while current is not None and depth < max_depth and id(current) not in seen:
        seen.add(id(current))
        msg = str(current) or "<no message>"
        parts.append(f"{type(current).__name__}: {msg}")
        current = current.__cause__ or current.__context__
        depth += 1
    if not parts:
        return ""
    return "caused by: " + " <- ".join(parts)


def _socket_error_hint(e: BaseException) -> str:
    """Return a short hint for socket-level errors, or '' otherwise."""
    if not _is_socket_level_error(e):
        return ""
    return (
        "hint=QEMU likely exited/OOM-killed or QMP/QGA tunnel died; "
        "check vm_host_pressure and runtime.log for snapshot_mgr context"
    )


def _probe_qemu_alive(env: DesktopEnv) -> str:
    """Probe whether the VM's QEMU process is still alive.

    Returns 'qemu_alive=true(pid=N)' / 'qemu_alive=false(qmp_port=P)' or '' on
    inability to probe. Best-effort; never raises. Adds at most ~3s on local,
    ~5s with SSH on remote VM hosts.
    """
    try:
        provider = getattr(env, "provider", None)
        if provider is None:
            return ""
        qmp_port = getattr(provider, "qmp_port", None)
        if not qmp_port:
            return ""
        remote_host = getattr(provider, "_remote_vm_host", None)
        normalized = (remote_host or "").strip().lower()
        is_remote = bool(
            normalized and normalized not in {"local", "localhost", "127.0.0.1"}
        )
        import shlex
        import subprocess

        # Matches "-qmp tcp:localhost:7211,server=on,..." from singularity/config.sh.
        pattern = f":{int(qmp_port)},"
        if is_remote:
            ssh_cmd = (
                f"pgrep -fa qemu-system 2>/dev/null | grep -F {shlex.quote(pattern)} "
                f"| head -1 || true"
            )
            res = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "ConnectTimeout=2",
                    "-o",
                    "BatchMode=yes",
                    str(remote_host),
                    ssh_cmd,
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
        else:
            res = subprocess.run(
                ["pgrep", "-fa", "qemu-system"],
                capture_output=True,
                text=True,
                timeout=3,
            )
        line = ""
        for candidate in (res.stdout or "").splitlines():
            if pattern in candidate:
                line = candidate.strip()
                break
        if line:
            pid = line.split()[0]
            return f"qemu_alive=true(pid={pid},qmp_port={int(qmp_port)})"
        return f"qemu_alive=false(qmp_port={int(qmp_port)})"
    except Exception:
        return ""


def _format_traj_error(
    e: BaseException, env: DesktopEnv, args: argparse.Namespace
) -> str:
    """Build the enriched 'Error' string written to traj.jsonl.

    Format: '<Type>: <msg> | caused by: ... | hint=... | qemu_alive=... [vm_summary]'

    All enrichments are best-effort and absent fields collapse cleanly.
    """
    parts = [f"{type(e).__name__}: {e}"]
    cause = _format_cause_chain(e)
    if cause:
        parts.append(cause)
    if _is_socket_level_error(e):
        hint = _socket_error_hint(e)
        if hint:
            parts.append(hint)
        qemu_status = _probe_qemu_alive(env)
        if qemu_status:
            parts.append(qemu_status)
    body = " | ".join(parts)
    vm_summary = _get_vm_count_summary(env, args)
    if vm_summary:
        body += f" [{vm_summary}]"
    return body


# ---------------------------------------------------------------------------
# Task config helpers
# ---------------------------------------------------------------------------


def _task_config_path(args: argparse.Namespace, task_item: Tuple[str, str]) -> str:
    from eval_harness.benchmarks import get_benchmark

    return get_benchmark(getattr(args, "dataset", None)).task_path(args, *task_item)


def _load_task_example(args: argparse.Namespace, task_item: Tuple[str, str]) -> dict:
    from eval_harness.benchmarks import get_benchmark

    return get_benchmark(getattr(args, "dataset", None)).load_task(args, *task_item)


def _task_requires_proxy(args: argparse.Namespace, task_item: Tuple[str, str]) -> bool:
    domain, example_id = task_item
    try:
        example = _load_task_example(args, task_item)
    except Exception as exc:
        logger.warning(
            "%s: failed to inspect proxy flag for %s/%s (%s). "
            "Falling back to proxy=False for provider selection.",
            current_process().name,
            domain,
            example_id,
            exc,
        )
        return False
    return bool(example.get("proxy", False))


def _task_key(task_item: Tuple[str, str]) -> str:
    domain, example_id = task_item
    return f"{domain}/{example_id}"


def _task_uses_resumed_error_ram_boost(
    args: argparse.Namespace, task_item: Tuple[str, str]
) -> bool:
    rerun_keys = getattr(args, "_resume_error_rerun_task_keys", ()) or ()
    return _task_key(task_item) in rerun_keys


def _task_cpu_cores_for_launch(
    args: argparse.Namespace,
    task_item: Tuple[str, str],
    provider_name: str,
) -> Optional[str]:
    """Return the CPU_CORES value to seed a fresh VM launch when it differs."""
    if provider_name != "singularity":
        return None
    try:
        example = _load_task_example(args, task_item)
    except Exception as exc:
        logger.warning(
            "%s: failed to inspect CPU cores for %s (%s); using current CPU_CORES",
            current_process().name,
            _task_key(task_item),
            exc,
        )
        return None
    current_cores = os.environ.get("CPU_CORES", "2")
    wanted_cores = resolve_task_cpu_cores(example, current_cores)
    return wanted_cores if wanted_cores != current_cores else None


@contextmanager
def _temporary_task_cpu_cores_override(
    args: argparse.Namespace,
    task_item: Tuple[str, str],
    provider_name: str,
):
    """Temporarily seed CPU_CORES so a fresh VM starts with resolved cores."""
    wanted_cores = _task_cpu_cores_for_launch(args, task_item, provider_name)
    if not wanted_cores:
        yield
        return

    had_prev = "CPU_CORES" in os.environ
    prev_value = os.environ.get("CPU_CORES")
    if prev_value == wanted_cores:
        yield
        return

    os.environ["CPU_CORES"] = wanted_cores
    logger.info(
        "%s: task %s launches fresh VM with CPU_CORES=%s (previous=%s)",
        current_process().name,
        _task_key(task_item),
        wanted_cores,
        prev_value or "unset",
    )
    try:
        yield
    finally:
        if had_prev and prev_value is not None:
            os.environ["CPU_CORES"] = prev_value
        else:
            os.environ.pop("CPU_CORES", None)


@contextmanager
def _temporary_task_ram_size_override(
    args: argparse.Namespace,
    task_item: Tuple[str, str],
    provider_name: str,
):
    """Temporarily boost Singularity RAM for resumed ERROR-task reruns only."""
    should_boost = (
        provider_name == "singularity"
        and not getattr(args, "gt_rollout", False)
        and _task_uses_resumed_error_ram_boost(args, task_item)
    )
    if not should_boost:
        yield
        return

    had_prev = "RAM_SIZE" in os.environ
    prev_value = os.environ.get("RAM_SIZE")
    os.environ["RAM_SIZE"] = RESUMED_ERROR_SINGULARITY_RAM_SIZE
    logger.info(
        "%s: resumed ERROR task %s gets temporary singularity RAM boost %s -> %s",
        current_process().name,
        _task_key(task_item),
        prev_value or DEFAULT_RAM_SIZE["singularity"],
        RESUMED_ERROR_SINGULARITY_RAM_SIZE,
    )
    try:
        yield
    finally:
        if had_prev and prev_value is not None:
            os.environ["RAM_SIZE"] = prev_value
        else:
            os.environ.pop("RAM_SIZE", None)


# ---------------------------------------------------------------------------
# Prompts log
# ---------------------------------------------------------------------------


def _ensure_prompts_log_path(args: argparse.Namespace, worker_index: int = 0) -> None:
    """Set args.prompts_log_path from file if not set (pickled args may omit it).

    When ``--print_prompts`` was NOT passed, worker 0 still gets automatic
    prompt logging so every run has at least one VM's prompts for debugging.
    """
    if getattr(args, "prompts_log_path", None):
        return
    path_file = os.path.abspath(os.path.join("logs", "current_prompts_log_path.txt"))
    try:
        with open(path_file, "r", encoding="utf-8") as f:
            args.prompts_log_path = f.read().strip() or None
    except OSError:
        args.prompts_log_path = None

    # Auto-enable for worker 0 so we always have prompt logs to inspect.
    if not getattr(args, "prompts_log_path", None) and worker_index == 0:
        run_name = getattr(args, "run_name", None) or "unknown"
        os.makedirs("logs", exist_ok=True)
        args.prompts_log_path = os.path.abspath(
            os.path.join("logs", f"normal-{run_name}_worker0_prompts.log")
        )
        try:
            with open(args.prompts_log_path, "w", encoding="utf-8") as f:
                f.write(
                    "# Auto-enabled prompt log for worker 0 (first VM).\n"
                    f"# Run: {run_name}\n\n"
                )
        except OSError:
            args.prompts_log_path = None


# ---------------------------------------------------------------------------
# GT-Rollout agent wiring
# ---------------------------------------------------------------------------


# GT-Rollout setup moved to gta1/gt_rollout_setup.py


# ---------------------------------------------------------------------------
# Singularity worker env setup
# ---------------------------------------------------------------------------


def _setup_singularity_worker_env(
    args: argparse.Namespace,
    worker_index: int,
    num_workers: int,
    port_offset_for_restart: int = 0,
    override_host: str | None = None,
) -> None:
    """Set per-worker env vars for singularity: host and port range.

    When override_host is provided, use it directly.
    Otherwise falls back to legacy per-worker host assignment or global env vars.
    """
    host = override_host
    host_num_workers = num_workers

    if host is None:
        # Legacy path: read from pre-assigned host list
        worker_hosts = getattr(args, "_worker_singularity_hosts", None)
        host_indices = getattr(args, "_singularity_host_worker_indices", None)
        if worker_hosts and host_indices and worker_index < len(worker_hosts):
            host = worker_hosts[worker_index]
            if host:
                host_num_workers = len(host_indices.get(host, []))

    if host:
        # Set env vars that SingularityProvider reads at __init__ time.
        # Always use the real hostname (even for "local") so the provider uses
        # the SSH launch path — singularity run requires root privileges that
        # the SSH/remote_run.sh wrapper handles correctly.
        import socket as _sock

        if host in ("local", "localhost", "127.0.0.1"):
            actual_host = _sock.gethostname().split(".")[0]
        else:
            actual_host = host
        os.environ["SINGULARITY_SSH_VM_HOST"] = actual_host
        os.environ["SINGULARITY_SSH_HOST"] = actual_host
        os.environ["SINGULARITY_REMOTE_HOST"] = actual_host

        effective_index = worker_index + port_offset_for_restart
        os.environ["OSWORLD_WORKER_INDEX"] = str(effective_index)
        os.environ["OSWORLD_NUM_ENVS"] = str(host_num_workers + port_offset_for_restart)
        return

    # Single-host fallback: use global env vars (already set by shell or .env)
    sing_num_workers = getattr(args, "_provider_worker_counts", {}).get(
        "singularity", num_workers
    )
    effective_index = worker_index + port_offset_for_restart
    os.environ["OSWORLD_WORKER_INDEX"] = str(effective_index)
    os.environ["OSWORLD_NUM_ENVS"] = str(sing_num_workers + port_offset_for_restart)


# ---------------------------------------------------------------------------
# Cleanup & queue helpers
# ---------------------------------------------------------------------------


def _worker_cleanup(
    run_dir: str | None,
    worker_index: int,
    env: DesktopEnv | None,
    logger: logging.Logger,
    agent=None,
) -> None:
    """Mask shutdown signals before any ownership or marker setup."""
    with _shutdown_signals_blocked(logger):
        _worker_cleanup_masked(
            run_dir,
            worker_index,
            env,
            logger,
            agent=agent,
        )


def _worker_cleanup_masked(
    run_dir: str | None,
    worker_index: int,
    env: DesktopEnv | None,
    logger: logging.Logger,
    agent=None,
) -> None:
    """Final worker cleanup: snapshot/pool teardown must precede env.close()."""
    logger.info(f"{current_process().name} cleaning up environment...")
    if agent is None and env is not None:
        agent = getattr(env, "_gt_rollout_agent", None)
    snapshot_ok = True
    snapshot_error = None
    close_error = None
    marker_error = False
    unresolved_marker_written = False
    cleanup_context = f"{current_process().name} final worker cleanup"
    pending_marker = _pending_cleanup_marker_path(run_dir, worker_index)
    ownership = None
    shutdown_error = None

    def _remember_shutdown(exc: BaseException) -> None:
        nonlocal shutdown_error
        if _is_shutdown_exception(exc) and shutdown_error is None:
            shutdown_error = exc

    with _shutdown_signals_blocked(logger, already_blocked=True):
        try:
            ownership = _collect_cleanup_ownership(agent, env, worker_index)
        except BaseException as ownership_error:
            if _is_shutdown_exception(ownership_error):
                # If masking was unavailable or a synthetic owner-shutdown
                # arrived during discovery, retain the exception but finish
                # the minimal marker/close path before re-raising it.
                _remember_shutdown(ownership_error)
            ownership = _minimal_cleanup_ownership(agent, env, worker_index)
            marker_error = True
            logger.critical(
                "UNRESOLVED GT-ROLLOUT CLEANUP: detailed ownership collection "
                "failed; using minimal owner marker: %s",
                ownership_error,
                exc_info=True,
            )
        try:
            if agent is not None:
                setattr(agent, "_gt_cleanup_ownership", ownership)
        except BaseException as ownership_error:
            _remember_shutdown(ownership_error)
            marker_error = True
        # Durable in-progress ownership is written before any synchronous
        # cleanup call. If env.close() or snapshot teardown hangs, the
        # supervisor/external reaper still has the remote host, QEMU pids,
        # listener ports, disks, and configuration identity.
        pending_marker_written = pending_marker is None
        if pending_marker is not None:
            try:
                pending_marker_written = _write_cleanup_marker(
                    pending_marker,
                    status="in_progress",
                    ownership=ownership,
                    logger=logger,
                    context=cleanup_context,
                )
            except BaseException as marker_exc:
                _remember_shutdown(marker_exc)
                pending_marker_written = False
                logger.critical(
                    "UNRESOLVED GT-ROLLOUT CLEANUP: in-progress marker setup "
                    "was interrupted: %s",
                    marker_exc,
                    exc_info=True,
                )
            if not pending_marker_written:
                marker_error = True
        # Keep the task marker until at least one durable ownership record
        # exists. If the in-progress write fails, the unresolved marker below
        # may still make ownership durable; otherwise the task marker is the
        # only evidence left for a host-level recovery pass.
        if run_dir and pending_marker_written:
            try:
                _clear_worker_current_task(run_dir, worker_index)
            except BaseException as marker_exc:
                _remember_shutdown(marker_exc)
                marker_error = True
                logger.critical(
                    "UNRESOLVED GT-ROLLOUT CLEANUP: current-task marker clear "
                    "was interrupted: %s",
                    marker_exc,
                    exc_info=True,
                )
        try:
            snapshot_ok = _final_snapshot_cleanup_with_retry(
                agent,
                logger,
                cleanup_context,
            )
        except BaseException as e:
            _remember_shutdown(e)
            snapshot_ok = False
            snapshot_error = e
            logger.error(
                "%s: final snapshot cleanup raised before env.close(): %s",
                current_process().name,
                e,
                exc_info=True,
            )

        if env is not None:
            try:
                env.close()
                logger.info(f"{current_process().name} environment closed successfully")
            except BaseException as e:
                _remember_shutdown(e)
                close_error = e
                logger.error(
                    f"{current_process().name} error during environment cleanup: {e}",
                    exc_info=True,
                )

        if not snapshot_ok or snapshot_error is not None or close_error is not None:
            external_reap = (
                getattr(agent, "_gt_last_cleanup_external_reap", None)
                if agent is not None
                else None
            )
            try:
                unresolved_marker_written = _write_unresolved_cleanup_marker(
                    run_dir,
                    worker_index,
                    cleanup_context,
                    close_error
                    or snapshot_error
                    or "snapshot/pool cleanup returned unresolved",
                    logger,
                    ownership=ownership,
                    external_reap=external_reap,
                )
            except BaseException as marker_exc:
                _remember_shutdown(marker_exc)
                unresolved_marker_written = False
                logger.critical(
                    "UNRESOLVED GT-ROLLOUT CLEANUP: unresolved marker write "
                    "was interrupted: %s",
                    marker_exc,
                    exc_info=True,
                )
            if not unresolved_marker_written:
                marker_error = True
            # Keep the unresolved marker as the durable record, but remove the
            # temporary in-progress marker only after that record is durable.
            if unresolved_marker_written:
                try:
                    pending_marker_removed = _remove_cleanup_marker(
                        pending_marker, logger
                    )
                except BaseException as marker_exc:
                    _remember_shutdown(marker_exc)
                    pending_marker_removed = False
                    logger.critical(
                        "UNRESOLVED GT-ROLLOUT CLEANUP: pending marker removal "
                        "was interrupted: %s",
                        marker_exc,
                        exc_info=True,
                    )
                if not pending_marker_removed:
                    marker_error = True
            if unresolved_marker_written and run_dir and not pending_marker_written:
                try:
                    _clear_worker_current_task(run_dir, worker_index)
                except BaseException as marker_exc:
                    _remember_shutdown(marker_exc)
                    marker_error = True
                    logger.critical(
                        "UNRESOLVED GT-ROLLOUT CLEANUP: current-task marker "
                        "clear was interrupted: %s",
                        marker_exc,
                        exc_info=True,
                    )
        elif not marker_error:
            try:
                pending_marker_removed = _remove_cleanup_marker(pending_marker, logger)
            except BaseException as marker_exc:
                _remember_shutdown(marker_exc)
                pending_marker_removed = False
                logger.critical(
                    "UNRESOLVED GT-ROLLOUT CLEANUP: pending marker removal "
                    "was interrupted: %s",
                    marker_exc,
                    exc_info=True,
                )
            if not pending_marker_removed:
                marker_error = True

    if (
        not snapshot_ok
        or snapshot_error is not None
        or close_error is not None
        or marker_error
    ):
        failures = []
        if not snapshot_ok or snapshot_error is not None:
            failures.append("final snapshot/pool cleanup unresolved")
        if close_error is not None:
            failures.append("environment close failed")
        if marker_error:
            failures.append("persistent cleanup ownership marker unavailable")
        error = RuntimeError(
            f"UNRESOLVED GT-ROLLOUT CLEANUP: {'; '.join(failures)}; "
            "worker cannot exit successfully"
        )
        if shutdown_error is not None:
            raise shutdown_error from error
        cause = close_error or snapshot_error
        if cause is not None:
            raise error from cause
        raise error

    if shutdown_error is not None:
        raise shutdown_error


def _requeue_task(
    task_queue,
    item: Tuple[str, str],
    remaining_tasks=None,
    remaining_tasks_lock=None,
) -> None:
    """Put a claimed task back so another healthy worker can run it."""
    task_queue.put(item)
    if remaining_tasks is not None and remaining_tasks_lock is not None:
        with remaining_tasks_lock:
            remaining_tasks.value += 1


def _log_process_error(e: Exception, logger: logging.Logger) -> None:
    """Log process-level exception, traceback, and optionally notify Slack."""
    error_msg = f"Process-level error in {current_process().name}: {e}"
    logger.error(error_msg)
    import traceback

    logger.error(traceback.format_exc())


def _save_vnc_url(
    env: DesktopEnv,
    example_result_dir: str,
    *,
    append_to_runtime_log: bool = False,
) -> None:
    """Write VNC URL to result dir and notify the VM server."""
    vnc_url = getattr(env, "vnc_url_autoconnect", None) or getattr(env, "vnc_url", None)
    if not vnc_url or not example_result_dir:
        return
    with open(
        os.path.join(example_result_dir, "vnc_url.txt"), "w", encoding="utf-8"
    ) as f:
        f.write(str(vnc_url).strip() + "\n")
    if append_to_runtime_log:
        runtime_log = os.path.join(example_result_dir, "runtime.log")
        if os.path.exists(runtime_log):
            with open(runtime_log, "a", encoding="utf-8") as f:
                f.write(f"VNC Web Access URL: {vnc_url}\n")
    try:
        server_port = getattr(env, "server_port", 5000)
        requests.post(
            f"http://{env.vm_ip}:{server_port}/vnc_url",
            json={"vnc_url": vnc_url},
            timeout=5,
        )
    except Exception:
        pass


def _detach_env(env: DesktopEnv | None, active_environments: list) -> None:
    """Remove env from active_environments list (no-op if absent)."""
    if env is None:
        return
    try:
        active_environments.remove(env)
    except ValueError:
        pass


def _wait_outstanding_events(
    events: list, logger: logging.Logger, *, timeout: int = 900
) -> None:
    """Prune finished events, then wait for remaining ones."""
    events[:] = [ev for ev in events if not ev.is_set()]
    if not events:
        return
    logger.info(
        "%s: waiting for %d outstanding post-task thread(s).",
        current_process().name,
        len(events),
    )
    for ev in events:
        ev.wait(timeout=timeout)
    events.clear()
