"""Fast, advisory probe used before expensive GTA1 resume setup."""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path

try:
    from gta1.resume_utils import find_prior_args_json, resolve_result_dir_path
    from gta1.resume_lock import probe_resume_guard_active
except ImportError:  # pragma: no cover - direct source-tree invocation fallback
    from resume_utils import find_prior_args_json, resolve_result_dir_path
    from resume_lock import probe_resume_guard_active


ACTIVE_EXIT_CODE = 3


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--resume", default="")
    parser.add_argument("--result_dir", "--result-dir", dest="result_dir")
    parser.add_argument("--dataset", default=None)
    parser.add_argument("--command", default="")
    args, _unknown = parser.parse_known_args(argv)
    return args


def _default_result_dir(dataset: str | None) -> str:
    dataset_name = (dataset or os.environ.get("DATASET") or "OSWorld").strip()
    if dataset_name.lower() in {"scienceboard", "science_board", "science-board"}:
        return "./results/ScienceBoard"
    return "./results/OSWorld"


def _command_options(command: str) -> dict[str, str]:
    if not command:
        return {}
    tokens = shlex.split(command)
    options = {}
    command_started = False
    for index, token in enumerate(tokens):
        if not command_started and "=" in token and not token.startswith("--"):
            env_name, value = token.split("=", 1)
            if env_name in {"DATASET", "RESULT_DIR"}:
                options[env_name.lower() if env_name == "DATASET" else "result_dir"] = value
            continue
        command_started = True
        for name in ("dataset", "result_dir"):
            flags = (f"--{name}", f"--{name.replace('_', '-')}")
            if (
                token in flags
                and index + 1 < len(tokens)
                and not tokens[index + 1].startswith("--")
            ):
                options[name] = tokens[index + 1]
            elif any(token.startswith(f"{flag}=") for flag in flags):
                options[name] = token.split("=", 1)[1]
    return options


def _effective_result_dir(
    args: argparse.Namespace, command_options: dict[str, str]
) -> str:
    raw = (
        getattr(args, "result_dir", None)
        or command_options.get("result_dir")
        or os.environ.get("RESULT_DIR")
        or _default_result_dir(
            getattr(args, "dataset", None) or command_options.get("dataset")
        )
    )
    return resolve_result_dir_path(raw)


def probe_resume_args(args: argparse.Namespace) -> tuple[int, str]:
    """Return ``(exit_code, message)`` for parsed probe arguments."""
    try:
        command_options = _command_options(getattr(args, "command", ""))
    except ValueError as exc:
        return 2, f"indeterminate: could not parse command: {exc}"

    resume_id = str(
        getattr(args, "resume", "") or command_options.get("resume", "")
    ).strip()
    if not resume_id:
        return 0, "not-applicable"

    try:
        args_json = find_prior_args_json(
            resume_id, _effective_result_dir(args, command_options)
        )
    except Exception as exc:  # advisory path must never block authoritative startup
        return 2, f"indeterminate: could not resolve resume target: {exc}"

    if not args_json:
        return 0, f"unresolved: no args.json found for resume={resume_id}"

    run_dir = str(Path(args_json).parent)
    try:
        status = probe_resume_guard_active(run_dir)
    except Exception as exc:  # defensive boundary for unusual filesystem errors
        return 2, f"indeterminate: could not inspect {run_dir}: {exc}"

    if status == "active":
        return ACTIVE_EXIT_CODE, f"active: resume={resume_id} run_dir={run_dir}"
    if status == "available":
        return 0, f"available: resume={resume_id} run_dir={run_dir}"
    return 2, f"indeterminate: resume={resume_id} run_dir={run_dir}"


def main(argv: list[str] | None = None) -> int:
    code, message = probe_resume_args(_parse_args(argv))
    print(f"resume-lock-probe: {message}")
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
