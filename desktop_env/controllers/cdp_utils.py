"""Chrome DevTools Protocol connection helpers."""

from __future__ import annotations

from typing import Optional


def _resolve_cdp_host(vm_ip: Optional[str]) -> Optional[str]:
    """Return an IP address to use when calling Chrome's DevTools endpoint."""
    if not vm_ip:
        return vm_ip
    if vm_ip in ("localhost", "127.0.0.1", "::1"):
        return vm_ip
    import socket as _socket

    try:
        return _socket.gethostbyname(vm_ip)
    except Exception:
        return vm_ip
