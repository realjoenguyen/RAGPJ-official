"""Chrome-specific GT-rollout snapshot mitigations and diagnostics."""

from __future__ import annotations

import logging
import os
import time

logger = logging.getLogger("desktopenv.agent")


def _maybe_probe_timeticks(agent, phase: str) -> None:
    """Probe Chrome's ``performance.now()`` / ``Date.now()`` / ``timeOrigin``
    before savevm (``phase="pre-savevm"``) or after loadvm
    (``phase="post-loadvm"``). Compares across the snapshot cycle to detect
    monotonic-clock jumps that would mis-fire scheduled timer callbacks
    (hypothesis H3).

    Env-gated on ``GT_ROLLOUT_TIMETICKS_PROBE=1``. Caches the pre-savevm
    reading on ``agent._gt_timeticks_pre`` so post-loadvm callers can log the
    delta.
    """
    if os.environ.get("GT_ROLLOUT_TIMETICKS_PROBE", "0").strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    try:
        endpoint = getattr(agent, "_chromium_endpoint", None)
        if not endpoint:
            return
        vm_ip, chromium_port = endpoint
        if not vm_ip or not chromium_port:
            return
        from desktop_env.controllers.browser_loading import probe_chrome_timeticks

        probe = probe_chrome_timeticks(vm_ip, chromium_port)
        if not isinstance(probe, dict):
            return
        if phase == "pre-savevm":
            agent._gt_timeticks_pre = probe
            logger.info(
                "GT-Rollout timeticks PRE-savevm: perf_now=%.3fms date_now=%.0fms timeOrigin=%.0fms",
                probe.get("perf_now_ms", -1),
                probe.get("date_now_ms", -1),
                probe.get("time_origin_ms", -1),
            )
        else:
            pre = getattr(agent, "_gt_timeticks_pre", None)
            if pre and isinstance(pre, dict):
                d_perf = probe.get("perf_now_ms", 0) - pre.get("perf_now_ms", 0)
                d_date = probe.get("date_now_ms", 0) - pre.get("date_now_ms", 0)
                skew = d_perf - d_date  # ideally ~0 if clocks stayed in sync
                logger.info(
                    "GT-Rollout timeticks POST-loadvm: perf_now=%.3fms date_now=%.0fms "
                    "d_perf=%.3fms d_date=%.0fms skew=%.3fms%s",
                    probe.get("perf_now_ms", -1),
                    probe.get("date_now_ms", -1),
                    d_perf,
                    d_date,
                    skew,
                    " ⚠️ JUMP" if abs(skew) > 100 else "",
                )
            else:
                logger.info(
                    "GT-Rollout timeticks POST-loadvm: perf_now=%.3fms date_now=%.0fms (no pre-savevm baseline)",
                    probe.get("perf_now_ms", -1),
                    probe.get("date_now_ms", -1),
                )
    except Exception as e:
        logger.warning("GT-Rollout timeticks probe (%s) failed: %s", phase, e)


def _maybe_kill_network_service(agent) -> None:
    """Kill Chrome's Network Service utility process after loadvm so Chrome
    auto-respawns it with a fresh socket pool. Non-destructive to browser +
    tabs + renderers — only the socket pool / HTTP cache / DNS cache reset.

    Root cause: savevm captures Chrome's HTTP socket pool; post-loadvm the
    guest's TCP state is rolled back each cycle but SLiRP's external sockets
    + the remote server TCP are not, so replayed packets hit diverged
    windows and get dropped. Replacing the Network Service gives Chrome
    fresh TCP 4-tuples on the next navigate, sidestepping the divergence.

    Verified 5/5 on the
    reproduction where Chrome had navigated to an origin before savevm.

    Gated on ``GT_ROLLOUT_CHROME_NETSVC_KILL=1`` (default on). Set to ``0``
    to disable (e.g. for A/B measurement or non-Chrome tasks where the call
    is a no-op but adds ~2.5 s latency).
    """
    if os.environ.get("GT_ROLLOUT_CHROME_NETSVC_KILL", "1").strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    try:
        # We just need server_port (to hit /run_python). No CDP here.
        server_url = getattr(agent, "_server_url", None)
        server_port = None
        vm_ip = None
        if server_url:
            try:
                # server_url like "http://10.x.x.x:5000"
                _, rest = server_url.split("://", 1)
                host_port = rest.rstrip("/")
                vm_ip, port_str = host_port.rsplit(":", 1)
                server_port = int(port_str.split("/", 1)[0])
            except Exception:
                pass
        if server_port is None or vm_ip is None:
            controller = getattr(agent, "_controller", None)
            http_srv = getattr(controller, "http_server", None) if controller else None
            if http_srv:
                try:
                    _, rest = http_srv.split("://", 1)
                    host_port = rest.rstrip("/")
                    vm_ip, port_str = host_port.rsplit(":", 1)
                    server_port = int(port_str.split("/", 1)[0])
                except Exception:
                    pass
        if not vm_ip or not server_port:
            logger.warning(
                "GT-Rollout: netsvc kill skipped — missing endpoint "
                "(vm_ip=%s server_port=%s)",
                vm_ip,
                server_port,
            )
            return
        from desktop_env.controllers.browser_loading import kill_chrome_network_service

        controller = getattr(agent, "_controller", None)
        res = kill_chrome_network_service(
            vm_ip,
            server_port,
            qga_client=getattr(controller, "_qga_client", None) if controller else None,
        )
        if isinstance(res, dict):
            logger.info(
                "GT-Rollout: post-loadvm netsvc kill %s "
                "(transport=%s, respawned=%s, found=%s, new=%s, %.2fs)",
                res.get("status", "?"),
                res.get("transport", "?"),
                res.get("respawned"),
                res.get("found_pids"),
                res.get("new_pids"),
                res.get("elapsed_s", 0.0),
            )
    except Exception as e:
        logger.warning("GT-Rollout: post-loadvm netsvc kill failed: %s", e)


def _maybe_quiesce_chrome(agent) -> None:
    """Force Chrome into a fully-stable state before savevm.

    Chrome's ``NavigationController`` state does not survive savevm/loadvm
    cleanly unless Chrome is fully quiet at savevm time. If savevm captures
    Chrome with any pending navigation, background fetch, or unflushed JS
    task, every post-loadvm main-frame navigation returns
    ``net::ERR_ABORTED`` — exactly the GT-rollout mismatch pattern.

    This helper runs the CDP sequence verified to prevent the wedge
    (from an earlier diagnostic run):

      1. ``Page.stopLoading``
      2. Wait for ``Page.lifecycleEvent: networkIdle``
      3. ``await requestIdleCallback(r, {timeout: 1000})``
      4. …then savevm.

    Gated on ``GT_ROLLOUT_CHROME_QUIESCE=1`` (default off). No-op when
    disabled, when the active tab is chrome://, or when CDP is unreachable.
    """
    if os.environ.get("GT_ROLLOUT_CHROME_QUIESCE", "0").strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    try:
        endpoint = getattr(agent, "_chromium_endpoint", None)
        if not endpoint:
            return
        vm_ip, chromium_port = endpoint
        if not vm_ip or not chromium_port:
            return
        from desktop_env.controllers.browser_loading import quiesce_chrome_for_savevm

        res = quiesce_chrome_for_savevm(vm_ip, chromium_port)
        if isinstance(res, dict):
            logger.info(
                "GT-Rollout: pre-savevm Chrome quiesce %s "
                "(networkIdle=%s, idle_cb=%s, %.3fs)",
                "ok"
                if res.get("saw_networkidle") and res.get("idle_cb_done")
                else "partial",
                res.get("saw_networkidle"),
                res.get("idle_cb_done"),
                res.get("quiesce_s", 0.0),
            )
    except Exception as e:
        logger.warning("GT-Rollout: pre-savevm Chrome quiesce failed: %s", e)


def _maybe_drain_microtasks(agent) -> None:
    """Diagnostic: drain Chrome's JS microtask queue + yield one macrotask
    slot before savevm captures VM state.

    Gated on ``GT_ROLLOUT_MICROTASK_DRAIN=1``. Tests the "savevm captures
    mid-microtask heap" hypothesis — if mismatches drop when we drain pre-
    savevm, the in-flight microtask chain is part of the divergence path.
    No-op when disabled, when the active tab is chrome://, or when CDP is
    unreachable.
    """
    if os.environ.get("GT_ROLLOUT_MICROTASK_DRAIN", "0").strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return
    try:
        endpoint = getattr(agent, "_chromium_endpoint", None)
        if not endpoint:
            return
        vm_ip, chromium_port = endpoint
        if not vm_ip or not chromium_port:
            return
        from desktop_env.controllers.browser_loading import drain_chrome_microtasks

        t0 = time.time()
        ok = drain_chrome_microtasks(vm_ip, chromium_port)
        elapsed_ms = (time.time() - t0) * 1000
        if ok is True:
            logger.info(
                "GT-Rollout: pre-savevm microtask drain ok (%.0f ms)", elapsed_ms
            )
        elif ok is False:
            logger.warning(
                "GT-Rollout: pre-savevm microtask drain eval errored (%.0f ms)",
                elapsed_ms,
            )
        # ok is None → not a Chrome context, silently skip
    except Exception as e:
        logger.warning("GT-Rollout: pre-savevm microtask drain failed: %s", e)




maybe_probe_timeticks = _maybe_probe_timeticks
maybe_kill_network_service = _maybe_kill_network_service
maybe_quiesce_chrome = _maybe_quiesce_chrome
maybe_drain_microtasks = _maybe_drain_microtasks
