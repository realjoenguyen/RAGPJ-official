"""Other routes: /api/clear-cache (merged), /api/vllm-engine-stats"""

from __future__ import annotations

import glob as _glob
import json
import os
import re as _re
import shlex as _shlex
import socket as _socket
import subprocess as _subprocess
import threading as _threading
import time as _time

from flask import Response, jsonify, render_template, request, url_for

from state import (
    TASK_STATUS_CACHE,
    RUN_BRIEF_CACHE,
    RUN_TIME_CACHE,
    RUN_TIME_AGGREGATE_CACHE,
    TRAJ_SUMMARY_CACHE,
    CURRENTLY_RUNNING_CACHE,
    RESULTS_BASE_PATH,
    active_benchmark,
    benchmark_base,
)
from run_utils import (
    _clear_run_overview_caches,
    normalize_run_id,
)
from model_args import (
    PROMPT_COMPONENT_LABELS,
    PROMPT_COMPONENT_ORDER,
    get_default_config,
)
from prompt_rendering import build_run_prompt_view
from host_utils import _normalize_host_label


def _get_vllm_config_dir() -> str:
    """Return the repo-root .vllm_server_configs directory."""
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        ".vllm_server_configs",
    )


# A live vLLM writes an engine stats line every ~10s; a log whose last write
# was more than this ago is stale (server died, tunnel moved, run finished).
_VLLM_LOG_FRESHNESS_S = 300.0


def _log_is_fresh(path: str, max_age_s: float = _VLLM_LOG_FRESHNESS_S) -> bool:
    """Return True iff the file was modified within max_age_s seconds."""
    try:
        return (_time.time() - os.path.getmtime(path)) < max_age_s
    except OSError:
        return False


def _log_has_engine_stats(path: str, probe_bytes: int = 200 * 1024) -> bool:
    """Best-effort check for recent vLLM engine stats in a log file.

    Requires both (a) stats lines present in the tail and (b) the file was
    modified recently. The mtime gate prevents stale logs (e.g. from a
    previous run on a tunnel host where vLLM has since moved) from masking
    the current server's live log during fallback.
    """
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, sz - probe_bytes))
            tail = f.read()
        has_stats = (
            b"Avg prompt throughput:" in tail or b"Avg generation throughput:" in tail
        )
        return has_stats and _log_is_fresh(path)
    except Exception:
        return False


def _find_vllm_service_log(config_dir: str, service: str, host: str = "") -> str | None:
    """Locate the LIVE log for a vLLM service when port-based lookup fails.

    Used as a last resort when the requested port matches no log on disk. This
    happens when the run reaches vLLM through an SSH tunnel whose local port
    differs from the server's real port (e.g. vllm_planner_base_url=localhost:8003
    but the policy server logs to {host}_8002.log). The tunnel port matches no
    file, so we match the "service" field inside the config JSONs instead.

    Only logs that are both fresh (mtime within _VLLM_LOG_FRESHNESS_S) and carry
    engine stats qualify, so dead/stale servers are never picked.

    Resolution is deliberately conservative to avoid showing the WRONG server's
    stats on a shared cluster where several runs each have their own live server:
      - If the requested host has a live log for this service, use it (newest).
      - Else, only when exactly one live server exists cluster-wide (unambiguous)
        do we use it; with multiple live servers on other hosts we return None
        rather than guess.
    """
    live = []  # (hostname, mtime, log_path)
    for cfg_path in _glob.glob(os.path.join(config_dir, "*.json")):
        try:
            with open(cfg_path) as f:
                cfg = json.load(f)
        except Exception:
            continue
        if cfg.get("service") != service:
            continue
        lf = cfg.get("log_file") or (
            cfg_path[:-5] + ".log" if cfg_path.endswith(".json") else ""
        )
        if not lf or not os.path.isfile(lf) or not _log_has_engine_stats(lf):
            continue
        live.append((cfg.get("hostname", ""), os.path.getmtime(lf), lf))
    if not live:
        return None
    if host:
        host_logs = [c for c in live if c[0] == host]
        if host_logs:
            host_logs.sort(key=lambda c: c[1], reverse=True)
            return host_logs[0][2]
        # Requested host has no live log: trust only an unambiguous single server.
        if len(live) == 1:
            return live[0][2]
        return None
    live.sort(key=lambda c: c[1], reverse=True)
    return live[0][2]


def _find_vllm_engine_log(port: str, host: str = "", service: str = "") -> str | None:
    """Locate the most relevant vLLM log file for a given port/host/service."""
    config_dir = _get_vllm_config_dir()
    log_file = None

    # 1. Direct NFS log: .vllm_server_configs/{host}_{port}.log
    #    When host is given, try exact match first (only if it has stats).
    if host:
        exact = os.path.join(config_dir, f"{host}_{port}.log")
        if (
            os.path.isfile(exact)
            and os.path.getsize(exact) > 0
            and _log_has_engine_stats(exact)
        ):
            log_file = exact

    # Fallback: any host's log with engine stats (most recently modified).
    # Only fall back when no specific host was requested, or when the
    # requested host's log exists but has no engine stats (SSH tunnel case:
    # e.g. gpub-4 tunnels to gpuh-4, so the actual log lives under gpuh-4).
    # Do NOT fall back to a different host when the requested host simply
    # has no log file at all -- that would show the wrong server's stats.
    exact_exists = host and os.path.isfile(
        os.path.join(config_dir, f"{host}_{port}.log")
    )
    if not log_file and (not host or exact_exists):
        for candidate in sorted(
            _glob.glob(os.path.join(config_dir, f"*_{port}.log")),
            key=lambda p: os.path.getmtime(p),
            reverse=True,
        ):
            if (
                os.path.isfile(candidate)
                and os.path.getsize(candidate) > 0
                and _log_has_engine_stats(candidate)
            ):
                log_file = candidate
                break

    # 2. Fallback: read log_file path from NFS JSON config
    if not log_file:
        cfg_pattern = f"{host}_{port}.json" if host else f"*_{port}.json"
        for cfg_path in _glob.glob(os.path.join(config_dir, cfg_pattern)):
            try:
                with open(cfg_path) as f:
                    cfg = json.load(f)
                lf = cfg.get("log_file", "")
                if lf and os.path.isfile(lf) and _log_has_engine_stats(lf):
                    log_file = lf
                    break
            except Exception:
                pass
        # If host-specific config not found, try any host
        if not log_file and host:
            for cfg_path in _glob.glob(os.path.join(config_dir, f"*_{port}.json")):
                try:
                    with open(cfg_path) as f:
                        cfg = json.load(f)
                    lf = cfg.get("log_file", "")
                    if lf and os.path.isfile(lf) and _log_has_engine_stats(lf):
                        log_file = lf
                        break
                except Exception:
                    pass

    # 3. Fallback: local /tmp
    if not log_file:
        for candidate in _glob.glob(f"/tmp/osworld_vllm_*_{port}.log"):
            if os.path.isfile(candidate) and _log_has_engine_stats(candidate):
                log_file = candidate
                break

    # 4. Service fallback: the requested port matched nothing on disk — most
    #    commonly because the run reaches vLLM through an SSH tunnel whose local
    #    port differs from the server's real port. Resolve by service instead so
    #    the policy/grounding/judge panel still finds the live server's stats.
    if not log_file and service:
        log_file = _find_vllm_service_log(config_dir, service, host)

    return log_file


_SSH_TAIL_TTL_S = 10.0
_ssh_tail_cache: dict[tuple[str, str, str], tuple[float, str | None]] = {}
_ssh_tail_locks: dict[tuple[str, str, str], _threading.Lock] = {}


def _ssh_tail_vllm_log(server: str, host: str, port: str) -> str | None:
    """Tail {host}_{port}.log on the run's server when the monitor runs elsewhere.

    The run's server keeps vLLM logs in its own repo checkout, at the same
    home-relative path as this one (e.g. RAGPJ/src/.vllm_server_configs).
    Returns None when the server is this host, the log is stale, or ssh fails.
    A result is reused for _SSH_TAIL_TTL_S: one run click polls each service
    several times at once, and each poll was a blocking ssh. A per-key lock
    makes those concurrent polls share one ssh.
    """
    key = (server, host, port)
    # Keys come from query params: bound the cached tails (up to 200KB each).
    # Locks stay, so a held lock is never replaced; each is a few bytes.
    if len(_ssh_tail_cache) > 256:
        _ssh_tail_cache.clear()
    with _ssh_tail_locks.setdefault(key, _threading.Lock()):
        hit = _ssh_tail_cache.get(key)
        if hit and _time.monotonic() - hit[0] < _SSH_TAIL_TTL_S:
            return hit[1]
        out = _ssh_tail_vllm_log_uncached(server, host, port)
        _ssh_tail_cache[key] = (_time.monotonic(), out)
        return out


def _ssh_tail_vllm_log_uncached(server: str, host: str, port: str) -> str | None:
    local = (_normalize_host_label(_socket.gethostname()) or "").lower()
    if not server or server.lower() in {"local", "localhost", local}:
        return None
    # Leading alnum keeps server from parsing as an ssh option (-oProxyCommand=).
    if not _re.fullmatch(r"[A-Za-z0-9][\w.-]*", server):
        return None
    if not _re.fullmatch(r"[\w.-]+", host) or not port.isdigit():
        return None
    rel_dir = os.path.relpath(_get_vllm_config_dir(), os.path.expanduser("~"))
    log = _shlex.quote(f"{rel_dir}/{host}_{port}.log")
    # Same freshness gate as local logs: a stale log means a dead server.
    cmd = (
        f"test $(( $(date +%s) - $(stat -c %Y {log}) )) -lt "
        f"{int(_VLLM_LOG_FRESHNESS_S)} && tail -c {200 * 1024} {log}"
    )
    try:
        result = _subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "--", server, cmd],
            stdin=_subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except Exception:
        return None
    return result.stdout if result.returncode == 0 else None


def register_other_routes(app):
    """Register miscellaneous route handlers on the app."""

    @app.route("/api/clear-cache", methods=["POST", "GET"])
    def clear_cache():
        """Flush all in-memory caches so the monitor picks up fresh data.

        When called with POST, also clears the per-configuration task status
        cache (using action_space / observation_type / model_name query params).
        GET always clears the global caches only.
        """
        # --- Global caches (always cleared) ---
        RUN_BRIEF_CACHE.clear()
        RUN_TIME_CACHE.clear()
        RUN_TIME_AGGREGATE_CACHE.clear()
        CURRENTLY_RUNNING_CACHE.clear()
        TRAJ_SUMMARY_CACHE.clear()
        _ssh_tail_cache.clear()

        messages = ["All global caches cleared"]

        # --- Per-configuration task status cache (POST only) ---
        if request.method == "POST":
            default_config = get_default_config()
            action_space = request.args.get(
                "action_space", default_config["action_space"]
            )
            observation_type = request.args.get(
                "observation_type", default_config["observation_type"]
            )
            model_name = request.args.get("model_name", default_config["model_name"])

            results_path = os.path.join(
                RESULTS_BASE_PATH, action_space, observation_type, model_name
            )

            if results_path in TASK_STATUS_CACHE:
                TASK_STATUS_CACHE[results_path].clear()
                messages.append(
                    f"Task status cache cleared for: {action_space}/{observation_type}/{model_name}"
                )
            else:
                messages.append(
                    f"No task status cache found for: {action_space}/{observation_type}/{model_name}"
                )
            _clear_run_overview_caches(action_space, observation_type, model_name)

        return jsonify({"status": "ok", "message": "; ".join(messages)})

    @app.route("/api/vllm-engine-stats")
    def api_vllm_engine_stats():
        """Return the most recent vLLM engine stats lines from the policy log.

        Reads the vLLM policy server log (from /tmp or NFS config) and returns
        the last N lines matching the engine throughput pattern, e.g.:
          Engine 000: Avg prompt throughput: ... Running: 31 reqs, Waiting: 8 reqs, ...
        """
        n = min(int(request.args.get("n", 3)), 10)
        port = request.args.get("port", "8002")
        # Optional host filter: when provided, prefer the log file from that
        # specific host so different runs on different servers show their own
        # vLLM stats instead of whichever log was modified most recently.
        host = request.args.get("host", "").strip()
        # Optional service ("policy"/"grounding"/"judge"): used as a last-resort
        # fallback when the port matches no log on disk (SSH tunnel port remap).
        service = request.args.get("service", "").strip()

        # Optional ssh alias of the run's server: when this monitor has no local
        # log (it runs on another machine), tail the log there over ssh.
        server = _normalize_host_label(request.args.get("server", "")) or ""

        log_file = _find_vllm_engine_log(port, host, service)
        remote_tail = None
        if not log_file and server and host:
            remote_tail = _ssh_tail_vllm_log(server, host, port)
            if remote_tail is not None:
                log_file = f"{server}:{host}_{port}.log"
        if not log_file:
            return jsonify({"lines": [], "log_file": None})

        # Optional: only show stats newer than this timestamp (ISO or epoch).
        # Used to filter out stale stats from before a resumed run.
        since_str = request.args.get("since", "").strip()
        since_ts = None
        if since_str:
            try:
                since_ts = float(since_str)
            except ValueError:
                try:
                    from datetime import datetime as _dt

                    since_ts = _dt.fromisoformat(
                        since_str.replace("Z", "+00:00")
                    ).timestamp()
                except Exception:
                    pass

        # Read last ~200KB and extract engine stat lines
        engine_lines = []
        try:
            if remote_tail is not None:
                tail = remote_tail
            else:
                fsize = os.path.getsize(log_file)
                read_bytes = min(fsize, 200 * 1024)
                with open(log_file, "rb") as f:
                    f.seek(max(0, fsize - read_bytes))
                    tail = f.read().decode("utf-8", errors="replace")
            for line in tail.splitlines():
                if (
                    "Avg prompt throughput:" in line
                    or "Avg generation throughput:" in line
                ):
                    # Filter by timestamp if since is set.
                    # Log lines look like: (APIServer pid=...) INFO 03-28 12:17:01 [...]
                    if since_ts:
                        ts_match = _re.search(
                            r"(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})", line
                        )
                        if ts_match:
                            from datetime import datetime as _dt

                            now = _dt.now()
                            try:
                                line_dt = now.replace(
                                    month=int(ts_match.group(1)),
                                    day=int(ts_match.group(2)),
                                    hour=int(ts_match.group(3)),
                                    minute=int(ts_match.group(4)),
                                    second=int(ts_match.group(5)),
                                    microsecond=0,
                                )
                                if line_dt.timestamp() < since_ts:
                                    continue
                            except (ValueError, OverflowError):
                                pass
                    engine_lines.append(line.strip())
        except Exception as e:
            return jsonify({"lines": [], "log_file": log_file, "error": str(e)})

        return jsonify(
            {
                "lines": engine_lines[-n:],
                "log_file": log_file,
            }
        )

    @app.route("/api/autoscaler-history")
    def api_autoscaler_history():
        """Return the autoscaler scale-up/scale-down event history for a run."""
        action_space = request.args.get("action_space", "")
        observation_type = request.args.get("observation_type", "")
        model_name = request.args.get("model_name", "")
        run_id = request.args.get("run_id", "")
        if not all([action_space, observation_type, model_name, run_id]):
            return jsonify({"events": []})
        history_path = os.path.join(
            RESULTS_BASE_PATH,
            action_space,
            observation_type,
            model_name,
            run_id,
            "autoscaler_history.jsonl",
        )
        if not os.path.isfile(history_path):
            return jsonify({"events": []})
        events = []
        try:
            with open(history_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        events.append(json.loads(line))
        except Exception:
            pass
        return jsonify({"events": events})

    @app.route("/api/vllm-saved-stats")
    def api_vllm_saved_stats():
        """Return saved vLLM engine stats snapshot for a completed run.

        Reads ``vllm_stats.json`` from the run directory (written by the
        orchestrator at run end) and returns the per-service summaries.
        """
        action_space = request.args.get("action_space", "")
        observation_type = request.args.get("observation_type", "")
        model_name = request.args.get("model_name", "")
        run_id = request.args.get("run_id", "")
        if not all([action_space, observation_type, model_name, run_id]):
            return jsonify({})
        stats_path = os.path.join(
            RESULTS_BASE_PATH,
            action_space,
            observation_type,
            model_name,
            run_id,
            "vllm_stats.json",
        )
        if not os.path.isfile(stats_path):
            return jsonify({})
        try:
            with open(stats_path, "r", encoding="utf-8") as f:
                return jsonify(json.load(f))
        except Exception:
            return jsonify({})

    def _find_worker0_prompt_log(run_id: str):
        """Locate the worker 0 prompt log file for a run. Returns path or None."""
        _project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        log_dir = os.path.join(_project_root, "logs")
        candidates = [
            os.path.join(log_dir, f"normal-{run_id}_worker0_prompts.log"),
        ]
        candidates.extend(
            sorted(_glob.glob(os.path.join(log_dir, f"*{run_id}*worker0*prompts*")))
        )
        for path in candidates:
            if os.path.isfile(path):
                return path
        return None

    def _parse_prompt_sections(content: str):
        """Parse prompt log into sections keyed by component name.

        Each section starts with a line of '=' (60+) followed by a header like
        'POLICY (step 3)' or 'RWOM_ROLLOUT'.  Returns dict of
        {component: [{header, body}, ...]}.
        """
        import re

        sections: dict = {}
        # Split on the separator pattern
        parts = re.split(r"\n={50,}\n", content)
        # parts[0] is anything before the first separator (usually empty)
        # Then pairs: header, body, header, body, ...
        i = 1  # skip preamble
        while i < len(parts) - 1:
            header_block = parts[i].strip()
            body = parts[i + 1] if i + 1 < len(parts) else ""
            # Extract component name from header like "POLICY (step 3)"
            match = re.match(r"^(\w+)", header_block)
            component = match.group(1).lower() if match else "unknown"
            sections.setdefault(component, [])
            sections[component].append(
                {
                    "header": header_block,
                    "body": body.strip(),
                }
            )
            i += 2
        return sections

    def _render_worker_prompt_html(
        *,
        content: str,
        path: str,
        component: str,
        section_count: int,
        run_id: str,
        action_space: str,
        observation_type: str,
        model_name: str,
    ):
        dataset = active_benchmark()
        normalized_run_id = normalize_run_id(run_id) or run_id
        run_result_dir = (
            os.path.join(
                benchmark_base(RESULTS_BASE_PATH, dataset),
                action_space,
                observation_type,
                model_name,
                normalized_run_id,
            )
            if action_space and observation_type and model_name and run_id
            else None
        )
        prompt_view = build_run_prompt_view(
            content,
            run_result_dir,
            component=component,
        )
        return render_template(
            "worker_prompt_log.html",
            run_id=run_id,
            action_space=action_space,
            observation_type=observation_type,
            model_name=model_name,
            dataset=dataset,
            component=component,
            component_label=PROMPT_COMPONENT_LABELS.get(component, component),
            prompt_bundle={
                "path": os.path.basename(path),
                "section_count": section_count,
                "content_size": len(content),
            },
            prompt_view=prompt_view,
            raw_url=url_for(
                "api_worker_prompt_log",
                run_id=run_id,
                action_space=action_space,
                observation_type=observation_type,
                model_name=model_name,
                dataset=dataset,
                component=component,
                raw=1,
            ),
        )

    @app.route("/api/worker-prompt-log")
    def api_worker_prompt_log():
        """Return the worker 0 prompt log content for a run.

        Query params:
          run_id: required
          component: optional - filter to a specific component (policy/judge/grounding/rwom_rollout/rwom_judge)
          raw: if set, return plain text
        """
        run_id = request.args.get("run_id", "")
        raw = request.args.get("raw", "")
        component = request.args.get("component", "")
        default_config = get_default_config()
        action_space = request.args.get("action_space", default_config["action_space"])
        observation_type = request.args.get(
            "observation_type", default_config["observation_type"]
        )
        model_name = request.args.get("model_name", default_config["model_name"])
        if not run_id:
            return jsonify({"error": "run_id required", "content": ""})

        path = _find_worker0_prompt_log(run_id)
        if not path:
            tried = [f"normal-{run_id}_worker0_prompts.log"]
            return jsonify(
                {"error": "Prompt log not found", "content": "", "tried": tried}
            )

        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()

            if component:
                # Return only the requested component's sections
                sections = _parse_prompt_sections(content)
                comp_sections = sections.get(component, [])
                if not comp_sections:
                    return jsonify(
                        {
                            "error": f"No '{component}' sections found",
                            "content": "",
                            "available": sorted(sections.keys()),
                        }
                    )
                # Reassemble the component's content
                comp_content = ""
                for s in comp_sections:
                    comp_content += (
                        f"\n{'=' * 60}\n{s['header']}\n{'=' * 60}\n{s['body']}\n"
                    )
                if raw:
                    return Response(
                        comp_content, content_type="text/plain; charset=utf-8"
                    )
                return _render_worker_prompt_html(
                    content=content,
                    path=path,
                    component=component,
                    section_count=len(comp_sections),
                    run_id=run_id,
                    action_space=action_space,
                    observation_type=observation_type,
                    model_name=model_name,
                )
            else:
                # No component filter: return full content (legacy behavior)
                if raw:
                    return Response(content, content_type="text/plain; charset=utf-8")
                return jsonify(
                    {
                        "content": content,
                        "path": os.path.basename(path),
                        "size": len(content),
                    }
                )
        except Exception as e:
            return jsonify({"error": str(e), "content": ""})

    @app.route("/api/worker-prompt-components")
    def api_worker_prompt_components():
        """Return the list of components found in the worker 0 prompt log."""
        run_id = request.args.get("run_id", "")
        if not run_id:
            return jsonify({"error": "run_id required", "components": []})
        path = _find_worker0_prompt_log(run_id)
        if not path:
            return jsonify({"error": "Prompt log not found", "components": []})
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            sections = _parse_prompt_sections(content)
            # Return components with their section counts
            components = []
            seen = set()
            for comp in PROMPT_COMPONENT_ORDER:
                if comp in sections:
                    components.append(
                        {
                            "name": comp,
                            "count": len(sections[comp]),
                            "label": PROMPT_COMPONENT_LABELS.get(comp, comp),
                        }
                    )
                    seen.add(comp)
            for comp in sorted(sections.keys()):
                if comp not in seen:
                    components.append(
                        {
                            "name": comp,
                            "count": len(sections[comp]),
                            "label": PROMPT_COMPONENT_LABELS.get(comp, comp),
                        }
                    )
            return jsonify({"components": components, "path": os.path.basename(path)})
        except Exception as e:
            return jsonify({"error": str(e), "components": []})
