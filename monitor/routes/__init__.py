"""Flask routes package for the OSWorld monitor.

Thin dispatcher that imports route groups lazily so one optional module
failing under system pressure does not crash the whole monitor at import time.
"""

import logging
from importlib import import_module

from flask import jsonify, request

logger = logging.getLogger(__name__)


def _import_and_register(app, module_name, register_name):
    module = import_module(module_name)
    register_fn = getattr(module, register_name)
    register_fn(app)


def _register_timing_fallback_routes(app, exc):
    message = (
        "Timing routes are temporarily unavailable because the host ran out of "
        f"file descriptors while loading monitor routes: {exc}"
    )
    logger.warning(message)

    @app.route("/api/running-time", endpoint="api_running_time")
    def api_running_time_fallback():
        return jsonify(
            {
                "running_time": None,
                "start_time": None,
                "run_id": request.args.get("run_id"),
                "message": message,
                "timing_routes_available": False,
            }
        )

    @app.route("/api/running-time-aggregate", endpoint="api_running_time_aggregate")
    def api_running_time_aggregate_fallback():
        return jsonify(
            {
                "running_time": None,
                "start_time": None,
                "run_id": request.args.get("run_id"),
                "message": message,
                "timing_routes_available": False,
                "active_vm_count": 0,
                "active_worker_vm_count": 0,
                "deferred_vm_count": 0,
                "active_vm_by_host": {},
                "autoscaler": {},
                "worker_phase_counts": {},
                "latest_session_start_epoch": None,
                "num_envs": None,
                "task_count": 0,
                "completed_task_count": 0,
                "error_count": 0,
            }
        )


def register_routes(app):
    """Register all Flask route handlers on the app."""
    _import_and_register(app, "routes.pages", "register_page_routes")
    _import_and_register(app, "routes.task_api", "register_task_api_routes")
    _import_and_register(app, "routes.config_api", "register_config_api_routes")
    _import_and_register(app, "routes.run_api", "register_run_api_routes")
    try:
        _import_and_register(app, "routes.timing", "register_timing_routes")
    except OSError as exc:
        _register_timing_fallback_routes(app, exc)
    _import_and_register(app, "routes.media_routes", "register_media_routes")
    _import_and_register(app, "routes.other", "register_other_routes")
    _import_and_register(app, "routes.flag_summary", "register_flag_summary_routes")
