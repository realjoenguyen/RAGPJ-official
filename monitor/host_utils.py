"""Host label resolution, VNC URL extraction, and IP helpers."""

import os
import re
import socket
from functools import cache
from typing import Optional
from urllib.parse import urlparse

from runtime_utils import extract_vnc_url_from_runtime_log

# VM hosts are shown by their ssh alias, not hostname.
HOST_ALIASES = {"mehdib": "vmhost1", "himeji": "vmhost2", "rx2540-m2-k80": "vmhost3"}


def _normalize_host_label(value: Optional[str]) -> Optional[str]:
    """Normalize a host-ish label for monitor display."""
    host = (value or "").strip()
    if not host:
        return None
    if host.lower() in {"n/a", "na", "none", "null", "unknown"}:
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host):
        return host
    if ":" in host and re.fullmatch(r"[0-9a-fA-F:]+", host):
        return host
    host = host.split(".", 1)[0]
    return HOST_ALIASES.get(host.lower(), host) or None


def _is_ip_host(host: Optional[str]) -> bool:
    value = (host or "").strip()
    if not value:
        return False
    return bool(
        re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", value)
        or (":" in value and re.fullmatch(r"[0-9a-fA-F:]+", value))
    )


@cache
def _resolve_host_ips(host: str) -> tuple[str, ...]:
    normalized = _normalize_host_label(host)
    if not normalized or _is_ip_host(normalized):
        return ()
    try:
        infos = socket.getaddrinfo(normalized, None)
    except Exception:
        return ()

    ips = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        if not sockaddr:
            continue
        ip = sockaddr[0]
        if ip not in ips:
            ips.append(ip)
    return tuple(ips)


def _parse_run_host_hints(model_args: Optional[dict]) -> dict:
    hints = {
        "provider": "",
        "has_docker": False,
        "has_singularity": False,
        "has_local_singularity": False,
        "current_server": None,
        "named_singularity_hosts": set(),
    }
    if not isinstance(model_args, dict):
        return hints

    provider = (model_args.get("provider_name") or "").strip().lower()
    worker_providers = model_args.get("_worker_providers")
    current_server = _normalize_host_label(
        model_args.get("current_server") or model_args.get("server")
    )
    hints["provider"] = provider
    hints["current_server"] = current_server

    if provider == "docker":
        hints["has_docker"] = True
    if provider == "singularity":
        hints["has_singularity"] = True

    if isinstance(worker_providers, list):
        for worker_provider in worker_providers:
            worker_provider = (worker_provider or "").strip().lower()
            if worker_provider == "docker":
                hints["has_docker"] = True
            elif worker_provider == "singularity":
                hints["has_singularity"] = True

    singularity_hosts = model_args.get("singularity_hosts")
    if isinstance(singularity_hosts, list):
        for spec in singularity_hosts:
            raw_host = str(spec).split(":", 1)[0].strip()
            normalized = _normalize_host_label(raw_host)
            if not normalized or normalized in {"local", "localhost"}:
                hints["has_local_singularity"] = True
            else:
                hints["named_singularity_hosts"].add(normalized)

    worker_singularity_hosts = model_args.get("_worker_singularity_hosts")
    if isinstance(worker_singularity_hosts, list):
        for raw_host in worker_singularity_hosts:
            normalized = _normalize_host_label(raw_host)
            if not normalized or normalized in {"local", "localhost"}:
                hints["has_local_singularity"] = True
            else:
                hints["named_singularity_hosts"].add(normalized)

    if (
        hints["has_singularity"]
        and not hints["has_local_singularity"]
        and not hints["named_singularity_hosts"]
        and current_server
    ):
        hints["has_local_singularity"] = True

    return hints


def _read_task_vm_host_file(result_dir: str) -> Optional[str]:
    if not result_dir or not os.path.isdir(result_dir):
        return None
    for filename in ("vm_host.txt", "vm_hostname.txt", "hostname.txt"):
        path = os.path.join(result_dir, filename)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                value = f.read().strip()
        except Exception:
            continue
        normalized = _normalize_host_label(value)
        if normalized:
            return normalized
    return None


def _read_task_raw_vnc_url(result_dir: str) -> Optional[str]:
    if not result_dir or not os.path.isdir(result_dir):
        return None

    vnc_txt = os.path.join(result_dir, "vnc_url.txt")
    if os.path.isfile(vnc_txt):
        try:
            with open(vnc_txt, "r", encoding="utf-8", errors="replace") as f:
                line = f.read().strip()
            if line:
                return line
        except Exception:
            pass

    return extract_vnc_url_from_runtime_log(os.path.join(result_dir, "runtime.log"))


def _extract_host_from_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        return _normalize_host_label(urlparse(url).hostname)
    except Exception:
        return None


def _get_task_vm_host_label(
    result_dir: str, model_args: Optional[dict] = None
) -> Optional[str]:
    """Return a trustworthy VM host label for a task, or None when unknown."""
    explicit_host = _read_task_vm_host_file(result_dir)
    if explicit_host:
        return explicit_host

    hints = _parse_run_host_hints(model_args)
    current_server = hints["current_server"]
    named_singularity_hosts = sorted(hints["named_singularity_hosts"])

    raw_vnc_host = _extract_host_from_url(_read_task_raw_vnc_url(result_dir))
    if raw_vnc_host:
        if raw_vnc_host in {"localhost", "127.0.0.1", "::1"}:
            if hints["has_local_singularity"] and current_server:
                return current_server
            if hints["has_docker"] and not hints["has_singularity"]:
                return "docker"
            return None

        if _is_ip_host(raw_vnc_host):
            if current_server and raw_vnc_host in _resolve_host_ips(current_server):
                return current_server
            for host in named_singularity_hosts:
                if raw_vnc_host in _resolve_host_ips(host):
                    return host
            if hints["has_docker"]:
                return "docker"
            return None

        if current_server and raw_vnc_host == current_server:
            return current_server
        if raw_vnc_host in named_singularity_hosts:
            return raw_vnc_host
        if hints["has_docker"]:
            return "docker"
        return raw_vnc_host

    if hints["has_local_singularity"] and current_server and not hints["has_docker"]:
        return current_server
    if len(named_singularity_hosts) == 1 and not hints["has_docker"]:
        return named_singularity_hosts[0]
    if hints["provider"] == "docker":
        return "docker"

    return None
