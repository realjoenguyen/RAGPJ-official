"""Task API routes: /api/tasks, /api/tasks/brief, /api/tasks/ordered-list,
/api/task/<task_type>/<task_id>,
/api/task/<task_type>/<task_id>/mark-failed,
/api/task/<task_type>/<task_id>/wrong-data-evaluation-fix
"""

import os

from flask import jsonify, request

from state import (
    RUN_BRIEF_CACHE,
    RUN_BRIEF_CACHE_ACTIVE_TTL,
    RUN_BRIEF_CACHE_IDLE_TTL,
)
from task_data import get_task_info, get_task_info_from_results
from run_utils import (
    get_results_path,
    _get_global_fix_status_dir,
    _get_run_overview_cache_ttl,
    _get_cached_run_overview_payload,
    _store_cached_run_overview_payload,
    get_currently_running_tasks,
    has_worker_task_markers,
    _clear_run_overview_caches,
)
from model_args import get_default_config
from task_filtering import normalize_task_filter as _normalize_task_filter
from wrong_data import task_wrong_data_flags as _task_wrong_data_flags
from wrong_data import (
    read_wrong_data_evaluation_fix_status as _read_wrong_data_evaluation_fix_status,
)
from wrong_data import (
    write_wrong_data_evaluation_fix_status as _write_wrong_data_evaluation_fix_status,
)
from task_status import (
    get_task_status_with_config,
    get_all_tasks_status_with_config,
    get_all_tasks_status_brief_with_config,
    _get_config_from_request,
    _get_ordered_task_list_cached,
)


def register_task_api_routes(app):
    """Register task API route handlers on the app."""

    @app.route("/api/tasks")
    def api_tasks():
        """Task status API"""
        default_config = get_default_config()
        action_space = request.args.get("action_space", default_config["action_space"])
        observation_type = request.args.get(
            "observation_type", default_config["observation_type"]
        )
        model_name = request.args.get("model_name", default_config["model_name"])

        return jsonify(
            get_all_tasks_status_with_config(action_space, observation_type, model_name)
        )

    @app.route("/api/tasks/brief")
    def api_tasks_brief():
        """Return brief status info for all tasks."""
        action_space = request.args.get("action_space")
        observation_type = request.args.get("observation_type")
        model_name = request.args.get("model_name")
        if not all((action_space, observation_type, model_name)):
            default_config = get_default_config()
            action_space = action_space or default_config["action_space"]
            observation_type = observation_type or default_config["observation_type"]
            model_name = model_name or default_config["model_name"]
        run_id = request.args.get("run_id")
        no_googledrive = request.args.get(
            "no_googledrive", "1"
        ).strip().lower() not in (
            "0",
            "false",
            "no",
        )
        force_refresh = request.args.get("force_refresh", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        results_path = (
            get_results_path(action_space, observation_type, model_name, run_id)
            if run_id
            else None
        )
        cache_key = (
            action_space,
            observation_type,
            model_name,
            run_id or "",
            bool(no_googledrive),
            results_path,
        )
        _run_is_active = bool(results_path and has_worker_task_markers(results_path))
        cache_ttl = (
            (RUN_BRIEF_CACHE_ACTIVE_TTL if _run_is_active else RUN_BRIEF_CACHE_IDLE_TTL)
            if results_path
            else 0
        )
        if not force_refresh:
            cached_payload = _get_cached_run_overview_payload(
                RUN_BRIEF_CACHE, cache_key, cache_ttl, run_is_active=_run_is_active
            )
            if cached_payload is not None:
                return jsonify(cached_payload)

        payload = get_all_tasks_status_brief_with_config(
            action_space,
            observation_type,
            model_name,
            run_id,
            no_googledrive=no_googledrive,
            use_brief_index=not force_refresh,
        )
        _store_cached_run_overview_payload(
            RUN_BRIEF_CACHE,
            cache_key,
            cache_ttl,
            payload,
            run_is_active=_run_is_active,
        )
        return jsonify(payload)

    @app.route("/api/tasks/ordered-list")
    def api_tasks_ordered_list():
        """Return ordered list of {task_type, task_id} for current config + filter."""
        default_config = get_default_config()
        action_space = request.args.get("action_space", default_config["action_space"])
        observation_type = request.args.get(
            "observation_type", default_config["observation_type"]
        )
        model_name = request.args.get("model_name", default_config["model_name"])
        run_id = request.args.get("run_id")
        no_googledrive = request.args.get(
            "no_googledrive", "1"
        ).strip().lower() not in (
            "0",
            "false",
            "no",
        )
        filter_name = _normalize_task_filter(request.args.get("filter", "all"))
        ordered = _get_ordered_task_list_cached(
            action_space=action_space,
            observation_type=observation_type,
            model_name=model_name,
            run_id=run_id,
            filter_name=filter_name,
            no_googledrive=no_googledrive,
        )
        return jsonify({"tasks": ordered})

    @app.route("/api/task/<task_type>/<task_id>")
    def api_task_detail(task_type, task_id):
        """Task detail API"""
        default_config = get_default_config()
        action_space = request.args.get("action_space", default_config["action_space"])
        observation_type = request.args.get(
            "observation_type", default_config["observation_type"]
        )
        model_name = request.args.get("model_name", default_config["model_name"])
        run_id = request.args.get("run_id")

        task_info = get_task_info(task_type, task_id) or get_task_info_from_results(
            task_type,
            task_id,
            get_results_path(action_space, observation_type, model_name, run_id),
        )
        task_status = get_task_status_with_config(
            task_type, task_id, action_space, observation_type, model_name, run_id
        )

        if not task_info:
            return jsonify({"error": "Task does not exist"}), 404

        return jsonify({"info": task_info, "status": task_status})

    @app.route(
        "/api/task/<task_type>/<task_id>/wrong-data-evaluation-fix",
        methods=["GET", "POST"],
    )
    def api_task_wrong_data_evaluation_fix(task_type, task_id):
        """Get or update persisted FIXED/NOT FIXED state for wrong-data tasks."""
        action_space, observation_type, model_name = _get_config_from_request()
        run_id = request.args.get("run_id")
        if not run_id:
            return jsonify({"ok": False, "error": "run_id is required"}), 400

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        result_dir = os.path.join(results_path, task_type, task_id)
        if not os.path.isdir(result_dir):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Result directory not found",
                        "result_dir": result_dir,
                    }
                ),
                404,
            )

        flags = _task_wrong_data_flags(result_dir)
        if not flags.get("llm_wrong_data"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Task is not tagged as wrong_data_evaluation",
                    }
                ),
                400,
            )

        global_fix_dir = _get_global_fix_status_dir(task_type, task_id)
        current = _read_wrong_data_evaluation_fix_status(global_fix_dir)
        if request.method == "GET":
            return jsonify(
                {
                    "ok": True,
                    "fixed": bool(current.get("fixed", False)),
                    "updated_at": current.get("updated_at"),
                }
            )

        payload = request.get_json(silent=True) or {}
        if "fixed" in payload:
            raw = payload.get("fixed")
            if isinstance(raw, bool):
                new_fixed = raw
            elif isinstance(raw, (int, float)):
                new_fixed = raw != 0
            elif isinstance(raw, str):
                new_fixed = raw.strip().lower() in ("1", "true", "yes", "y", "on")
            else:
                new_fixed = bool(raw)
        else:
            new_fixed = not bool(current.get("fixed", False))

        saved = _write_wrong_data_evaluation_fix_status(global_fix_dir, new_fixed)
        return jsonify(
            {
                "ok": True,
                "fixed": bool(saved.get("fixed", False)),
                "updated_at": saved.get("updated_at"),
            }
        )

    @app.route("/api/task/<task_type>/<task_id>/mark-failed", methods=["POST"])
    def api_task_mark_failed(task_type, task_id):
        """Change a task's result from ERROR to 0.0 (Failed) or agent.fail()."""
        action_space, observation_type, model_name = _get_config_from_request()
        run_id = request.args.get("run_id")
        if not run_id:
            return jsonify({"ok": False, "error": "run_id is required"}), 400

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        result_dir = os.path.join(results_path, task_type, task_id)
        result_file = os.path.join(result_dir, "result.txt")
        if not os.path.isdir(result_dir):
            return jsonify({"ok": False, "error": "Task directory not found"}), 404

        try:
            current = ""
            if os.path.isfile(result_file):
                with open(result_file, "r") as f:
                    current = f.readline().strip()
                if current.upper() not in ("ERROR", "0.0", "0", "1.0", "1"):
                    return jsonify(
                        {
                            "ok": False,
                            "error": f"Result is '{current}', cannot overwrite",
                        }
                    ), 400

            payload = request.get_json(silent=True) or {}
            mode = payload.get("mode", "failed")

            if mode == "agent_fail":
                # agent.fail() — check if task is infeasible (score=1) or feasible (score=0)
                from task_data import get_task_info as _get_task_info

                info = _get_task_info(task_type, task_id) or {}
                # Infeasible tasks have evaluator.func == "infeasible"
                evaluator = info.get("evaluator", {})
                is_infeasible = str(evaluator.get("func", "")).lower() == "infeasible"
                score = "1.0" if is_infeasible else "0.0"
            else:
                score = "0.0"

            with open(result_file, "w") as f:
                f.write(score + "\n")

            # Invalidate caches so the change is reflected immediately
            from state import TASK_DETAIL_CACHE

            cache_key = (
                results_path,
                task_type,
                task_id,
                action_space,
                observation_type,
                model_name,
                run_id or "",
            )
            TASK_DETAIL_CACHE.pop(cache_key, None)
            _clear_run_overview_caches(
                action_space, observation_type, model_name, run_id
            )
            return jsonify({"ok": True, "score": score, "mode": mode})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500
