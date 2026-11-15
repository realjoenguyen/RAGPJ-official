"""Guest-memory balloon helpers for savevm size reduction."""

from __future__ import annotations

import logging
import os

from desktop_env.controllers.python_utils import _make_rst_session

logger = logging.getLogger("desktopenv.agent")


def _post_vm(url: str, **kwargs):
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault("Connection", "close")
    session = _make_rst_session()
    try:
        return session.post(url, headers=headers, **kwargs)
    finally:
        try:
            session.close()
        except Exception:
            pass


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _qga_for_agent(agent):
    qga = getattr(agent, "_qga_client", None)
    if qga is not None:
        return qga
    controller = getattr(agent, "_controller", None)
    return getattr(controller, "_qga_client", None)


def _qga_bash(agent, command: str, timeout: float):
    if not _env_flag("OSWORLD_QGA_EXECUTE_FIRST", False):
        return None
    qga = _qga_for_agent(agent)
    if qga is None:
        return None
    try:
        return qga.guest_exec("/bin/bash", ["-lc", command], timeout=timeout)
    except Exception as e:
        logger.warning("Balloon: QGA command failed (%s)", e)
        if _env_flag("OSWORLD_QGA_STRICT", False):
            return {"returncode": -1, "output": "", "error": str(e)}
        return None


def drop_guest_page_cache(agent) -> None:
    """Flush dirty pages and drop clean page cache in the guest.

    This runs right before the balloon inflate so the balloon driver can
    actually return those pages to the host within the balloon max_wait
    window. Without this, ~1-2 GB of Linux page cache pins memory and
    savevm ends up dumping it all.
    """
    if not agent._server_url:
        return
    qga_result = _qga_bash(
        agent,
        "sync && echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null",
        timeout=5,
    )
    if qga_result is not None:
        if int(qga_result.get("returncode", -1)) != 0:
            logger.warning(
                "Balloon: QGA drop_caches failed rc=%s stderr=%r",
                qga_result.get("returncode"),
                (qga_result.get("error") or "")[-500:],
            )
        return
    try:
        _post_vm(
            f"{agent._server_url}/execute",
            json={
                "command": [
                    "bash",
                    "-c",
                    "sync && echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null",
                ],
                "shell": False,
            },
            timeout=5,
        )
    except Exception as e:
        logger.warning("Balloon: drop_caches failed (%s), continuing", e)


def get_balloon_target(agent) -> int:
    """Return the balloon target in MB for savevm.

    If _balloon_target_mb == -1, auto-detect: drop guest page cache, then
    target = guest_used + 500. No hard floor (2026-04-11, user-requested):
    at low idle states (~800 MB used) the target drops to ~1300 MB so
    savevm serializes less. Dropping page cache first is what makes the
    `used` reading reflect the real working set (browser + Xorg), not
    Linux's opportunistic cache. Historical context: 256 MB headroom
    wedged the guest for 120s on `google-chrome` launch
    (run_20260409@183619_gpu-node10, 2026-04-09); 1024 MB was the prior
    conservative setting. 500 MB is between those.

    If > 0, use the fixed value. If 0, balloon is disabled.
    """
    if agent._balloon_target_mb == 0:
        return 0
    if agent._balloon_target_mb > 0:
        return agent._balloon_target_mb
    # Auto-detect from guest memory usage
    if not agent._server_url:
        return 2000
    # Biggest lever: free clean page cache so the balloon driver can
    # actually hand those pages back to the host.
    drop_guest_page_cache(agent)
    qga_result = _qga_bash(
        agent,
        "free -m | awk '/^Mem:/{print $3}'",
        timeout=10,
    )
    if qga_result is not None:
        try:
            used_mb = int((qga_result.get("output") or "").strip())
            target = used_mb + 500
            logger.info(
                "Balloon auto-detect via QGA: guest used=%dMB "
                "(post drop_caches), target=%dMB",
                used_mb,
                target,
            )
            return target
        except Exception as e:
            logger.warning("Balloon QGA auto-detect failed (%s), using 2000MB", e)
            return 2000
    try:
        r = _post_vm(
            f"{agent._server_url}/execute",
            json={
                "command": ["bash", "-c", "free -m | awk '/^Mem:/{print $3}'"],
                "shell": False,
            },
            timeout=10,
        )
        used_mb = int(r.json()["output"].strip())
        target = used_mb + 500
        logger.info(
            "Balloon auto-detect: guest used=%dMB (post drop_caches), target=%dMB",
            used_mb,
            target,
        )
        return target
    except Exception as e:
        logger.warning("Balloon auto-detect failed (%s), using 2000MB", e)
        return 2000
