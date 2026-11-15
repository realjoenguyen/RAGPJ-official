from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class ProxyVerifyResult:
    ok: bool
    reason: str
    proxy_ip: str = "?"
    direct_ip: str = "?"


_PROXY_IP_SECTIONS = (
    "PROXY_IP_FALLBACK",
    "PROXY_IP_FALLBACK_2",
    "PROXY_IP",
)
_DIRECT_IP_SECTIONS = ("DIRECT_IP", "DIRECT_IP_FALLBACK")
_IP_PATTERNS = (
    re.compile(r'"origin"\s*:\s*"([^"]+)"'),
    re.compile(r'"ip"\s*:\s*"([^"]+)"'),
    re.compile(r"^ip=([^\s]+)$", re.MULTILINE),
    re.compile(r"^\s*((?:\d{1,3}\.){3}\d{1,3})\s*$"),
)


def _extract_section(output: str, marker: str) -> str:
    start_marker = f"=== {marker} ==="
    start = output.find(start_marker)
    if start < 0:
        return ""
    start = output.find("\n", start)
    if start < 0:
        return ""
    # curl JSON bodies do not necessarily end with a newline, so the next
    # section marker can be adjacent to the body (``}=== NEXT ===``).
    end = output.find("===", start + 1)
    if end < 0:
        end = len(output)
    return output[start + 1 : end]


def _extract_ip(section: str) -> str | None:
    for pattern in _IP_PATTERNS:
        match = pattern.search(section)
        if match:
            return match.group(1)
    return None


def _first_ip_from_sections(output: str, markers: tuple[str, ...]) -> str | None:
    for marker in markers:
        ip = _extract_ip(_extract_section(output, marker))
        if ip:
            return ip
    return None


def _ips_from_sections(output: str, markers: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        ip
        for marker in markers
        if (ip := _extract_ip(_extract_section(output, marker)))
    )


def parse_proxy_verify_output(output: str) -> ProxyVerifyResult:
    if "NOT_RUNNING" in output:
        return ProxyVerifyResult(ok=False, reason="not_running")

    proxy_ips = _ips_from_sections(output, _PROXY_IP_SECTIONS)
    proxy_ip = proxy_ips[0] if proxy_ips else None
    direct_ip = _first_ip_from_sections(output, _DIRECT_IP_SECTIONS) or "?"
    if proxy_ip:
        if direct_ip != "?" and direct_ip in proxy_ips:
            return ProxyVerifyResult(
                ok=False,
                reason="proxy_bypassed",
                proxy_ip=direct_ip,
                direct_ip=direct_ip,
            )
        if len(proxy_ips) < 2:
            return ProxyVerifyResult(
                ok=False,
                reason="proxy_insufficient_samples",
                proxy_ip=proxy_ip,
                direct_ip=direct_ip,
            )
        # A dual-stack upstream can expose its IPv4 exit to A-only services and
        # its IPv6 exit to Cloudflare. Treat two agreeing probes as the stable
        # result instead of requiring every successful probe to be identical.
        stable_proxy_ip = next(
            (ip for ip in proxy_ips if proxy_ips.count(ip) >= 2), None
        )
        if stable_proxy_ip:
            return ProxyVerifyResult(
                ok=True,
                reason="ok",
                proxy_ip=stable_proxy_ip,
                direct_ip=direct_ip,
            )
        return ProxyVerifyResult(
            ok=False,
            reason="proxy_unstable",
            proxy_ip=",".join(proxy_ips),
            direct_ip=direct_ip,
        )

    if "=== PROXY_IP ===" in output:
        return ProxyVerifyResult(
            ok=False,
            reason="upstream_unreachable",
            direct_ip=direct_ip,
        )

    return ProxyVerifyResult(ok=False, reason="inconclusive", direct_ip=direct_ip)
