"""Command-line argument parsing for run_multienv_gta1."""

from __future__ import annotations

import argparse
import sys

from gta1.cli_arg_parser import _build_parser
from gta1.cli_arg_postprocess import (
    _configure_gt_rollout_env_defaults,
    _configure_cpu_cores_env_default,
    _configure_deepinfra_defaults,
    _configure_provider_pool,
    _configure_singularity_control_plane_env_defaults,
    _configure_structured_output_env,
    _finalize_mode_flags,
    _normalize_local_vm_client_password,
    _preflight_provider_hosts,
    _restore_resume_defaults,
)
from gta1.mode_defaults import explicit_options_from_argv
from gta1.qga_bake import configure_qga_bake_vm_path


_EXPLICIT_OPTIONS_ATTR = "_gta1_explicit_options"


def config() -> argparse.Namespace:
    parser = _build_parser()
    restored_history_options = _restore_resume_defaults(parser)
    explicit_options = explicit_options_from_argv(sys.argv[1:])
    history_options = {"num_recent_thoughts", "include_old_thought"}
    if not explicit_options.intersection(history_options):
        explicit_options.update(restored_history_options)

    args = parser.parse_args()
    restored_explicit_options = getattr(args, _EXPLICIT_OPTIONS_ATTR, ())
    if isinstance(restored_explicit_options, (list, tuple, set)):
        explicit_options.update(
            option
            for option in restored_explicit_options
            if isinstance(option, str)
        )

    _configure_deepinfra_defaults(args, parser)
    _configure_structured_output_env(args)
    _configure_cpu_cores_env_default(args)
    _finalize_mode_flags(args, parser, explicit_options=explicit_options)
    _configure_gt_rollout_env_defaults(args)
    _configure_provider_pool(args, parser)
    configure_qga_bake_vm_path(args, parser)
    _normalize_local_vm_client_password(args)
    _configure_singularity_control_plane_env_defaults(args)
    _preflight_provider_hosts(args, parser)
    setattr(args, _EXPLICIT_OPTIONS_ATTR, sorted(explicit_options))
    return args
