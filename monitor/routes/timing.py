"""Timing route registration."""

from flask import jsonify, request

from model_args import get_default_config, get_model_args
from run_utils import get_results_path, normalize_run_id
from routes.retry_errors import register_retry_error_routes
from routes.timing_aggregate_route import (
    _aggregate_index_fingerprint,
    _handle_running_time_aggregate_request,
    _read_run_aggregate_index,
    _write_run_aggregate_index,
)
from routes.timing_run import (
    _build_active_vm_payload,
    _handle_running_time_request,
)

__all__ = [
    "_aggregate_index_fingerprint",
    "_read_run_aggregate_index",
    "_write_run_aggregate_index",
    "register_timing_routes",
]


def register_timing_routes(app):
    """Register timing route handlers on the app."""

    @app.route("/api/active-vms")
    def api_active_vms():
        """Return only active-VM status for a run."""
        action_space = request.args.get("action_space")
        observation_type = request.args.get("observation_type")
        model_name = request.args.get("model_name")
        if not all((action_space, observation_type, model_name)):
            default_config = get_default_config()
            action_space = action_space or default_config["action_space"]
            observation_type = observation_type or default_config["observation_type"]
            model_name = model_name or default_config["model_name"]
        run_id = request.args.get("run_id")
        run_id = normalize_run_id(run_id)

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        model_args = get_model_args(action_space, observation_type, model_name, run_id)
        return jsonify(_build_active_vm_payload(results_path, run_id, model_args))

    @app.route("/api/running-time")
    def api_running_time():
        return _handle_running_time_request()

    @app.route("/api/running-time-aggregate")
    def api_running_time_aggregate():
        return _handle_running_time_aggregate_request()

    register_retry_error_routes(app)
