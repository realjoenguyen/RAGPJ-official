"""Post-load repairs for warm parallel-rollout guests."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

from .warm_clock import time


logger = logging.getLogger("desktopenv.agent")


def _qga_client_cls():
    from scripts.python.qemu import QGAGuestAgent

    return QGAGuestAgent


def _kill_chrome_network_service(*args, **kwargs):
    from desktop_env.controllers.browser_loading import kill_chrome_network_service

    return kill_chrome_network_service(*args, **kwargs)


def _repair_one(pool, idx: int) -> bool:
    server_port, monitor_port = pool._port_pairs[idx]

    try:
        pool._hmp_commands(monitor_port, ["set_link net0 off"], timeout=5.0)
        time.sleep(0.1)
        pool._hmp_commands(monitor_port, ["set_link net0 on"], timeout=5.0)
    except Exception as exc:
        logger.warning("Warm VM %d: restored NIC reset failed: %s", idx, exc)
        return False

    qga = None
    qga_error = None
    try:
        qga_ports = getattr(pool, "_qga_ports", [])
        if idx < len(qga_ports) and qga_ports[idx]:
            try:
                qga = _qga_client_cls()(
                    host="localhost",
                    port=int(qga_ports[idx]),
                    ssh_host=pool.ssh_host,
                    timeout=5.0,
                )
                qga.connect()
            except Exception as exc:
                qga_error = exc
                if qga is not None:
                    try:
                        qga.close()
                    except Exception:
                        pass
                qga = None
                logger.warning(
                    "Warm VM %d: QGA unavailable for Chrome repair; "
                    "trying guest HTTP: %s",
                    idx,
                    exc,
                )

        result = _kill_chrome_network_service(
            pool.ssh_host or "localhost",
            server_port,
            qga_client=qga,
        )
    except Exception as exc:
        logger.warning(
            "Warm VM %d: restored Chrome repair failed: %s%s",
            idx,
            exc,
            f" (QGA also failed: {qga_error})" if qga_error else "",
        )
        return False
    finally:
        if qga is not None:
            try:
                qga.close()
            except Exception:
                pass

    # A non-browser guest has no Network Service and needs only the NIC reset.
    status = result.get("status") if isinstance(result, dict) else None
    if status in {"ok", "no_netsvc"}:
        logger.info(
            "Warm VM %d: post-load network normalized (netsvc=%s)",
            idx,
            status,
        )
        return True

    logger.warning(
        "Warm VM %d: post-load network normalization incomplete: %r",
        idx,
        result,
    )
    return False


def normalize_restored_guests(pool) -> bool:
    """Reset restored NIC/socket state before warm candidates execute actions."""
    count = len(getattr(pool, "_pids", []))
    if count == 0:
        return False
    with ThreadPoolExecutor(max_workers=count) as executor:
        results = list(executor.map(lambda idx: _repair_one(pool, idx), range(count)))
    return all(results)
