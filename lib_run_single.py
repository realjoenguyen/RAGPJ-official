from __future__ import annotations

# ruff: noqa: E402 - compatibility shim imports after sys.path setup.

import os as _os
import sys as _sys

_scripts_python = _os.path.join(_os.path.dirname(__file__), "scripts", "python")
if _scripts_python not in _sys.path:
    _sys.path.insert(0, _scripts_python)

from osworld_runner.common import (  # noqa: F401
    POST_TASK_SETTLE_PRE_SLEEP_SECONDS,
    POST_TASK_SETTLE_SECONDS,
    _POST_TASK_DONE_TYPE,
)
from osworld_runner.diagnostics import (  # noqa: F401
    _format_host_pressure_line,
    _get_vm_host_label,
    _get_vm_probe_base,
    _probe_guest_memory,
    _probe_host_memory,
    _probe_host_pressure,
    _probe_vm_count,
    _read_cgroup_memory,
    _sample_host_pressure,
    _try_network_recovery_before_eval,
    _wait_for_vm_before_evaluation,
)
from osworld_runner.post_task import (  # noqa: F401
    _add_evaluator_handlers,
    _append_post_task_error,
    _cleanup_runtime_logger,
    _close_env_if_needed,
    _do_post_task,
    _evaluate_task_result,
    _log_post_task_timing,
    _noop,
    _notify_post_task_done,
    _settle_before_post_task_evaluation,
    setup_logger,
    write_evaluation_details,
)
from osworld_runner.recording import (  # noqa: F401
    _best_effort_save_recording,
    _save_call_human_recording,
    _save_recording_with_fallback,
    _try_recording_storage_fallback,
    _write_recording_unavailable_note,
)
from osworld_runner.single_task import run_single_example  # noqa: F401
from osworld_runner.step_loop import (  # noqa: F401
    _ActionOutcome,
    _build_ssh_tunnel_command,
    _call_human_reason_allowed,
    _command_to_text,
    _get_vnc_host,
    _handle_call_human,
    _maybe_handle_call_human_action,
    _maybe_setup_gt_rollout_agent,
    _normalize_predict_result,
    _poll_vnc_connection,
    _predict_step,
    _run_step_loop,
    _send_slack_webhook,
    _setup_task,
    _task_has_dynamic_chrome_content,
)
from osworld_runner.trajectory import (  # noqa: F401
    _get_grounding_coords_from_agent,
    _next_traj_step_num,
    _parse_action_type_from_response,
    _resize_screenshot_for_agent_view,
    _save_final_screenshot,
    _save_step_screenshot,
    _screenshot_bytes_for_save,
    _step_screenshot_name,
    _write_step_error_entry,
    _write_traj_entry,
)

__all__ = tuple(name for name in globals() if not name.startswith("_"))
