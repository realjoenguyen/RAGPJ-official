"""Restart locally managed vLLM servers after context-length 400s."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import time
from typing import Any, Iterator, Optional, Sequence
import urllib.parse
import urllib.request


@dataclass(frozen=True)
class ContextLengthError:
    limit: Optional[int]
    requested: int


_NUM_RE = r"([0-9][0-9,]*)"
_CONTEXT_LENGTH_PATTERNS: tuple[tuple[re.Pattern[str], tuple[str, str]], ...] = (
    # Newer vLLM: "requested 4096 output tokens and your prompt contains at
    # least 25905 input tokens, for a total of at least 30001 tokens".
    (
        re.compile(
            rf"maximum context length is\s*{_NUM_RE}\s*tokens?.*?"
            rf"for a total of\s*(?:at least\s*)?{_NUM_RE}\s*tokens?",
            re.IGNORECASE | re.DOTALL,
        ),
        ("limit", "requested"),
    ),
    (
        re.compile(
            rf"maximum context length is\s*{_NUM_RE}\s*tokens?.*?"
            rf"requested\s*{_NUM_RE}\s*tokens?",
            re.IGNORECASE | re.DOTALL,
        ),
        ("limit", "requested"),
    ),
    (
        re.compile(
            rf"requested\s*{_NUM_RE}\s*tokens?.*?"
            rf"maximum context length is\s*{_NUM_RE}\s*tokens?",
            re.IGNORECASE | re.DOTALL,
        ),
        ("requested", "limit"),
    ),
    (
        re.compile(
            rf"maximum context length is\s*{_NUM_RE}\s*tokens?.*?"
            rf"messages resulted in\s*{_NUM_RE}\s*tokens?",
            re.IGNORECASE | re.DOTALL,
        ),
        ("limit", "requested"),
    ),
    (
        re.compile(
            rf"max(?:imum)?(?:\s+\w+){{0,4}}\s+len(?:gth)?\s*"
            rf"\(?\s*{_NUM_RE}\s*\)?.*?"
            rf"(?:prompt|request|requested|input|current).*?len(?:gth)?\s*"
            rf"\(?\s*{_NUM_RE}\s*\)?",
            re.IGNORECASE | re.DOTALL,
        ),
        ("limit", "requested"),
    ),
    (
        re.compile(
            rf"(?:prompt|request|requested|input|current).*?len(?:gth)?\s*"
            rf"\(?\s*{_NUM_RE}\s*\)?.*?"
            rf"max(?:imum)?(?:\s+\w+){{0,4}}\s+len(?:gth)?\s*"
            rf"\(?\s*{_NUM_RE}\s*\)?",
            re.IGNORECASE | re.DOTALL,
        ),
        ("requested", "limit"),
    ),
    (
        re.compile(
            rf"max[_-]model[_-]len\s*[=:]\s*{_NUM_RE}.*?"
            rf"(?:prompt|request|requested|input|current).*?"
            rf"(?:len(?:gth)?|tokens?)\s*[=:]?\s*{_NUM_RE}",
            re.IGNORECASE | re.DOTALL,
        ),
        ("limit", "requested"),
    ),
)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _safe_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def parse_context_length_error(error_text: str) -> Optional[ContextLengthError]:
    """Extract vLLM context-limit and requested-token counts from an error string."""
    text = str(error_text or "")
    lower = text.lower()
    if not (
        "context length" in lower
        or "context_length_exceeded" in lower
        or "max seq len" in lower
        or "max_model_len" in lower
    ):
        return None

    for pattern, order in _CONTEXT_LENGTH_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        values = dict(
            zip(order, (_safe_int(match.group(1)), _safe_int(match.group(2))))
        )
        limit = values.get("limit")
        requested = values.get("requested")
        if requested is None:
            continue
        if limit is not None and requested <= limit:
            continue
        return ContextLengthError(limit=limit, requested=requested)
    return None


def rewrite_launch_command_max_len(
    argv: Sequence[str], max_model_len: int
) -> list[str]:
    """Return argv with its vLLM max length updated for repo launcher scripts."""
    rewritten = list(argv)
    value = str(int(max_model_len))
    direct_vllm = any(Path(arg).name == "vllm" for arg in rewritten) and any(
        arg == "serve" for arg in rewritten
    )
    preferred_flag = "--max-model-len" if direct_vllm else "--max_len"
    flags = ("--max_len", "--max-model-len", "--max_model_len")

    i = 0
    while i < len(rewritten):
        arg = rewritten[i]
        if arg in flags and i + 1 < len(rewritten):
            rewritten[i + 1] = value
            return rewritten
        for flag in flags:
            prefix = f"{flag}="
            if arg.startswith(prefix):
                rewritten[i] = f"{flag}={value}"
                return rewritten
        i += 1

    rewritten.extend([preferred_flag, value])
    return rewritten


def compute_target_max_model_len(
    error_info: ContextLengthError,
    current_max_model_len: Optional[int] = None,
) -> int:
    """Choose the next max-model-len with a small cushion and stable rounding."""
    margin = int(os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_MARGIN_TOKENS", "1024"))
    factor = float(os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_FACTOR", "1.10"))
    multiple = int(os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_ROUND_TO", "1024"))
    base = max(error_info.requested, (current_max_model_len or 0) + 1)
    target = max(base + margin, math.ceil(base * factor))
    if multiple > 1:
        target = ((target + multiple - 1) // multiple) * multiple

    cap = _safe_int(os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_MAX_LEN"))
    if cap is not None and target > cap:
        target = cap
    return target


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _vllm_config_dir() -> Path:
    return _repo_root() / ".vllm_server_configs"


def _extract_port(base_url: str) -> Optional[str]:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.port:
        return str(parsed.port)
    match = re.search(r":(\d+)", base_url)
    return match.group(1) if match else None


def _detect_ssh_tunnel_host(port: str) -> str:
    try:
        result = subprocess.run(
            ["pgrep", "-af", rf"ssh.*-L.*{re.escape(port)}:"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return ""
    for line in result.stdout.strip().splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        remote = parts[-1]
        if remote.startswith("-"):
            continue
        remote = remote.rsplit("@", 1)[-1].split(":", 1)[0].split(".", 1)[0]
        if remote:
            return remote
    return ""


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _select_vllm_config(
    port: str, preferred_host: str = ""
) -> Optional[dict[str, Any]]:
    config_dir = _vllm_config_dir()
    hostname = socket.gethostname().split(".", 1)[0]
    tunnel_host = _detect_ssh_tunnel_host(port)
    for host in dict.fromkeys(h for h in [tunnel_host, preferred_host, hostname] if h):
        cfg = _read_json(config_dir / f"{host}_{port}.json")
        if cfg:
            return cfg

    candidates = sorted(
        config_dir.glob(f"*_{port}.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for candidate in candidates:
        cfg = _read_json(candidate)
        if cfg:
            return cfg
    return None


@contextmanager
def _restart_lock(port: str) -> Iterator[None]:
    config_dir = _vllm_config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    lock_path = config_dir / f"context_restart_{port}.lock"
    timeout = float(os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_LOCK_TIMEOUT", "600"))
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
    deadline = time.time() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise TimeoutError(f"timed out waiting for {lock_path}")
                time.sleep(1)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _local_host_aliases() -> set[str]:
    hostname = socket.gethostname()
    short = hostname.split(".", 1)[0]
    aliases = {"", "localhost", "127.0.0.1", hostname, short}
    try:
        aliases.add(socket.getfqdn())
    except Exception:
        pass
    return aliases


def _is_local_host(host: str) -> bool:
    normalized = (host or "").split(".", 1)[0]
    return host in _local_host_aliases() or normalized in _local_host_aliases()


def _restart_env(max_model_len: int) -> dict[str, str]:
    env = os.environ.copy()
    env["VLLM_MAX_MODEL_LEN_GTA1"] = str(max_model_len)
    env["OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG"] = "1"
    env["OSWORLD_VLLM_CONTEXT_RESTART_TARGET_MAX_LEN"] = str(max_model_len)
    return env


def _remote_env_assignments(env: dict[str, str]) -> dict[str, str]:
    keys = (
        "PATH",
        "CONDA_PREFIX",
        "LD_LIBRARY_PATH",
        "PYTHONPATH",
        "CUDA_HOME",
        "HF_HOME",
        "HF_HUB_OFFLINE",
        "OSWORLD_LOCAL_HF_HOME",
        "OSWORLD_NFS_HF_HOME",
        "VLLM_CACHE_ROOT",
        "VLLM_MAX_MODEL_LEN_GTA1",
        "OSWORLD_VLLM_AUTO_RESTART_APPEND_LOG",
        "OSWORLD_VLLM_CONTEXT_RESTART_TARGET_MAX_LEN",
    )
    return {key: env[key] for key in keys if env.get(key)}


def _launch_restart_command(
    cfg: dict[str, Any],
    argv: Sequence[str],
    max_model_len: int,
) -> None:
    host = str(cfg.get("hostname") or "")
    port = str(cfg.get("port") or "")
    config_dir = _vllm_config_dir()
    log_host = host or socket.gethostname().split(".", 1)[0]
    wrapper_log = config_dir / f"context_restart_{log_host}_{port}.log"
    env = _restart_env(max_model_len)
    cwd = _repo_root()

    if _is_local_host(host):
        with wrapper_log.open("ab") as log:
            log.write(
                f"\n===== context-length restart target={max_model_len} at {time.strftime('%Y-%m-%dT%H:%M:%S%z')} =====\n".encode()
            )
            subprocess.Popen(
                list(argv),
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        return

    env_parts = " ".join(
        f"{key}={shlex.quote(value)}"
        for key, value in _remote_env_assignments(env).items()
    )
    remote_cmd = (
        f"cd {shlex.quote(str(cwd))} && "
        f"printf '\\n===== context-length restart target={max_model_len} at %s =====\\n' "
        f'"$(date -Iseconds)" >> {shlex.quote(str(wrapper_log))} && '
        f"nohup env {env_parts} {shlex.join(list(argv))} "
        f">> {shlex.quote(str(wrapper_log))} 2>&1 < /dev/null &"
    )
    subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, remote_cmd],
        check=True,
        timeout=20,
    )


def _models_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/v1"):
        clean = clean[:-3]
    return f"{clean}/v1/models"


def _query_vllm_model_max_len(base_url: str) -> tuple[bool, Optional[int]]:
    try:
        with urllib.request.urlopen(_models_url(base_url), timeout=5) as resp:
            data = json.loads(resp.read())
    except Exception:
        return False, None
    models = data.get("data", []) if isinstance(data, dict) else []
    if not models:
        return True, None
    return True, _safe_int(models[0].get("max_model_len"))


def _wait_for_vllm_restart(
    base_url: str,
    port: str,
    target_max_model_len: int,
    preferred_host: str,
) -> bool:
    timeout = float(os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_WAIT_SEC", "600"))
    interval = float(os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_POLL_SEC", "5"))
    deadline = time.time() + timeout
    while True:
        cfg = _select_vllm_config(port, preferred_host=preferred_host) or {}
        cfg_ready = (_safe_int(cfg.get("max_model_len")) or 0) >= target_max_model_len
        api_ready, api_max_len = _query_vllm_model_max_len(base_url)
        if api_ready and (
            (api_max_len is not None and api_max_len >= target_max_model_len)
            or (api_max_len is None and cfg_ready)
        ):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(interval)


def restart_vllm_for_context_length(
    base_url: str,
    error_info: ContextLengthError,
    logger: Optional[logging.Logger] = None,
) -> bool:
    """Restart the configured vLLM service with a larger max-model-len.

    Returns True only after the endpoint is reachable again and metadata/config show
    the larger limit.
    """
    if not _env_flag("OSWORLD_VLLM_AUTO_RESTART_ON_CONTEXT_LENGTH", False):
        return False
    port = _extract_port(base_url)
    if not port:
        return False

    with _restart_lock(port):
        cfg = _select_vllm_config(port)
        if not cfg:
            if logger:
                logger.error(
                    "Cannot auto-restart vLLM: no config found for port %s", port
                )
            return False

        current_max_len = _safe_int(cfg.get("max_model_len")) or error_info.limit
        if current_max_len is not None and current_max_len >= error_info.requested:
            return _wait_for_vllm_restart(
                base_url,
                port,
                current_max_len,
                str(cfg.get("hostname") or ""),
            )

        target = compute_target_max_model_len(error_info, current_max_len)
        if target <= (current_max_len or 0):
            if logger:
                logger.error(
                    "Cannot auto-restart vLLM: target max_model_len=%s is not above current=%s",
                    target,
                    current_max_len,
                )
            return False

        launch_cmd = str(cfg.get("launch_cmd") or "").strip()
        if not launch_cmd:
            if logger:
                logger.error(
                    "Cannot auto-restart vLLM: config for port %s has no launch_cmd",
                    port,
                )
            return False
        try:
            argv = rewrite_launch_command_max_len(shlex.split(launch_cmd), target)
        except ValueError as exc:
            if logger:
                logger.error("Cannot parse vLLM launch_cmd for port %s: %s", port, exc)
            return False

        if logger:
            logger.warning(
                "Auto-restarting vLLM on port %s with max_model_len %s -> %s "
                "after request length %s exceeded the server limit.",
                port,
                current_max_len,
                target,
                error_info.requested,
            )
        try:
            _launch_restart_command(cfg, argv, target)
        except Exception as exc:
            if logger:
                logger.error("Failed to launch vLLM context-length restart: %s", exc)
            return False

        return _wait_for_vllm_restart(
            base_url,
            port,
            target,
            str(cfg.get("hostname") or ""),
        )
