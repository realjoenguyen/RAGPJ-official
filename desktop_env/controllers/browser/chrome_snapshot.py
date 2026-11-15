"""Chrome helpers used around QEMU snapshot save/load cycles."""

from __future__ import annotations

import os
import time
import math
from typing import Optional

from desktop_env.qga_policy import qga_allowed_for_current_mode
from desktop_env.controllers.python_utils import _make_rst_session
from desktop_env.controllers.cdp_utils import _resolve_cdp_host


def _chrome_network_service_reset_code(
    wait_respawn_s: float,
    proc_root: str = "/proc",
) -> str:
    """Return guest code that restarts only Chrome's Network Service.

    Do not use ``pgrep -af <literal>`` here.  The literal is also present in
    the QGA/Flask ``python -c`` command line, so pgrep can return the helper's
    own PID and the helper then kills itself before returning a result.
    """
    return f"""
import os, signal, time

_PROC_ROOT = {proc_root!r}

def _network_service_pids():
    found = []
    try:
        proc_entries = os.listdir(_PROC_ROOT)
    except OSError:
        return found
    for entry in proc_entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        try:
            with open(os.path.join(_PROC_ROOT, str(pid), "cmdline"), "rb") as fh:
                argv = [part for part in fh.read().split(b"\\0") if part]
        except (FileNotFoundError, PermissionError, ProcessLookupError, OSError):
            continue
        if not argv:
            continue
        executable = os.path.basename(argv[0]).lower()
        is_chrome = b"chrome" in executable or b"chromium" in executable
        is_network_service = any(
            arg == b"--utility-sub-type=network.mojom.NetworkService"
            for arg in argv
        )
        if is_chrome and is_network_service:
            found.append(pid)
    return sorted(found)

pids = _network_service_pids()
print(f"FOUND {{pids}}")
for pid in pids:
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass

new_pids = []
if pids:
    deadline = time.monotonic() + {float(wait_respawn_s)!r}
    while time.monotonic() < deadline:
        new_pids = _network_service_pids()
        if new_pids and set(new_pids) != set(pids):
            break
        time.sleep(0.1)
print(f"NEW {{new_pids}}")
print(f"RESPAWNED {{bool(new_pids) and set(pids) != set(new_pids)}}")
"""


def kill_chrome_network_service(
    vm_ip: Optional[str],
    server_port: Optional[int],
    wait_respawn_s: float = 2.5,
    qga_client=None,
    *,
    qga_first: Optional[bool] = None,
    qga_strict: Optional[bool] = None,
    transport_timeout_s: Optional[float] = None,
) -> Optional[dict]:
    """Kill only Chrome's Network Service utility child process so Chrome
    auto-respawns it with a fresh socket pool. Preserves browser + all
    tabs/renderers; only the socket pool + HTTP cache + DNS cache reset.

    Post-loadvm, Chrome's socket pool holds TCP connections captured by
    savevm. Guest-side TCP state is rolled back each cycle, but SLiRP's
    external sockets + arxiv's server TCP are not — so guest's replayed
    packets hit TCP windows that have moved forward, get silently dropped,
    and the navigation stalls. Replacing the Network Service gives Chrome
    a fresh socket pool that opens new TCP 4-tuples on the next navigate,
    bypassing the diverged state entirely.

    Verified 5/5 on the
    pre-savevm-tainted reproduction (Chrome had nav'd to arxiv.org before
    savevm).

    Used by ``_maybe_kill_network_service`` in
    ``mm_agents/gta1/gt_rollout/snapshot.py``, env-gated on
    ``GT_ROLLOUT_CHROME_NETSVC_KILL=1``.
    """
    if not vm_ip or not server_port:
        return None
    t0 = time.time()
    code = _chrome_network_service_reset_code(wait_respawn_s)
    default_transport_timeout_s = float(wait_respawn_s) + 10.0
    if transport_timeout_s is None:
        transport_timeout = default_transport_timeout_s
    else:
        try:
            transport_timeout = float(transport_timeout_s)
            if not math.isfinite(transport_timeout):
                raise ValueError("non-finite transport timeout")
            transport_timeout = max(0.05, transport_timeout)
        except (TypeError, ValueError):
            transport_timeout = default_transport_timeout_s
    if qga_first is None:
        qga_first = os.environ.get(
            "OSWORLD_QGA_EXECUTE_FIRST", "0"
        ).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
            "y",
        }
    if qga_strict is None:
        qga_strict = os.environ.get("OSWORLD_QGA_STRICT", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
            "y",
        }
    transport_deadline = (
        time.monotonic() + transport_timeout
        if transport_timeout_s is not None
        else None
    )

    def _remaining_transport_timeout() -> float:
        if transport_deadline is None:
            return transport_timeout
        return max(0.0, transport_deadline - time.monotonic())

    def _transport_deadline_error(transport: str) -> dict:
        return {
            "status": "err",
            "error": "transport deadline exceeded",
            "elapsed_s": round(time.time() - t0, 3),
            "transport": transport,
        }

    def _parse_output(out: str, transport: str) -> dict:
        found, new, respawned = [], [], False
        for line in out.splitlines():
            if line.startswith("FOUND "):
                try:
                    found = eval(line[len("FOUND ") :].strip())  # noqa: S307 (list literal from our own code)
                except Exception:
                    pass
            elif line.startswith("NEW "):
                try:
                    new = eval(line[len("NEW ") :].strip())  # noqa: S307
                except Exception:
                    pass
            elif line.startswith("RESPAWNED "):
                respawned = line[len("RESPAWNED ") :].strip() == "True"
        return {
            "status": "ok"
            if respawned
            else ("no_netsvc" if not found else "not_respawned"),
            "found_pids": found,
            "new_pids": new,
            "respawned": respawned,
            "elapsed_s": round(time.time() - t0, 3),
            "transport": transport,
        }

    if qga_allowed_for_current_mode() and qga_first and qga_client is not None:
        qga_timeout = _remaining_transport_timeout()
        if qga_timeout <= 0.0:
            return _transport_deadline_error("qga")
        try:
            result = qga_client.execute_python(code, timeout=qga_timeout)
            if int(result.get("returncode", 0)) == 0:
                return _parse_output(result.get("output") or "", "qga")
            qga_error = result.get("error") or ""
        except Exception as e:
            qga_error = repr(e)
        if qga_strict:
            return {
                "status": "err",
                "error": f"qga: {qga_error}",
                "elapsed_s": round(time.time() - t0, 3),
                "transport": "qga",
            }
        if _remaining_transport_timeout() <= 0.0:
            return _transport_deadline_error("qga")

    http_timeout = _remaining_transport_timeout()
    if http_timeout <= 0.0:
        return _transport_deadline_error("http")
    session = _make_rst_session()
    try:
        r = session.post(
            f"http://{vm_ip}:{server_port}/run_python",
            headers={"Connection": "close"},
            json={"code": code},
            timeout=http_timeout,
        )
        if r.status_code != 200:
            return {
                "status": "fail",
                "code": r.status_code,
                "elapsed_s": round(time.time() - t0, 3),
            }
        out = r.json().get("output") or ""
        return _parse_output(out, "http")
    except Exception as e:
        return {
            "status": "err",
            "error": repr(e),
            "elapsed_s": round(time.time() - t0, 3),
        }
    finally:
        try:
            session.close()
        except Exception:
            pass


def quiesce_chrome_for_savevm(
    vm_ip: Optional[str],
    chromium_port: Optional[int],
    networkidle_wait_s: float = 3.0,
    idle_cb_timeout_ms: int = 1000,
) -> Optional[dict]:
    """Force Chrome's active-tab NavigationController into a fully-stable
    state before savevm, so loadvm can restore it cleanly.

    The GT-rollout mismatch investigation (2026-04-21) established that
    Chrome's ``NavigationController`` / ``FrameTreeNode`` state does NOT
    survive savevm/loadvm cleanly unless Chrome is fully quiet at savevm
    time. Main-frame navigations post-loadvm return ``net::ERR_ABORTED``
    if savevm captured Chrome mid-navigation or with any pending activity.

    This helper runs the CDP sequence verified to prevent the wedge (see
    an earlier diagnostic run):

      1. ``Page.stopLoading`` — cancels any in-flight main-frame navigation.
      2. Subscribe to ``Page.lifecycleEvent`` and wait up to
         ``networkidle_wait_s`` for ``networkIdle`` — confirms the network
         is quiet from Chrome's own lifecycle tracker.
      3. ``Runtime.evaluate`` an ``await requestIdleCallback(…)`` —
         drains the renderer's JS task queue so no scheduled callback is
         mid-flight when savevm fires.

    Safe on every page: no-op (returns None) when CDP unreachable, no
    real page tab (only chrome://, chrome-extension://, or devtools://
    tabs present), or the WebSocket fails. Returns a dict
    ``{saw_networkidle, idle_cb_done, quiesce_s}`` on success.

    Used by ``_maybe_quiesce_chrome`` in
    ``mm_agents/gta1/gt_rollout/snapshot.py``, env-gated on
    ``GT_ROLLOUT_CHROME_QUIESCE=1``.
    """
    if not vm_ip or not chromium_port:
        return None
    try:
        import json as _json
        import requests as _requests
        import websocket as _websocket  # type: ignore
    except ImportError:
        return None
    host = _resolve_cdp_host(vm_ip)
    t0 = time.time()
    try:
        r = _requests.get(f"http://{host}:{chromium_port}/json/list", timeout=0.8)
        if r.status_code != 200:
            return None
        all_pages = [p for p in r.json() if p.get("type") == "page"]
        real_pages = [
            p
            for p in all_pages
            if not (p.get("url") or "").startswith(
                ("chrome://", "chrome-extension://", "devtools://")
            )
        ]
        pages = real_pages or all_pages
        if not pages:
            return None
        ws_url = pages[0].get("webSocketDebuggerUrl")
        if not ws_url:
            return None
        ws = _websocket.create_connection(ws_url, timeout=1.5)
        try:
            # 1) Page.stopLoading
            ws.send(_json.dumps({"id": 1, "method": "Page.stopLoading"}))
            ws.settimeout(2.0)
            while True:
                m = _json.loads(ws.recv())
                if m.get("id") == 1:
                    break

            # 2) Enable lifecycle events + drain briefly looking for networkIdle.
            ws.send(_json.dumps({"id": 2, "method": "Page.enable"}))
            ws.send(
                _json.dumps(
                    {
                        "id": 3,
                        "method": "Page.setLifecycleEventsEnabled",
                        "params": {"enabled": True},
                    }
                )
            )
            ws.settimeout(0.3)
            saw_idle = False
            deadline = time.time() + float(networkidle_wait_s)
            while time.time() < deadline:
                try:
                    msg = _json.loads(ws.recv())
                except Exception:
                    continue
                if msg.get("method") == "Page.lifecycleEvent":
                    if (msg.get("params") or {}).get("name") == "networkIdle":
                        saw_idle = True
                        break

            # 3) requestIdleCallback flush — drain the renderer task queue.
            ws.send(
                _json.dumps(
                    {
                        "id": 4,
                        "method": "Runtime.evaluate",
                        "params": {
                            "expression": (
                                "new Promise(r => requestIdleCallback(r, {timeout: "
                                f"{int(idle_cb_timeout_ms)}"
                                "})).then(() => 'idle_cb_done')"
                            ),
                            "awaitPromise": True,
                            "returnByValue": True,
                        },
                    }
                )
            )
            ws.settimeout(float(idle_cb_timeout_ms) / 1000.0 + 2.0)
            idle_cb = None
            while True:
                m = _json.loads(ws.recv())
                if m.get("id") == 4:
                    idle_cb = (m.get("result") or {}).get("result", {}).get("value")
                    break
        finally:
            ws.close()
        return {
            "saw_networkidle": saw_idle,
            "idle_cb_done": idle_cb == "idle_cb_done",
            "quiesce_s": round(time.time() - t0, 3),
        }
    except Exception:
        return None


def drain_chrome_microtasks(
    vm_ip: Optional[str],
    chromium_port: Optional[int],
    rounds: int = 10,
    settle_ms: int = 100,
) -> Optional[bool]:
    """Force Chrome's active-tab JS event loop to drain pending microtasks
    + yield to macrotask queue before the caller (e.g. savevm) captures VM
    state.

    Diagnostic for the "savevm captures mid-microtask heap → loadvm resumes
    with racy scheduler" hypothesis. Runs an async IIFE that:
      - awaits ``rounds`` Promise.resolve() chains (drains microtask queue)
      - awaits a ``settle_ms`` ``setTimeout`` (yields to macrotask queue,
        lets any pending timer/fetch continuations run)

    Returns True on success, False if CDP reached but the eval errored,
    None if CDP unreachable / no pages. No-op (returns None) when active
    tab is a ``chrome://`` page.
    """
    if not vm_ip or not chromium_port:
        return None
    try:
        import json as _json
        import requests as _requests
        import websocket as _websocket  # type: ignore
    except ImportError:
        return None
    host = _resolve_cdp_host(vm_ip)
    try:
        r = _requests.get(f"http://{host}:{chromium_port}/json/list", timeout=0.8)
        if r.status_code != 200:
            return None
        pages = [p for p in r.json() if p.get("type") == "page"]
        if not pages:
            return None
        page = pages[0]
        url = (page.get("url") or "").lower()
        if url.startswith("chrome://"):
            return None
        ws_url = page.get("webSocketDebuggerUrl")
        if not ws_url:
            return None
        expr = (
            "(async () => {"
            f"for (let i = 0; i < {int(rounds)}; i++) await Promise.resolve();"
            f"await new Promise(r => setTimeout(r, {int(settle_ms)}));"
            "return 'ok';"
            "})()"
        )
        ws = _websocket.create_connection(ws_url, timeout=1.0)
        try:
            ws.send(
                _json.dumps(
                    {
                        "id": 1,
                        "method": "Runtime.evaluate",
                        "params": {
                            "expression": expr,
                            "awaitPromise": True,
                            "returnByValue": True,
                        },
                    }
                )
            )
            ws.settimeout(2.0)
            resp = _json.loads(ws.recv())
        finally:
            ws.close()
        val = (resp.get("result") or {}).get("result", {}).get("value")
        return val == "ok"
    except Exception:
        return None


def probe_chrome_timeticks(
    vm_ip: Optional[str],
    chromium_port: Optional[int],
) -> Optional[dict]:
    """Read Chrome's ``performance.now()`` + ``Date.now()`` + `performance.timeOrigin`
    via CDP ``Runtime.evaluate``. Used pre-savevm and post-loadvm to detect
    TSC/TimeTicks jumps across QEMU snapshot cycles.

    - ``performance.now()`` is derived from ``base::TimeTicks::Now()`` which on
      Linux uses ``CLOCK_MONOTONIC`` (or rdtsc via invtsc when enabled).
    - ``Date.now()`` is wall-clock (preserved by savevm).
    - ``performance.timeOrigin`` is the wall-clock timestamp of the navigation
      start — constant across the lifetime of the current page.

    If the delta (post - pre) of ``performance.now()`` differs significantly
    from the delta of ``Date.now()`` around a savevm/loadvm cycle, the guest's
    monotonic clock jumped — strong evidence of H3 (TimeTicks monotonicity
    broken across snapshots), which would mis-fire scheduled timer callbacks.

    Returns a dict with ``perf_now_ms``, ``date_now_ms``, ``time_origin_ms``,
    or None on failure.
    """
    if not vm_ip or not chromium_port:
        return None
    try:
        import json as _json
        import requests as _requests
        import websocket as _websocket  # type: ignore
    except ImportError:
        return None
    host = _resolve_cdp_host(vm_ip)
    try:
        r = _requests.get(f"http://{host}:{chromium_port}/json/list", timeout=0.8)
        if r.status_code != 200:
            return None
        pages = [p for p in r.json() if p.get("type") == "page"]
        if not pages:
            return None
        page = pages[0]
        url = (page.get("url") or "").lower()
        if url.startswith("chrome://"):
            return None
        ws_url = page.get("webSocketDebuggerUrl")
        if not ws_url:
            return None
        expr = (
            "JSON.stringify({"
            " perf_now_ms: performance.now(),"
            " date_now_ms: Date.now(),"
            " time_origin_ms: performance.timeOrigin,"
            " hr_now_iso: new Date().toISOString()"
            "})"
        )
        ws = _websocket.create_connection(ws_url, timeout=1.0)
        try:
            ws.send(
                _json.dumps(
                    {
                        "id": 1,
                        "method": "Runtime.evaluate",
                        "params": {"expression": expr, "returnByValue": True},
                    }
                )
            )
            ws.settimeout(2.0)
            resp = _json.loads(ws.recv())
        finally:
            ws.close()
        val = (resp.get("result") or {}).get("result", {}).get("value")
        if isinstance(val, str):
            return _json.loads(val)
        return None
    except Exception:
        return None
