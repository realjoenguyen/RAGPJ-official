"""Utilities for querying and capturing vLLM server information."""

from __future__ import annotations

import glob as _glob_mod
import json
import logging
import os
import re
import subprocess
import time

logger = logging.getLogger(__name__)


def _get_vllm_config_dir() -> str:
    """Return the repo-root .vllm_server_configs directory."""
    return os.path.join(
        os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        ),
        ".vllm_server_configs",
    )


def _query_vllm_model_api(clean_url: str) -> str | None:
    """Query /v1/models and /version endpoints. Returns summary like 'Model (max_model_len=X, vllm=Y)'."""
    import urllib.request

    try:
        with urllib.request.urlopen(f"{clean_url}/v1/models", timeout=5) as resp:
            data = json.loads(resp.read())
        if not data.get("data"):
            return None
        m = data["data"][0]
        parts = [m.get("id", "unknown")]
        max_len = m.get("max_model_len", "")
        if max_len:
            parts.append(f"max_model_len={max_len}")
        try:
            with urllib.request.urlopen(f"{clean_url}/version", timeout=3) as vresp:
                ver = json.loads(vresp.read()).get("version", "")
                if ver:
                    parts.append(f"vllm={ver}")
        except Exception:
            pass
        return (
            parts[0] + " (" + ", ".join(parts[1:]) + ")" if len(parts) > 1 else parts[0]
        )
    except Exception:
        return None


def _get_local_vllm_cmdline(port: str) -> str | None:
    """Try to read vLLM process cmdline from PID file or ps."""
    for pid_file in _glob_mod.glob(f"/tmp/osworld_vllm_*_{port}.pid"):
        try:
            pid = open(pid_file).read().strip()
            if not pid or not pid.isdigit():
                continue
            cmdline_path = f"/proc/{pid}/cmdline"
            if os.path.exists(cmdline_path):
                raw = open(cmdline_path, "rb").read()
                return (
                    raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
                )
        except Exception:
            continue
    try:
        ps_out = subprocess.check_output(
            ["ps", "-eo", "pid,args"], text=True, timeout=5
        )
        for line in ps_out.splitlines():
            line = line.strip()
            if (
                "vllm serve" in line
                and "grep" not in line
                and re.search(rf"--port\s+{port}\b", line)
            ):
                parts = line.split(None, 1)
                if len(parts) >= 2:
                    return parts[1]
    except Exception:
        pass
    return None


def _get_vllm_launch_cmd(port: str) -> str | None:
    """Read launch command from .args file written by GTA1_server_*.sh."""
    for args_file in _glob_mod.glob(f"/tmp/osworld_vllm_*_{port}.args"):
        try:
            cmd = open(args_file).read().strip()
            if cmd:
                return cmd
        except Exception:
            continue
    return None


def query_vllm_info(base_url: str) -> str | None:
    """Query a vLLM server and return a summary string.

    Tries (in order): local cmdline, API model info + launch cmd fallback.
    """
    clean_url = base_url.rstrip("/")
    if clean_url.endswith("/v1"):
        clean_url = clean_url[:-3]

    port_match = re.search(r":(\d+)", base_url)
    port = port_match.group(1) if port_match else None

    # Prefer local cmdline (most detailed)
    if port:
        cmdline = _get_local_vllm_cmdline(port)
        if cmdline:
            return cmdline

    # Fall back to API query
    model_info = _query_vllm_model_api(clean_url)

    # Append launch cmd from .args file if available
    if port:
        launch_cmd = _get_vllm_launch_cmd(port)
        if launch_cmd:
            if model_info:
                model_info += f"\n    launch cmd: {launch_cmd}"
            else:
                model_info = launch_cmd

    return model_info


def _parse_local_forward_remote_port(spec: str, local_port: str) -> str:
    """Return the remote port of an ssh ``-L`` spec when its local port matches.

    Spec forms: ``[bind:]lport:rhost:rport``. Returns '' on no-match/parse fail.
    """
    fields = spec.split(":")
    if len(fields) == 3:
        lport, _rhost, rport = fields
    elif len(fields) == 4:
        _bind, lport, _rhost, rport = fields
    else:
        return ""
    if lport != str(local_port) or not rport.isdigit():
        return ""
    return rport


def _detect_ssh_tunnel_target(port: str) -> tuple[str, str]:
    """Return ``(host, remote_port)`` for an SSH tunnel binding local ``port``.

    Parses the ``-L [bind:]port:rhost:rport <ssh_host>`` of the tunnel process so
    callers can find the real vLLM config even when the tunnel's local port
    differs from the server's port (``-L 8003:localhost:8002 gpuh-4`` ->
    ``("gpuh-4", "8002")``). ``remote_port`` is '' when it can't be parsed (e.g.
    the tunnel maps the same local and remote port).
    """
    try:
        result = subprocess.run(
            ["pgrep", "-af", f"ssh.*-L.*{port}:"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return "", ""
    for line in result.stdout.strip().splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        remote = parts[-1].split(".")[0]
        if not remote or remote.startswith("-"):
            continue
        remote_port = ""
        for i, tok in enumerate(parts):
            spec = ""
            if tok == "-L" and i + 1 < len(parts):
                spec = parts[i + 1]
            elif tok.startswith("-L") and len(tok) > 2:
                spec = tok[2:]
            if spec:
                rp = _parse_local_forward_remote_port(spec, port)
                if rp:
                    remote_port = rp
                    break
        return remote, remote_port
    return "", ""


def _detect_ssh_tunnel_host(port: str) -> str:
    """If an SSH tunnel exists for this port, return the remote host."""
    return _detect_ssh_tunnel_target(port)[0]


def _resolve_service_host_port(
    configs: dict, default_host: str, service: str, url: str
) -> tuple[str, str]:
    """Resolve ``(host, port)`` for a captured service, honoring tunnel remaps.

    The URL port may be an SSH-tunnel local port that differs from the server's
    real port; the captured config (keyed by the URL port) carries the real
    hostname and port. Falls back to the URL port / default host when no config
    was captured.
    """
    url_port = _extract_port(url)
    cfg = (configs or {}).get(f"{service} (port {url_port})", {}) or {}
    host = cfg.get("hostname") or default_host
    port = str(cfg.get("port") or url_port)
    return host, port


def read_vllm_nfs_config(port: str, current_server: str = "") -> dict | None:
    """Read the full vLLM config JSON from the persistent NFS directory.

    The GTA1_server_*.sh scripts save resolved vLLM launch parameters to
    .vllm_server_configs/{hostname}_{port}.json on NFS.  This is the most
    reliable source because it persists across process restarts and is
    accessible from any node.

    Args:
        port: The port number to look up.
        current_server: Optional hostname hint (e.g. from args.current_server).
            When the run uses SSH tunnels (localhost:8000), the local hostname
            won't match the vLLM host; this hint lets us try that host too.
    """
    import socket

    config_dir = _get_vllm_config_dir()
    hostname = socket.gethostname().split(".")[0]

    # If there's an SSH tunnel, the remote host is the real vLLM server —
    # try its config first (the local hostname's config is likely stale).
    tunnel_host, tunnel_remote_port = _detect_ssh_tunnel_target(port)

    # (host, port) candidates, most-specific first. A port-remapping tunnel
    # (-L 8003:localhost:8002) names its config file with the REMOTE port, so
    # try {tunnel_host}_{remote_port}.json before the local tunnel port.
    candidates: list[tuple[str, str]] = []
    if tunnel_host and tunnel_remote_port and tunnel_remote_port != str(port):
        candidates.append((tunnel_host, tunnel_remote_port))
    for host_candidate in [tunnel_host, hostname, current_server]:
        if host_candidate:
            candidates.append((host_candidate, str(port)))

    for host_candidate, port_candidate in dict.fromkeys(candidates):
        config_path = os.path.join(
            config_dir, f"{host_candidate}_{port_candidate}.json"
        )
        if os.path.isfile(config_path):
            try:
                with open(config_path) as f:
                    return json.load(f)
            except Exception:
                pass
    # Fallback: try any host's config for this port.
    # Pick the most recently modified to prefer the server that was started last.
    for cfg_file in sorted(
        _glob_mod.glob(os.path.join(config_dir, f"*_{port}.json")),
        key=lambda p: os.path.getmtime(p),
        reverse=True,
    ):
        try:
            with open(cfg_file) as f:
                return json.load(f)
        except Exception:
            continue
    return None


def _extract_port(url: str) -> str:
    """Extract port number from a URL string, returning '?' if not found."""
    m = re.search(r":(\d+)", url)
    return m.group(1) if m else "?"


def _get_vllm_urls(run_args) -> list[tuple[str, str]]:
    """Return list of (service_name, url) pairs for all configured vLLM services."""
    urls: list[tuple[str, str]] = []
    planner_url = getattr(run_args, "vllm_planner_base_url", None) or ""
    if planner_url:
        urls.append(("policy", planner_url))
    grounding_url = os.environ.get("GTA1_SERVICE_URL", "http://localhost:8001/v1")
    if grounding_url:
        urls.append(("grounding", grounding_url))
    judge_url = getattr(run_args, "vllm_judge_base_url", None) or ""
    if judge_url:
        urls.append(("judge", judge_url))
    return urls


def capture_vllm_commands_for_run(run_args) -> dict:
    """Capture vLLM server info for the policy and grounding servers used by this run.

    Queries each vLLM server's /v1/models API (works even when servers are remote
    behind SSH tunnels). Falls back to local process cmdline when available.

    Returns a dict like:
      {"policy (port 8002)": "Qwen/Qwen3-VL-8B-Instruct (max_model_len=26000, vllm=0.18.0)",
       "grounding (port 8001)": "inclusionAI/UI-Venus-1.5-8B (max_model_len=5000, vllm=0.18.0)"}
    """
    result: dict[str, str] = {}
    for service_name, url in _get_vllm_urls(run_args):
        port = _extract_port(url)
        info = query_vllm_info(url)
        if info:
            result[f"{service_name} (port {port})"] = info
    return result


def _find_vllm_log_file(config_dir, host, port):
    """Find the most recent vLLM log file for a given service port."""
    if host:
        exact = os.path.join(config_dir, f"{host}_{port}.log")
        if os.path.isfile(exact) and os.path.getsize(exact) > 0:
            return exact
    for candidate in sorted(
        _glob_mod.glob(os.path.join(config_dir, f"*_{port}.log")),
        key=lambda p: os.path.getmtime(p),
        reverse=True,
    ):
        if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
            return candidate
    return None


def _read_last_stat_lines(log_file, count=3):
    """Read the last N engine stat lines from a vLLM log file."""
    try:
        fsize = os.path.getsize(log_file)
        read_bytes = min(fsize, 300 * 1024)
        with open(log_file, "rb") as f:
            f.seek(max(0, fsize - read_bytes))
            tail = f.read().decode("utf-8", errors="replace")
        return [
            line.strip()
            for line in tail.splitlines()
            if "Avg prompt throughput:" in line or "Avg generation throughput:" in line
        ][-count:]
    except Exception:
        return []


def _average_stat_lines(stat_lines):
    """Parse and average metrics from vLLM engine stat lines."""
    sums = {"running": 0, "waiting": 0}
    pct_sums = {"kv": (0.0, 0), "prefix": (0.0, 0), "mm": (0.0, 0)}
    patterns = {
        "running": r"Running:\s*(\d+)",
        "waiting": r"Waiting:\s*(\d+)",
        "kv": r"GPU KV cache usage:\s*([\d.]+)%",
        "prefix": r"Prefix cache hit rate:\s*([\d.]+)%",
        "mm": r"MM cache hit rate:\s*([\d.]+)%",
    }
    for line in stat_lines:
        for key, pattern in patterns.items():
            m = re.search(pattern, line)
            if not m:
                continue
            if key in sums:
                sums[key] += int(m.group(1))
            else:
                total, cnt = pct_sums[key]
                pct_sums[key] = (total + float(m.group(1)), cnt + 1)

    n = len(stat_lines)
    summary = {
        "avg_running": round(sums["running"] / n, 1),
        "avg_waiting": round(sums["waiting"] / n, 1),
        "lines": stat_lines,
    }
    pct_names = {
        "kv": "avg_kv_cache_pct",
        "prefix": "avg_prefix_hit_pct",
        "mm": "avg_mm_hit_pct",
    }
    for key, name in pct_names.items():
        total, cnt = pct_sums[key]
        if cnt:
            summary[name] = round(total / cnt, 1)
    return summary


_METRIC_GAUGES = ("num_requests_running", "num_requests_waiting")
_METRIC_COUNTERS = (
    "request_success_total",
    "prompt_tokens_total",
    "generation_tokens_total",
    "e2e_request_latency_seconds_sum",
    "request_queue_time_seconds_sum",
)
# Previous counter totals per metrics URL, for per-interval deltas.
_metrics_prev: dict[str, tuple[float, dict[str, float]]] = {}


def _parse_vllm_metrics(text: str) -> dict[str, float]:
    """Sum Prometheus samples over labels (DP engines, API servers).

    KV cache usage is a fraction per engine, so it keeps the max instead.
    """
    totals: dict[str, float] = {}
    for line in text.splitlines():
        if not line.startswith("vllm:"):
            continue
        name_labels, _, value = line.rpartition(" ")
        name = name_labels.split("{", 1)[0][len("vllm:"):]
        try:
            v = float(value)
        except ValueError:
            continue
        if name in ("kv_cache_usage_perc", "gpu_cache_usage_perc"):
            totals["kv_cache_usage"] = max(totals.get("kv_cache_usage", 0.0), v)
        elif name in _METRIC_GAUGES or name in _METRIC_COUNTERS:
            totals[name] = totals.get(name, 0.0) + v
    return totals


def _metrics_url(url: str) -> str:
    """``http://host:port/v1`` -> ``http://host:port/metrics``."""
    return re.sub(r"/v1/?$", "", url.rstrip("/")) + "/metrics"


def _scrape_vllm_metrics(metrics_url: str) -> dict[str, float] | None:
    """Fetch ``/metrics``, bypassing HTTP proxies: a cluster proxy answers
    403, while the SSH tunnel serves it directly."""
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(metrics_url, timeout=5) as resp:
            return _parse_vllm_metrics(resp.read().decode())
    except Exception:
        return None


def append_vllm_stats_log(run_args, run_dir: str) -> None:
    """Append per-interval vLLM load to ``run_dir/vllm_stats_log.jsonl``.

    Called every autoscaler cycle (30 s). Scrapes each service's ``/metrics``,
    which works for remote servers and for DP servers with several API
    servers (those print no "Avg prompt throughput" log line). Each row has
    the running/waiting gauges, max KV cache usage, and counter deltas since
    the previous row. ``busy_requests`` is the average number of requests in
    flight over the interval (e2e latency seconds per wall second).
    """
    now = time.time()
    entry: dict = {"ts": now}
    rows: dict[str, dict] = {}  # per metrics URL: policy and judge may share one
    for service, url in _get_vllm_urls(run_args):
        metrics_url = _metrics_url(url)
        if metrics_url not in rows:
            cur = _scrape_vllm_metrics(metrics_url)
            if cur is None:
                continue
            row = {k: cur[k] for k in (*_METRIC_GAUGES, "kv_cache_usage") if k in cur}
            prev = _metrics_prev.get(metrics_url)
            _metrics_prev[metrics_url] = (now, cur)
            if prev and now > prev[0]:
                dt = now - prev[0]
                delta = {k: cur.get(k, 0.0) - prev[1].get(k, 0.0) for k in _METRIC_COUNTERS}
                if all(v >= 0 for v in delta.values()):  # negative: server restarted
                    row.update({"interval_s": round(dt, 1), **delta})
                    row["busy_requests"] = round(
                        delta["e2e_request_latency_seconds_sum"] / dt, 3
                    )
            rows[metrics_url] = row
        entry[service] = rows[metrics_url]

    if len(entry) <= 1:  # only "ts"
        return
    try:
        with open(os.path.join(run_dir, "vllm_stats_log.jsonl"), "a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def snapshot_vllm_engine_stats(run_args, run_dir: str) -> dict | None:
    """Save last vLLM engine stats from log files into ``run_dir/vllm_stats.json``."""
    configs = getattr(run_args, "vllm_server_configs", {}) or {}
    default_host = (
        getattr(run_args, "vllm_server_host", "")
        or getattr(run_args, "current_server", "")
        or ""
    )
    config_dir = _get_vllm_config_dir()

    services = list(_get_vllm_urls(run_args))
    result: dict = {}
    for service, url in services:
        host, port = _resolve_service_host_port(configs, default_host, service, url)

        log_file = _find_vllm_log_file(config_dir, host, port)
        if not log_file:
            continue
        stat_lines = _read_last_stat_lines(log_file)
        if not stat_lines:
            continue
        result[service] = _average_stat_lines(stat_lines)

    if not result:
        return None
    out_path = os.path.join(run_dir, "vllm_stats.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    return result


def capture_vllm_full_configs(run_args) -> dict:
    """Read full vLLM server configs from NFS .vllm_server_configs/ directory.

    Returns a dict like:
      {"policy (port 8002)": {"model": "...", "max_num_seqs": 100, ...},
       "grounding (port 8001)": {"model": "...", ...}}

    These configs are saved by the GTA1_server_*.sh scripts and contain all
    resolved launch parameters (gpu_ids, max_num_seqs, gpu_memory_utilization,
    tensor_parallel_size, extra_args, launch_cmd, etc.).
    """
    current_server = getattr(run_args, "current_server", "") or ""
    result: dict[str, dict] = {}
    for service_name, url in _get_vllm_urls(run_args):
        port = _extract_port(url)
        cfg = read_vllm_nfs_config(port, current_server=current_server)
        if cfg:
            result[f"{service_name} (port {port})"] = cfg
    return result


def get_vllm_server_host(run_args) -> str:
    """Return the hostname of the vLLM server this run is connected to.

    Determined from the NFS config file that was actually read for the
    policy port.  Returns '' if unknown.
    """
    planner_url = getattr(run_args, "vllm_planner_base_url", None) or ""
    if not planner_url:
        return ""
    port = _extract_port(planner_url)
    if port == "?":
        return ""
    # If there's an SSH tunnel, the remote host IS the vLLM server.
    tunnel_host = _detect_ssh_tunnel_host(port)
    if tunnel_host:
        return tunnel_host

    # No tunnel — check if vLLM is running locally.
    import socket

    hostname = socket.gethostname().split(".")[0]
    config_dir = _get_vllm_config_dir()
    exact = os.path.join(config_dir, f"{hostname}_{port}.json")
    if os.path.isfile(exact):
        try:
            with open(exact) as f:
                cfg = json.load(f)
            pid = cfg.get("pid")
            if pid and os.path.isdir(f"/proc/{pid}"):
                return hostname
        except Exception:
            pass

    # Fallback: pick the config with the most recently active log.
    candidates = sorted(
        _glob_mod.glob(os.path.join(config_dir, f"*_{port}.json")),
        key=lambda p: os.path.getmtime(p),
        reverse=True,
    )
    for cfg_file in candidates:
        try:
            with open(cfg_file) as f:
                cfg = json.load(f)
            h = cfg.get("hostname", "")
            if h:
                return h
        except Exception:
            continue
    return ""


def _read_wait_count_from_log(log_file: str, start_offset: int = 0) -> int | None:
    """Read the last Waiting: N count from a vLLM log file.

    Only reads bytes written after start_offset, so stale stats from
    previous runs are ignored.
    """
    try:
        fsize = os.path.getsize(log_file)
        if fsize <= start_offset:
            return None
        read_bytes = min(fsize - start_offset, 100 * 1024)
        with open(log_file, "rb") as f:
            f.seek(max(start_offset, fsize - read_bytes))
            tail = f.read().decode("utf-8", errors="replace")
        wait_count = None
        for line in tail.splitlines():
            m = re.search(r"Waiting:\s*(\d+)\s*reqs?", line)
            if m:
                wait_count = int(m.group(1))
        return wait_count
    except Exception:
        return None


# Per-log read cursors. They start at the file size seen when the autoscaler
# starts, then advance after every sample so one stale stats line cannot fill
# the autoscaler's multi-sample window.
_log_baseline_offsets: dict[str, int] = {}
_log_baseline_file_ids: dict[str, tuple[int, int]] = {}


def _vllm_wait_log_candidates(port: str, host: str | None = None) -> list[str]:
    """Return candidate vLLM stat logs for autoscaler wait sampling."""
    config_dir = _get_vllm_config_dir()
    if host:
        candidates = []
        for host_candidate in dict.fromkeys([host, host.split(".")[0]]):
            log_file = os.path.join(config_dir, f"{host_candidate}_{port}.log")
            if os.path.isfile(log_file):
                candidates.append(log_file)
        return candidates
    return _glob_mod.glob(os.path.join(config_dir, f"*_{port}.log")) + _glob_mod.glob(
        f"/tmp/osworld_vllm_*_{port}.log"
    )


def _record_log_baselines(port: str, host: str | None = None) -> None:
    """Snapshot current log file sizes so future reads ignore pre-existing data."""
    for log_file in _vllm_wait_log_candidates(port, host=host):
        try:
            stat = os.stat(log_file)
            _log_baseline_offsets[log_file] = stat.st_size
            _log_baseline_file_ids[log_file] = (stat.st_dev, stat.st_ino)
        except OSError:
            _log_baseline_offsets[log_file] = 0
            _log_baseline_file_ids.pop(log_file, None)


def get_vllm_wait_count(port: str = "8000", host: str | None = None) -> int | None:
    """Parse the most recent vLLM engine stats line and return the Waiting request count.

    Searches the configured host's *_{port}.log when host is provided. Otherwise
    searches all *_{port}.log files in NFS config dir and /tmp, picking the one
    with actual engine stats (most recently modified).
    Each stats line is sampled at most once. Log truncation or rotation resets
    that file's cursor so fresh lines in the replacement log remain visible.
    Returns None if no stats found.
    """
    candidates = sorted(
        _vllm_wait_log_candidates(port, host=host),
        key=lambda p: os.path.getmtime(p),
        reverse=True,
    )
    for log_file in candidates:
        if not os.path.isfile(log_file):
            continue
        try:
            stat = os.stat(log_file)
        except OSError:
            continue
        if stat.st_size == 0:
            continue
        file_id = (stat.st_dev, stat.st_ino)
        offset = _log_baseline_offsets.get(log_file, 0)
        if (
            _log_baseline_file_ids.get(log_file, file_id) != file_id
            or stat.st_size < offset
        ):
            offset = 0
        result = _read_wait_count_from_log(log_file, start_offset=offset)
        _log_baseline_offsets[log_file] = stat.st_size
        _log_baseline_file_ids[log_file] = file_id
        if result is not None:
            return result
    return None


def copy_vllm_logs_to_run_dir(run_args, run_dir: str) -> None:
    """Copy vLLM server log files into the run directory for post-hoc debugging.

    Looks for /tmp/osworld_vllm_*_{port}.log files matching the policy and
    grounding ports used by this run.  Each log is copied as
    ``vllm_policy_{port}.log`` / ``vllm_grounding_{port}.log`` inside *run_dir*.
    """
    import shutil

    for service_name, url in _get_vllm_urls(run_args):
        port = _extract_port(url)
        if port == "?":
            continue
        for src in _glob_mod.glob(f"/tmp/osworld_vllm_*_{port}.log"):
            dest = os.path.join(run_dir, f"vllm_{service_name}_{port}.log")
            try:
                shutil.copy2(src, dest)
                logger.info(
                    "Copied vLLM %s log to %s (%d bytes)",
                    service_name,
                    dest,
                    os.path.getsize(dest),
                )
            except Exception as e:
                logger.warning(
                    "Could not copy vLLM %s log %s: %s", service_name, src, e
                )
