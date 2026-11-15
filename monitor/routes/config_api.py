"""Config API routes: /api/config, /api/available-configs,
/api/best-runs-per-config, /api/current-config
"""

import json
import os
import time as _time
from typing import List, Optional, Tuple

from flask import jsonify, request

from state import (
    TASK_CONFIG_PATH,
    BENCHMARKS,
    DEFAULT_BENCHMARK,
    RESULTS_BASE_PATH,
    active_benchmark,
    benchmark_base,
    MAX_STEPS,
    EXAMPLES_BASE_PATH,
    save_run_completion_cache,
)
from task_data import load_task_list, get_task_list_for_run
from run_utils import (
    get_results_path,
    get_latest_run_path,
    get_run_completed_count_cached,
    has_worker_task_markers,
    is_run_dir_entry,
    is_run_id_name,
    normalize_run_id,
    run_dir_entry_mtime,
)
from model_args import get_default_config, get_model_args

# Cache for /api/available-configs: (timestamp, payload)
_CONFIGS_CACHE: dict = {}  # {dataset: (time, payload)}
_CONFIGS_CACHE_TTL = 30  # seconds


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


_CONFIG_ACTIVE_SCAN_LIMIT = max(0, _int_env("MONITOR_CONFIG_ACTIVE_SCAN_LIMIT", 3))


def _env_flag(name: str, *, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _fast_config_start_enabled() -> bool:
    return _env_flag("MONITOR_FAST_CONFIG_START", default=True)


def _config_hint_path() -> str:
    env_path = os.getenv("MONITOR_CONFIG_HINT_PATH")
    if env_path:
        return env_path
    user = os.getenv("USER") or str(os.getuid())
    host = os.uname().nodename.split(".", 1)[0]
    return os.path.join("/tmp", f"osworld-monitor-current-config-{user}-{host}.json")


def _sanitize_config_hint(data: object) -> Optional[dict]:
    if not isinstance(data, dict):
        return None
    action_space = data.get("action_space")
    observation_type = data.get("observation_type")
    model_name = data.get("model_name")
    if not all(
        isinstance(v, str) and v for v in (action_space, observation_type, model_name)
    ):
        return None
    hint = {
        "action_space": action_space,
        "observation_type": observation_type,
        "model_name": model_name,
    }
    run_id = normalize_run_id(data.get("run_id"))
    if run_id:
        hint["run_id"] = run_id
    return hint


def _load_config_hint() -> Optional[dict]:
    try:
        with open(_config_hint_path(), "r", encoding="utf-8") as f:
            return _sanitize_config_hint(json.load(f))
    except Exception:
        return None


def _store_config_hint(config: dict) -> None:
    hint = _sanitize_config_hint(config)
    if not hint:
        return
    path = _config_hint_path()
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(hint, f, separators=(",", ":"))
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def _request_config_hint() -> Optional[dict]:
    return _sanitize_config_hint(
        {
            "action_space": request.args.get("action_space"),
            "observation_type": request.args.get("observation_type"),
            "model_name": request.args.get("model_name"),
            "run_id": request.args.get("run_id"),
        }
    )


def _hint_to_available_config(hint: dict) -> dict:
    return {
        "action_space": hint["action_space"],
        "observation_type": hint["observation_type"],
        "model_name": hint["model_name"],
        "path": os.path.join(
            benchmark_base(RESULTS_BASE_PATH),
            hint["action_space"],
            hint["observation_type"],
            hint["model_name"],
        ),
        "run_count": 1,
        "has_active_run": False,
        "latest_mtime": 0.0,
    }


def _run_dirs_for_config(model_path: str) -> list[tuple[str, str, float]]:
    """Return run dirs as (name, path, mtime) using one scandir pass."""
    run_dirs: list[tuple[str, str, float]] = []
    try:
        with os.scandir(model_path) as entries:
            for entry in entries:
                if not is_run_dir_entry(entry):
                    continue
                mtime = run_dir_entry_mtime(entry)
                run_dirs.append((entry.name, entry.path, mtime))
    except OSError:
        pass
    return run_dirs


def _config_has_active_run(run_dirs: list[tuple[str, str, float]]) -> bool:
    """Check only recent runs for active workers; the sidebar dot is advisory."""
    if not run_dirs or _CONFIG_ACTIVE_SCAN_LIMIT <= 0:
        return False
    recent_runs = sorted(run_dirs, key=lambda item: (item[2], item[0]), reverse=True)[
        :_CONFIG_ACTIVE_SCAN_LIMIT
    ]
    for _, run_path, _ in recent_runs:
        if has_worker_task_markers(run_path):
            return True
    return False


def _short_model_label(value) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    return value.rsplit("/", 1)[-1]


def _display_model_name(model_name: str, model_args: Optional[dict]) -> str:
    """Return the policy model label shown in the monitor config panel."""
    if isinstance(model_args, dict):
        cfgs = model_args.get("vllm_server_configs")
        if isinstance(cfgs, dict):
            for label, cfg in cfgs.items():
                if not str(label).lower().startswith("policy"):
                    continue
                if isinstance(cfg, dict):
                    short = _short_model_label(cfg.get("model"))
                    if short:
                        return short

        for key in ("planner_model", "policy_model"):
            short = _short_model_label(model_args.get(key))
            if short:
                return short

    return model_name


def register_config_api_routes(app):
    """Register config API route handlers on the app."""

    @app.route("/api/config")
    def api_config():
        """Get configuration information - deprecated, use /api/current-config instead"""
        default_config = get_default_config()
        config_info = {
            "task_config_path": TASK_CONFIG_PATH,
            "results_base_path": RESULTS_BASE_PATH,
            "action_space": default_config["action_space"],
            "observation_type": default_config["observation_type"],
            "model_name": default_config["model_name"],
            "max_steps": MAX_STEPS,
            "examples_base_path": EXAMPLES_BASE_PATH,
        }
        return jsonify(config_info)

    @app.route("/api/datasets")
    def api_datasets():
        """List benchmarks and the default selection (JSON key kept for the UI)."""
        return jsonify({"datasets": BENCHMARKS, "default": DEFAULT_BENCHMARK})

    @app.route("/api/available-configs")
    def api_available_configs():
        """Get all available configuration combinations by scanning the results directory"""
        global _CONFIGS_CACHE
        if request.args.get("scan") == "0":
            hint = _request_config_hint() or _load_config_hint()
            payload = [_hint_to_available_config(hint)] if hint else []
            resp = jsonify(payload)
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            return resp

        dataset = active_benchmark()
        base_path = benchmark_base(RESULTS_BASE_PATH)
        cached = _CONFIGS_CACHE.get(dataset)
        if cached is not None:
            cached_time, cached_payload = cached
            if _time.time() - cached_time < _CONFIGS_CACHE_TTL:
                resp = jsonify(cached_payload)
                resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                return resp

        configs = []

        if os.path.exists(base_path):
            try:
                with os.scandir(base_path) as action_entries:
                    for action_entry in action_entries:
                        if not action_entry.is_dir(follow_symlinks=False):
                            continue
                        action_space = action_entry.name
                        with os.scandir(action_entry.path) as obs_entries:
                            for obs_entry in obs_entries:
                                if not obs_entry.is_dir(follow_symlinks=False):
                                    continue
                                obs_type = obs_entry.name
                                with os.scandir(obs_entry.path) as model_entries:
                                    for model_entry in model_entries:
                                        if not model_entry.is_dir(
                                            follow_symlinks=False
                                        ):
                                            continue
                                        model_name = model_entry.name
                                        model_path = model_entry.path
                                        run_dirs = _run_dirs_for_config(model_path)
                                        run_count = len(run_dirs)
                                        latest_mtime = max(
                                            (r[2] for r in run_dirs), default=0.0
                                        )
                                        configs.append(
                                            {
                                                "action_space": action_space,
                                                "observation_type": obs_type,
                                                "model_name": model_name,
                                                "path": model_path,
                                                "run_count": run_count,
                                                "has_active_run": _config_has_active_run(
                                                    run_dirs
                                                ),
                                                "latest_mtime": latest_mtime,
                                            }
                                        )
            except Exception as e:
                print(f"Error scanning results directory: {e}")

        configs.sort(
            key=lambda c: (c.get("has_active_run", False), c.get("latest_mtime", 0)),
            reverse=True,
        )
        _CONFIGS_CACHE[dataset] = (_time.time(), configs)
        resp = jsonify(configs)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    @app.route("/api/find-run")
    def api_find_run():
        """Find which config a run_id belongs to.

        Returns the action_space, observation_type, model_name, and flag label
        so the UI can jump directly to it.
        """
        import json as _json

        query = (request.args.get("run_id") or "").strip()
        if not query:
            return jsonify({"error": "run_id required"}), 400

        query = normalize_run_id(query) or ""

        base_path = benchmark_base(RESULTS_BASE_PATH)
        if not os.path.exists(base_path):
            return jsonify({"error": "not found"}), 404

        # Walk configs looking for matching run directory
        matches = []
        for action_space in os.listdir(base_path):
            asp = os.path.join(base_path, action_space)
            if not os.path.isdir(asp):
                continue
            for obs_type in os.listdir(asp):
                otp = os.path.join(asp, obs_type)
                if not os.path.isdir(otp):
                    continue
                for model_name in os.listdir(otp):
                    mp = os.path.join(otp, model_name)
                    if not os.path.isdir(mp):
                        continue
                    # Check for exact match or prefix match
                    for rd in os.listdir(mp):
                        if not is_run_id_name(rd) or not os.path.isdir(
                            os.path.join(mp, rd)
                        ):
                            continue
                        if rd == query or rd.startswith(query):
                            # Read args.json for flag label
                            flag_label = "vanilla"
                            args_file = os.path.join(mp, rd, "args.json")
                            try:
                                with open(args_file) as f:
                                    run_args = _json.load(f)
                                from routes.flag_summary import _classify_run_flags

                                flag_label = _classify_run_flags(run_args)
                            except Exception:
                                pass
                            matches.append(
                                {
                                    "run_id": rd,
                                    "action_space": action_space,
                                    "observation_type": obs_type,
                                    "model_name": model_name,
                                    "flag_label": flag_label,
                                }
                            )

        if not matches:
            return jsonify({"error": "not found"}), 404

        return jsonify({"matches": matches})

    @app.route("/api/best-runs-per-config")
    def api_best_runs_per_config():
        """Get the run with the most completed tasks for each configuration."""
        result = {}

        base_path = benchmark_base(RESULTS_BASE_PATH)
        if not os.path.exists(base_path):
            return jsonify(result)

        action_space_filter = request.args.get("action_space")
        observation_type_filter = request.args.get("observation_type")
        model_name_filter = request.args.get("model_name")
        current_run_id = request.args.get("current_run_id") or request.args.get(
            "run_id"
        )
        current_run_id = normalize_run_id(current_run_id)

        filter_specific_config = all(
            [action_space_filter, observation_type_filter, model_name_filter]
        )

        task_list = load_task_list()

        try:
            if filter_specific_config:
                configs_to_scan = [
                    (action_space_filter, observation_type_filter, model_name_filter)
                ]
            else:
                configs_to_scan = []
                for action_space in os.listdir(base_path):
                    action_space_path = os.path.join(base_path, action_space)
                    if not os.path.isdir(action_space_path):
                        continue
                    for obs_type in os.listdir(action_space_path):
                        obs_path = os.path.join(action_space_path, obs_type)
                        if not os.path.isdir(obs_path):
                            continue
                        for model_name in os.listdir(obs_path):
                            model_path = os.path.join(obs_path, model_name)
                            if os.path.isdir(model_path):
                                configs_to_scan.append(
                                    (action_space, obs_type, model_name)
                                )

            for action_space, obs_type, model_name in configs_to_scan:
                model_path = os.path.join(base_path, action_space, obs_type, model_name)
                if not os.path.exists(model_path) or not os.path.isdir(model_path):
                    continue

                config_key = f"{action_space}/{obs_type}/{model_name}"

                if current_run_id:
                    run_results_path = get_results_path(
                        action_space, obs_type, model_name, current_run_id
                    )
                    if os.path.isdir(run_results_path):
                        task_list_for_run = get_task_list_for_run(
                            run_results_path, no_googledrive=False
                        )
                        total_count = sum(
                            len(ids)
                            for ids in task_list_for_run.values()
                            if isinstance(ids, list)
                        )
                        completed_count = get_run_completed_count_cached(
                            action_space,
                            obs_type,
                            model_name,
                            current_run_id,
                            force_refresh=True,
                            task_list=task_list_for_run,
                        )
                        result[config_key] = {
                            "run_id": current_run_id,
                            "timestamp": current_run_id.replace("run_", ""),
                            "completed_tasks": completed_count,
                            "total_tasks": total_count,
                            "completion_rate": (
                                round(completed_count / total_count * 100, 2)
                                if total_count > 0
                                else 0.0
                            ),
                        }
                        continue

                runs = []
                try:
                    for item in os.listdir(model_path):
                        item_path = os.path.join(model_path, item)
                        if os.path.isdir(item_path) and is_run_id_name(item):
                            runs.append(item)
                except Exception as e:
                    print(f"Error listing runs for {config_key}: {e}")
                    continue

                if not runs:
                    continue

                best_run = None
                best_completed_count = -1
                total_count = sum(len(task_ids) for task_ids in task_list.values())

                for run_id in runs:
                    completed_count = get_run_completed_count_cached(
                        action_space,
                        obs_type,
                        model_name,
                        run_id,
                        force_refresh=(run_id == current_run_id),
                        task_list=task_list,
                    )

                    if completed_count > best_completed_count:
                        best_completed_count = completed_count
                        best_run = {
                            "run_id": run_id,
                            "timestamp": run_id.replace("run_", ""),
                            "completed_tasks": completed_count,
                            "total_tasks": total_count,
                            "completion_rate": (
                                round(completed_count / total_count * 100, 2)
                                if total_count > 0
                                else 0.0
                            ),
                        }

                save_run_completion_cache()

                if best_run:
                    result[config_key] = best_run

        except Exception as e:
            print(f"Error finding best runs per config: {e}")
            import traceback

            traceback.print_exc()
            return jsonify({"error": str(e)}), 500

        return jsonify(result)

    @app.route("/api/current-config")
    def api_current_config():
        """Get current configuration including args.json data"""
        requested_action_space = request.args.get("action_space")
        requested_observation_type = request.args.get("observation_type")
        requested_model_name = request.args.get("model_name")
        full_config_requested = bool(
            requested_action_space
            and requested_observation_type
            and requested_model_name
        )
        run_id = request.args.get("run_id")

        if full_config_requested:
            action_space = requested_action_space
            observation_type = requested_observation_type
            model_name = requested_model_name
        elif _fast_config_start_enabled():
            hint = _load_config_hint()
            action_space = requested_action_space or (
                hint["action_space"] if hint else os.getenv("ACTION_SPACE", "pyautogui")
            )
            observation_type = requested_observation_type or (
                hint["observation_type"]
                if hint
                else os.getenv("OBSERVATION_TYPE", "screenshot")
            )
            model_name = requested_model_name or (
                hint["model_name"]
                if hint
                else os.getenv("MODEL_NAME", "Qwen2.5-VL-72B-Instruct-AWQ_GTA1-7B")
            )
            run_id = run_id or (hint.get("run_id") if hint else None)
        else:
            default_config = get_default_config()
            action_space = requested_action_space or default_config["action_space"]
            observation_type = (
                requested_observation_type or default_config["observation_type"]
            )
            model_name = requested_model_name or default_config["model_name"]
        if not run_id and not _fast_config_start_enabled():
            config_results_path = get_results_path(
                action_space, observation_type, model_name
            )
            if os.path.isdir(config_results_path):
                latest_run_path = get_latest_run_path(config_results_path)
                if latest_run_path:
                    run_id = os.path.basename(latest_run_path)

        model_args = (
            get_model_args(action_space, observation_type, model_name, run_id)
            if run_id
            else None
        )
        max_steps = MAX_STEPS
        if model_args and "max_steps" in model_args:
            max_steps = model_args["max_steps"]

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )

        is_running = False
        server = None
        if run_id and results_path and os.path.isdir(results_path):
            is_running = has_worker_task_markers(results_path)
        if model_args and isinstance(model_args, dict):
            server = (
                model_args.get("current_server") or model_args.get("server") or ""
            ).strip() or None

        config = {
            "action_space": action_space,
            "observation_type": observation_type,
            "model_name": model_name,
            "display_model_name": _display_model_name(model_name, model_args),
            "run_id": run_id,
            "max_steps": max_steps,
            "results_path": results_path,
            "is_running": is_running,
            "server": server,
        }

        if model_args:
            config["model_args"] = model_args
        else:
            config["model_args"] = {}
        _store_config_hint(config)

        resp = jsonify(config)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp
