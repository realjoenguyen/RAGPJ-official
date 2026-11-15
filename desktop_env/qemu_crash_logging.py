"""Small, best-effort diagnostics for QEMU failures.

QEMU often disappears before Python can read its monitor error.  Keep its
stderr, signal decisions, and a bounded host snapshot outside instance
directories so teardown cannot erase the useful evidence.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import tempfile
import threading
import traceback
from typing import Any, Iterable, Mapping


QEMU_LOG_ROOT_ENV = "OSWORLD_QEMU_LOG_ROOT"
QEMU_KILL_AUDIT_ENV = "OSWORLD_QEMU_KILL_AUDIT"
QEMU_LOG_DIR_NAME = "qemu_logs"
QEMU_KILL_AUDIT_NAME = "qemu_kill_audit.jsonl"
_MAX_TAIL_BYTES = 64 * 1024
_MAX_TAIL_LINES = 160
_MAX_ARTIFACTS = 80
_MAX_SCALAR_CHARS = 16 * 1024
_MAX_COLLECTION_ITEMS = 256
_MAX_BUNDLE_BYTES = 2 * 1024 * 1024
_COREDUMP_SINCE = "-15min"
_COREDUMP_MAX_ROWS = "20"
_BUNDLE_LOCK = threading.Lock()
_SAFE_GATE_ENV_KEYS = frozenset(
    {
        "ENABLE_SNAPSHOTS",
        "OSWORLD_SNAPSHOT_MAX_CONCURRENT",
        "OSWORLD_QMP_SNAPSHOTS",
        "OSWORLD_QMP_VMSTATE_SHM",
        "OSWORLD_QMP_VMSTATE_SIZE",
        "OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE",
        "OSWORLD_QMP_VMSTATE_DIR",
        "OSWORLD_QMP_VMSTATE_ROOT",
        "OSWORLD_QMP_SCREENSHOT_MODE",
        "OSWORLD_QMP_SCREENSHOT_DIR",
        "HOST_QMP_PORT",
        "OSWORLD_QMP_PORT",
        QEMU_LOG_ROOT_ENV,
        QEMU_KILL_AUDIT_ENV,
    }
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _safe_name(value: object, default: str = "item") -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())
    return text.strip("._-")[:120] or default


def _path_value(value: object) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def configure_worker_qemu_logging(
    run_dir: str | os.PathLike[str] | None,
    worker_index: int,
) -> Path | None:
    """Export persistent per-worker paths before any VM launch.

    A PID suffix prevents a restarted worker from appending to its predecessor
    while retaining all artifacts in the run directory.  Failure to create the
    directory is deliberately non-fatal; callers still get the exported path
    and normal cleanup/error handling remains authoritative.
    """
    existing = os.environ.get(QEMU_LOG_ROOT_ENV, "").strip()
    if run_dir:
        root = (
            Path(run_dir)
            / QEMU_LOG_DIR_NAME
            / f"worker_{_safe_name(worker_index, '0')}_{os.getpid()}"
        )
    elif existing:
        root = Path(existing)
    else:
        return None
    os.environ[QEMU_LOG_ROOT_ENV] = str(root)
    os.environ[QEMU_KILL_AUDIT_ENV] = str(root / QEMU_KILL_AUDIT_NAME)
    os.environ["OSWORLD_QEMU_WORKER_INDEX"] = str(worker_index)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return root


def qemu_log_root(root: str | os.PathLike[str] | None = None) -> Path | None:
    value = root or os.environ.get(QEMU_LOG_ROOT_ENV, "").strip()
    if not value:
        return None
    path = Path(value).expanduser()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path


def qemu_stderr_path(
    role: str,
    identifier: object = None,
    *,
    root: str | os.PathLike[str] | None = None,
) -> Path | None:
    log_root = qemu_log_root(root)
    if log_root is None:
        return None
    stem = _safe_name(role, "qemu")
    if identifier not in (None, ""):
        stem += "_" + _safe_name(identifier)
    return log_root / f"{stem}.stderr.log"


def qemu_status_path(
    role: str,
    identifier: object = None,
    *,
    root: str | os.PathLike[str] | None = None,
) -> Path | None:
    stderr_path = qemu_stderr_path(role, identifier, root=root)
    if stderr_path is None:
        return None
    return stderr_path.with_name(stderr_path.name.replace(".stderr.log", ".status.json"))


def _pid_starttime(pid: object) -> str | None:
    try:
        pid_text = str(pid).strip()
        if not pid_text.isdigit():
            return None
        raw = Path(f"/proc/{pid_text}/stat").read_text(encoding="utf-8")
        after_comm = raw.rsplit(") ", 1)[1].split()
        return after_comm[19]
    except (OSError, IndexError, ValueError):
        return None


def _pid_sid(pid: object) -> str | None:
    try:
        pid_text = str(pid).strip()
        if not pid_text.isdigit():
            return None
        return str(os.getsid(int(pid_text)))
    except (OSError, ValueError, ProcessLookupError):
        return None


def _pid_info(pid: object) -> dict[str, Any]:
    pid_text = str(pid).strip()
    result: dict[str, Any] = {"pid": pid_text}
    if pid_text.isdigit():
        result.update(
            {
                "starttime": _pid_starttime(pid_text),
                "sid": _pid_sid(pid_text),
                "proc_exists": os.path.exists(f"/proc/{pid_text}"),
            }
        )
        try:
            result["cmdline"] = (
                Path(f"/proc/{pid_text}/cmdline")
                .read_bytes()
                .replace(b"\x00", b" ")
                .decode("utf-8", errors="replace")[:2000]
            )
        except OSError:
            pass
    return result


def _jsonable(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= _MAX_SCALAR_CHARS:
            return value
        return value[:_MAX_SCALAR_CHARS] + "...[truncated]"
    if isinstance(value, Mapping):
        return {
            str(k)[:_MAX_SCALAR_CHARS]: _jsonable(v)
            for k, v in list(value.items())[:_MAX_COLLECTION_ITEMS]
        }
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in list(value)[:_MAX_COLLECTION_ITEMS]]
    return _jsonable(str(value))


def append_qemu_kill_audit(
    *,
    caller: str,
    role: str,
    pid: object,
    signal: object,
    starttime: object = None,
    sid: object = None,
    host: str | None = None,
    qmp: object = None,
    artifact: object = None,
    audit_path: str | os.PathLike[str] | None = None,
) -> bool:
    """Append one kill decision without ever affecting cleanup correctness."""
    target = audit_path or os.environ.get(QEMU_KILL_AUDIT_ENV, "").strip()
    if not target:
        return False
    pid_text = str(pid).strip()
    payload: dict[str, Any] = {
        "timestamp": _now(),
        "caller": str(caller),
        "role": str(role),
        "pid": int(pid_text) if pid_text.isdigit() else pid_text,
        "starttime": str(starttime) if starttime not in (None, "") else _pid_starttime(pid_text),
        "sid": str(sid) if sid not in (None, "") else _pid_sid(pid_text),
        "signal": str(signal),
        "host": host or socket.gethostname(),
        "qmp": _jsonable(qmp),
        "artifact": _jsonable(artifact),
    }
    try:
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        return True
    except Exception:
        return False


def write_qemu_process_status(
    status_path: str | os.PathLike[str] | None,
    *,
    role: str,
    pid: object,
    returncode: object = None,
    signal: object = None,
    host: str | None = None,
    qmp: object = None,
    artifact: object = None,
    stderr_path: str | os.PathLike[str] | None = None,
) -> bool:
    """Write a small exit sidecar; safe to call from cleanup/error paths."""
    if not status_path:
        return False
    try:
        rc = int(returncode) if returncode is not None else None
    except (TypeError, ValueError):
        rc = None
    if signal is None and rc is not None:
        if rc < 0:
            signal = -rc
        elif rc >= 128:
            signal = rc - 128
    payload = {
        "timestamp": _now(),
        "role": str(role),
        "pid": _jsonable(pid),
        "returncode": rc,
        "signal": _jsonable(signal),
        "host": host or socket.gethostname(),
        "qmp": _jsonable(qmp),
        "artifact": _jsonable(artifact),
        "stderr_path": _path_value(stderr_path),
    }
    try:
        path = Path(status_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return True
    except Exception:
        return False


def shell_exit_status_trap(
    status_path: str | os.PathLike[str] | None,
    *,
    role: str,
    qmp: object = None,
) -> str:
    """Return shell code writing an exit sidecar, including signal inference."""
    if not status_path:
        return "true"
    path = shlex.quote(str(status_path))
    role_text = json.dumps(str(role))
    qmp_text = "null" if qmp in (None, "") else json.dumps(qmp)
    # Values are escaped before interpolation; failed diagnostics must never
    # change the wrapped command's return code.
    return (
        f"role_json={shlex.quote(role_text)}; "
        f"qmp_json={shlex.quote(qmp_text)}; "
        "_qemu_status_on_exit() { "
        "rc=$?; sig=null; [ \"$rc\" -lt 0 ] && sig=$((-rc)); "
        "[ \"$rc\" -ge 128 ] && sig=$((rc-128)); "
        "ts=$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ 2>/dev/null || date -u +%Y-%m-%dT%H:%M:%SZ); "
        "host=$(hostname 2>/dev/null || printf unknown); "
        "printf '%s\\n' \"{\\\"timestamp\\\":\\\"$ts\\\",\\\"role\\\":$role_json,\\\"pid\\\":$$,\\\"returncode\\\":$rc,\\\"signal\\\":$sig,\\\"host\\\":\\\"$host\\\",\\\"qmp\\\":$qmp_json}\" "
        f"> {path} || true; "
        "}; trap _qemu_status_on_exit EXIT"
    )


def _tail_text(path: Path, *, max_lines: int = _MAX_TAIL_LINES) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(size - _MAX_TAIL_BYTES, 0))
            data = handle.read(_MAX_TAIL_BYTES)
        text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if len(lines) > max_lines:
            lines = lines[-max_lines:]
        return {"path": str(path), "available": True, "tail": "\n".join(lines)}
    except Exception as exc:
        return {"path": str(path), "available": False, "reason": str(exc)}


def _command_tail(command: list[str], *, max_lines: int = _MAX_TAIL_LINES) -> dict[str, Any]:
    source_host = socket.gethostname()
    process = None
    output_file = None
    try:
        # Keep command output on a temporary file so Python memory is bounded,
        # then read only the newest bytes.  A pipe+head would retain the
        # prefix and lose the crash line that usually appears at the end.
        output_file = tempfile.TemporaryFile()
        process = subprocess.Popen(
            command,
            stdout=output_file,
            stderr=subprocess.STDOUT,
        )
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        output_file.flush()
        output_file.seek(0, os.SEEK_END)
        output_size = output_file.tell()
        if output_size > _MAX_TAIL_BYTES:
            output_file.seek(-_MAX_TAIL_BYTES, os.SEEK_END)
        output_bytes = output_file.read(_MAX_TAIL_BYTES)
        output = (output_bytes or b"").decode("utf-8", errors="replace").strip()
        truncated = output_size > _MAX_TAIL_BYTES
        lines = output.splitlines()
        if len(lines) > max_lines:
            lines = lines[-max_lines:]
        returncode = process.returncode
        return {
            "command": command,
            "source_host": source_host,
            "available": returncode == 0 or truncated,
            "returncode": returncode,
            "tail": "\n".join(lines),
            "truncated": truncated,
            **(
                {}
                if returncode == 0 or truncated
                else {"reason": output[-1000:]}
            ),
        }
    except Exception as exc:
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except Exception:
                pass
        return {
            "command": command,
            "source_host": source_host,
            "available": False,
            "reason": _jsonable(str(exc)),
        }
    finally:
        if output_file is not None:
            try:
                output_file.close()
            except Exception:
                pass


def _coredump_command() -> list[str]:
    """Return a bounded, QEMU-only coredump journal query."""
    return [
        "coredumpctl",
        "--no-pager",
        "--no-legend",
        f"--since={_COREDUMP_SINCE}",
        "-n",
        _COREDUMP_MAX_ROWS,
        "info",
        f"_UID={os.getuid()}",
        "COREDUMP_COMM=qemu-system-x86_64",
    ]


_QMP_HANG_MARKERS = (
    "Timed out reading QMP message",
    "Timed out waiting for QMP response",
    "Failed to connect to QMP monitor",
    "QMP monitor is not connected",
    "QMP socket closed",
)
_BACKTRACE_TIMEOUT_S = 60.0
_BACKTRACE_MAX_LINES = 400


def qemu_monitor_unreachable(error: BaseException | None) -> bool:
    """True when the error chain shows QEMU's QMP monitor stopped answering."""
    return any(
        marker in str(item.get("message", ""))
        for item in _error_chain(error)
        for marker in _QMP_HANG_MARKERS
    )


def _local_qemu_pid(qmp_port: object) -> int | None:
    """Find the local qemu-system process serving ``qmp_port``."""
    # Matches "-qmp tcp:localhost:7211,server=on,..." from singularity/config.sh.
    try:
        port_token = f":{int(str(qmp_port))},"
    except (TypeError, ValueError):
        return None
    try:
        proc = subprocess.run(
            ["pgrep", "-u", str(os.getuid()), "-af", "qemu-system"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        )
    except Exception:
        return None
    for line in (proc.stdout or "").splitlines():
        pid_text, _, cmd = line.strip().partition(" ")
        if pid_text.isdigit() and "-qmp" in cmd and port_token in cmd:
            return int(pid_text)
    return None


def _gdb_command(pid: int) -> list[str]:
    # sysroot resolves the Singularity container's libraries from the host.
    return [
        "gdb",
        "-batch",
        "-iex",
        f"set sysroot /proc/{pid}/root",
        "-iex",
        "set pagination off",
        "-p",
        str(pid),
        "-ex",
        "thread apply all bt",
    ]


def _qemu_hang_backtrace(
    error: BaseException | None, snapshot: Mapping[str, Any], root: Path | None
) -> dict[str, Any]:
    """Attach gdb to a hung local QEMU and keep its backtrace under the run-level
    qemu log root, which survives the task-dir wipe on rerun."""
    out_path = None
    try:
        if not qemu_monitor_unreachable(error):
            return {"available": False, "reason": "no QMP timeout in error chain"}
        if root is None:
            return {"available": False, "reason": "qemu log root unavailable"}
        host = str(snapshot.get("host") or "").split(".")[0]
        local = ("", "local", "localhost", "127", socket.gethostname().split(".")[0])
        if host not in local:
            return {"available": False, "reason": f"QEMU runs on remote host {host}"}
        ports = snapshot.get("ports")
        qmp_port = ports.get("qmp_port") if isinstance(ports, Mapping) else None
        pid = _local_qemu_pid(qmp_port)
        if pid is None:
            return {"available": False, "reason": "no local qemu for qmp_port"}
        out_path = root / f"qemu_hang_backtrace_{pid}_{_now().replace(':', '')}.txt"
        # On timeout gdb is killed; the kernel then detaches and restarts the
        # tracee. Fine here: the VM is already failed and will be replaced.
        with out_path.open("wb") as handle:
            subprocess.run(
                _gdb_command(pid),
                stdout=handle,
                stderr=subprocess.STDOUT,
                timeout=_BACKTRACE_TIMEOUT_S,
            )
        result = _tail_text(out_path, max_lines=_BACKTRACE_MAX_LINES)
        result["pid"] = pid
        return result
    except Exception as exc:
        return {"path": str(out_path), "available": False, "reason": str(exc)}


def _read_cgroup_files() -> dict[str, Any]:
    result: dict[str, Any] = {
        "available": False,
        "source_host": socket.gethostname(),
        "files": {},
    }
    try:
        cgroup_text = Path("/proc/self/cgroup").read_text(encoding="utf-8")
        relative = next(
            (line.split(":", 2)[2].strip() for line in cgroup_text.splitlines() if line.startswith("0::")),
            None,
        )
        if relative is None:
            result["reason"] = "cgroup v2 path unavailable"
            return result
        cgroup_dir = Path("/sys/fs/cgroup") / relative.lstrip("/")
        result.update({"available": True, "path": str(cgroup_dir)})
        for name in (
            "memory.current",
            "memory.max",
            "memory.events",
            "memory.stat",
            "pids.current",
            "pids.max",
            "pids.events",
        ):
            path = cgroup_dir / name
            try:
                text = path.read_text(encoding="utf-8")
                result["files"][name] = text[-_MAX_TAIL_BYTES:]
            except Exception as exc:
                result["files"][name] = {"available": False, "reason": str(exc)}
    except Exception as exc:
        result["reason"] = str(exc)
    return result


def _first_attr(sources: Iterable[object], *names: str) -> object:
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


def _process_snapshot(env: object, agent: object) -> dict[str, Any]:
    provider = getattr(env, "provider", None) if env is not None else None
    if agent is None and env is not None:
        agent = getattr(env, "_gt_rollout_agent", None)
    manager = getattr(agent, "_parallel_mgr", None) if agent is not None else None
    pool = getattr(manager, "_warm_pool", None) if manager is not None else None
    sources = (provider, manager, pool, env, agent)
    candidates = _first_attr((manager, pool), "_rollout_pids", "_pids", "pids") or []
    if isinstance(candidates, (str, bytes)):
        candidates = [candidates]
    candidate_pids = [str(p) for p in candidates if str(p).strip()]
    main_process = _first_attr((provider,), "_process")
    main_pid = getattr(main_process, "pid", None) if main_process is not None else None
    main_info = _pid_info(main_pid) if main_pid is not None else None
    if main_process is not None:
        try:
            returncode = main_process.poll()
        except Exception as exc:
            returncode = None
            if main_info is None:
                main_info = {}
            main_info["poll_error"] = str(exc)
        if main_info is None:
            main_info = {}
        main_info["returncode"] = _jsonable(returncode)
        if isinstance(returncode, int):
            if returncode < 0:
                main_info["signal"] = -returncode
            elif returncode >= 128:
                main_info["signal"] = returncode - 128
        for attr, key in (
            ("_qemu_stderr_path", "stderr_path"),
            ("_qemu_status_path", "status_path"),
        ):
            value = getattr(provider, attr, None) if provider is not None else None
            if value not in (None, ""):
                main_info[key] = str(value)
    ports: dict[str, Any] = {}
    for key in (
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
        value = _first_attr(sources, key)
        if value not in (None, ""):
            ports[key] = _jsonable(value)
    for key in ("_port_pairs", "_qmp_ports", "_qga_ports", "port_pairs"):
        value = _first_attr(sources, key)
        if value not in (None, ""):
            ports[key.lstrip("_")] = _jsonable(value)
    processes = {
        "main": main_info,
        "candidates": [_pid_info(pid) for pid in candidate_pids],
    }
    return {
        "host": _first_attr(sources, "_remote_vm_host", "remote_vm_host", "ssh_host")
        or socket.gethostname(),
        "main_pid": _jsonable(main_pid),
        "candidate_pids": candidate_pids,
        "ports": ports,
        "processes": processes,
        "artifacts": {
            key: _jsonable(_first_attr(sources, *names))
            for key, names in {
                "instance_dir": ("_instance_dir", "instance_dir"),
                "overlay_dir": ("_overlay_dir", "overlay_dir"),
                "storage_dir": ("_storage_dir", "storage_dir"),
                "qmp_vmstate_dir": ("_qmp_vmstate_dir", "qmp_vmstate_dir"),
            }.items()
            if _first_attr(sources, *names) not in (None, "")
        },
    }


def _error_chain(error: BaseException | None) -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    seen: set[int] = set()
    current = error
    while current is not None and id(current) not in seen and len(chain) < 16:
        seen.add(id(current))
        chain.append(
            {
                "type": f"{type(current).__module__}.{type(current).__name__}",
                "message": _jsonable(str(current)),
                "args": _jsonable(getattr(current, "args", ())),
            }
        )
        current = current.__cause__ or current.__context__
    return chain


def _artifact_tails(root: Path | None, result_dir: Path) -> list[dict[str, Any]]:
    candidates: list[Path] = []
    roots = [path for path in (root, result_dir) if path is not None]
    for base in roots:
        try:
            for path in base.rglob("*"):
                if not path.is_file() or path.name == "qemu_crash_bundle.json":
                    continue
                name = path.name.lower()
                if not (
                    "qemu" in name
                    or "candidate" in name
                    or "main" in name
                    or "stderr" in name
                    or "status" in name
                    or "audit" in name
                ):
                    continue
                candidates.append(path)
        except OSError:
            continue
    unique = sorted(set(candidates), key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)
    return [_tail_text(path) for path in unique[:_MAX_ARTIFACTS]]


def _pressure_tails(run_dir: Path | None) -> list[dict[str, Any]]:
    if run_dir is None:
        return [{"available": False, "reason": "run directory unavailable"}]
    try:
        paths = sorted(run_dir.glob("host_pressure_*.jsonl"))
    except OSError as exc:
        return [{"available": False, "reason": str(exc)}]
    if not paths:
        return [{"available": False, "reason": "no host_pressure_*.jsonl found"}]
    return [_tail_text(path, max_lines=80) for path in paths[-16:]]


_BUNDLE_SIZE_REASON = "bundle size limit"


def _small_identifier(value: object, *, limit: int = 256) -> object:
    """Keep only scalar identifiers when reducing an oversized bundle."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (Mapping, list, tuple, set)):
        return "<omitted>"
    try:
        text = str(value)
    except Exception:
        return None
    return text[:limit] + ("...[truncated]" if len(text) > limit else "")


def _minimal_process_snapshot(snapshot: object) -> dict[str, Any]:
    """Retain small process/port identifiers when normal data is too large."""
    reduced: dict[str, Any] = {
        "available": False,
        "reason": _BUNDLE_SIZE_REASON,
        "processes": {"main": {}, "candidates": []},
    }
    if not isinstance(snapshot, Mapping):
        return reduced
    for key in ("host", "main_pid"):
        value = snapshot.get(key)
        if value not in (None, ""):
            reduced[key] = _small_identifier(value)
    candidate_pids = snapshot.get("candidate_pids")
    if isinstance(candidate_pids, (list, tuple)):
        reduced["candidate_pids"] = [
            _small_identifier(pid) for pid in candidate_pids[:32]
        ]
    ports = snapshot.get("ports")
    if isinstance(ports, Mapping):
        reduced["ports"] = {
            str(key)[:64]: _small_identifier(value)
            for key, value in list(ports.items())[:16]
        }
    processes = snapshot.get("processes")
    main = processes.get("main") if isinstance(processes, Mapping) else None
    if isinstance(main, Mapping):
        reduced["processes"]["main"] = {
            key: _small_identifier(main.get(key))
            for key in (
                "pid",
                "starttime",
                "sid",
                "returncode",
                "signal",
                "stderr_path",
                "status_path",
            )
            if main.get(key) not in (None, "")
        }
    candidates = processes.get("candidates") if isinstance(processes, Mapping) else None
    if isinstance(candidates, (list, tuple)):
        reduced["processes"]["candidates"] = [
            {
                "pid": _small_identifier(item.get("pid"))
                if isinstance(item, Mapping)
                else _small_identifier(item),
            }
            for item in candidates[:32]
        ]
    return reduced


def _minimal_bundle(bundle: object) -> dict[str, Any]:
    """Build a fixed-shape, small bundle after normal reduction is insufficient."""
    source = bundle if isinstance(bundle, Mapping) else {}
    worker = source.get("worker")
    reduced_worker = {"pid": os.getpid()}
    if isinstance(worker, Mapping):
        for key in ("worker_index", "host"):
            value = worker.get(key)
            if value not in (None, ""):
                reduced_worker[key] = _small_identifier(value)
    errors = source.get("error_chain")
    reduced_errors: list[dict[str, Any]] = []
    if isinstance(errors, (list, tuple)) and errors:
        first = errors[0]
        if isinstance(first, Mapping):
            reduced_errors.append(
                {
                    "type": _small_identifier(first.get("type")) or "unknown",
                    "message": _small_identifier(first.get("message"), limit=1024) or "",
                }
            )
    unavailable = lambda: {"available": False, "reason": _BUNDLE_SIZE_REASON}
    return {
        "captured_at": _small_identifier(source.get("captured_at")) or _now(),
        "worker": reduced_worker,
        "error_chain": reduced_errors,
        "traceback": [unavailable()],
        "vm": _minimal_process_snapshot(source.get("vm")),
        "cgroup": unavailable(),
        "dev_shm": unavailable(),
        "recent_dmesg": unavailable(),
        "recent_kernel_journal": unavailable(),
        "coredump": unavailable(),
        "qemu_backtrace": unavailable(),
        "stderr_and_status_tails": [unavailable()],
        "kill_audit_tail": unavailable(),
        "host_pressure_tails": [unavailable()],
    }


def _serialise_bundle(bundle: Mapping[str, Any]) -> bytes:
    return json.dumps(_jsonable(bundle), indent=2, sort_keys=True).encode("utf-8") + b"\n"


def _bounded_bundle_serialisation(bundle: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    """Serialize normally, reduce diagnostics, then fall back to a tiny shape."""
    serialised = _serialise_bundle(bundle)
    if len(serialised) <= _MAX_BUNDLE_BYTES:
        return bundle, serialised
    for field in (
        "stderr_and_status_tails",
        "host_pressure_tails",
        "traceback",
        "recent_dmesg",
        "recent_kernel_journal",
        "coredump",
        "qemu_backtrace",
    ):
        bundle[field] = [{
            "available": False,
            "reason": _BUNDLE_SIZE_REASON,
        }]
    serialised = _serialise_bundle(bundle)
    if len(serialised) <= _MAX_BUNDLE_BYTES:
        return bundle, serialised
    reduced = _minimal_bundle(bundle)
    serialised = _serialise_bundle(reduced)
    if len(serialised) <= _MAX_BUNDLE_BYTES:
        return reduced, serialised
    # This is a fixed, scalar-only skeleton and is far below the limit even
    # if an adversarial process snapshot supplied the larger identifiers above.
    reduced = _minimal_bundle({})
    serialised = _serialise_bundle(reduced)
    return reduced, serialised


def _valid_bundle(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_BUNDLE_BYTES:
            return False
        payload = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(payload, dict) and bool(payload.get("captured_at"))
    except (OSError, ValueError, TypeError):
        return False


def write_qemu_crash_bundle(
    result_dir: str | os.PathLike[str],
    error: BaseException | None,
    *,
    env: object = None,
    agent: object = None,
    args: object = None,
    logger: object = None,
) -> Path | None:
    """Write bounded task-local diagnostics and never raise to the caller."""
    bundle_path = Path(result_dir) / "qemu_crash_bundle.json"
    try:
        if _valid_bundle(bundle_path):
            return bundle_path
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        run_dir_value = getattr(args, "run_dir", None) if args is not None else None
        run_dir = Path(run_dir_value) if run_dir_value else None
        root = qemu_log_root()
        snapshot = _process_snapshot(env, agent)
        gate = {
            key: _jsonable(os.environ[key])
            for key in _SAFE_GATE_ENV_KEYS
            if key in os.environ
        }
        manager = getattr(agent, "_parallel_mgr", None) if agent is not None else None
        pool = getattr(manager, "_warm_pool", None) if manager is not None else None
        snapshot["snapshot_gate"] = {
            "environment": gate,
            "manager": {
                key: _jsonable(getattr(manager, key, None))
                for key in ("_last_cleanup_external_reap", "_last_rollout_manager_timing")
                if manager is not None and getattr(manager, key, None) is not None
            },
            "warm_pool": {
                "is_warm": _jsonable(getattr(pool, "is_warm", None)),
                "last_manager_timing": _jsonable(getattr(pool, "_last_manager_timing", None)),
            },
        }
        audit_path = os.environ.get(QEMU_KILL_AUDIT_ENV, "").strip()
        if not audit_path and root:
            audit_path = str(root / QEMU_KILL_AUDIT_NAME)
        audit_tail = _tail_text(Path(audit_path)) if audit_path else {
            "available": False,
            "reason": "QEMU kill audit path unavailable",
        }
        traceback_lines = traceback.format_exception(error) if error else []
        bundle = {
            "captured_at": _now(),
            "worker": {
                "pid": os.getpid(),
                "worker_index": os.environ.get("OSWORLD_QEMU_WORKER_INDEX"),
                "host": socket.gethostname(),
                "run_dir": str(run_dir) if run_dir else None,
                "qemu_log_root": str(root) if root else None,
            },
            "error_chain": _error_chain(error),
            "traceback": [_jsonable(line) for line in traceback_lines[-40:]],
            "vm": snapshot,
            "cgroup": _read_cgroup_files(),
            "dev_shm": _command_tail(["df", "-h", "/dev/shm"]),
            "recent_dmesg": _command_tail(["dmesg", "-T"]),
            "recent_kernel_journal": _command_tail(["journalctl", "-k", "--no-pager", "-n", "200"]),
            "coredump": _command_tail(_coredump_command()),
            "qemu_backtrace": _qemu_hang_backtrace(error, snapshot, root),
            "stderr_and_status_tails": _artifact_tails(root, bundle_path.parent),
            "kill_audit_tail": audit_tail,
            "host_pressure_tails": _pressure_tails(run_dir),
        }
        bundle, serialised = _bounded_bundle_serialisation(bundle)
        with _BUNDLE_LOCK:
            if _valid_bundle(bundle_path):
                return bundle_path
            temp_path = bundle_path.with_name(
                f".{bundle_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                temp_path.write_bytes(serialised)
                try:
                    os.link(temp_path, bundle_path)
                except FileExistsError:
                    if _valid_bundle(bundle_path):
                        return bundle_path
                    os.replace(temp_path, bundle_path)
                return bundle_path
            finally:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
    except Exception as exc:
        if logger is not None:
            try:
                logger.debug("Could not write QEMU crash bundle %s: %s", bundle_path, exc)
            except Exception:
                pass
        return None


# Short aliases keep call sites readable and make helper intent obvious in tests.
ensure_worker_qemu_log_root = configure_worker_qemu_logging
write_crash_bundle = write_qemu_crash_bundle
