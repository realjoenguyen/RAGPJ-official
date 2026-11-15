from __future__ import annotations

import argparse
import glob as _glob
import json
import logging
import os
import re
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)
_RUN_ID_PREFIX_RE = re.compile(r"^run_(\d{4})_?(\d{2})_?(\d{2})@")
_RUN_ID_DATE_RE = re.compile(r"^(\d{4})_?(\d{2})_?(\d{2})@")
_PRESERVED_INTERNAL_RESTORE_KEYS = {"_gta1_explicit_options"}


def normalize_resume_id(resume_id: str) -> str:
    """Canonicalize run ids to YYYY_MM_DD@HHMMSS... without run_."""
    text = (resume_id or "").strip()
    text = _RUN_ID_PREFIX_RE.sub(r"\1_\2_\3@", text, count=1)
    text = _RUN_ID_DATE_RE.sub(r"\1_\2_\3@", text, count=1)
    return text


def _project_root() -> Path:
    override = os.environ.get("OSWORLD_PROJECT_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[3]


def resolve_result_dir_path(result_dir: str) -> str:
    """Resolve relative result dirs from the project root, not caller cwd."""
    result_dir = result_dir or "./results"
    path = Path(result_dir).expanduser()
    if path.is_absolute():
        return str(path)

    project_candidate = (_project_root() / path).resolve()
    cwd_candidate = (Path.cwd() / path).resolve()
    if cwd_candidate.exists() and not project_candidate.exists():
        return str(cwd_candidate)
    return str(project_candidate)


# Keys produced at runtime (not CLI flags) — skip when restoring prior args.
_SKIP_RESTORE_KEYS = {
    "resume",  # the trigger itself — user provides this
    "run_name",  # computed by resolve_run_name
    "run_dir",  # computed by setup_run_dir
    "current_server",  # runtime env
    "aws_instance_type",  # runtime env var
    "vllm_server_commands",  # captured at startup
    "vllm_server_configs",
    "vllm_server_host",
    "tutorial_lookup",  # built from CSV at startup
    "retrieved_context_lookup",  # built from JSONL at startup
    "prompts_log_path",  # computed by setup_prompts_logging
    # infrastructure / model — user always re-specifies these
    "planner_model",
    "use_vllm_planner",
    "deepinfra",
    "vllm_planner_base_url",
    "vllm_planner_api_key",
    "judge_seperate_vllm",
    "vllm_judge_base_url",
    "vllm_judge_api_key",
    "judge_model",
    "providers",
    "singularity_hosts",
    "provider_name",
    "num_envs",
    "path_to_vm",
    "qga_bake",
    "headless",
    "region",
    "client_password",
    # run-mode / operational tuning — user re-chooses per launch based on
    # host capacity and time budget; not part of the experiment identity.
    "parallel_rollout",
    "parallel_rollout_max_ram",
    # rollout snapshot transport — resolved fresh each launch from
    # configs/hyperparams_mode_defaults.yaml; restoring a prior run's values
    # would pin deprecated transports (e.g. serialized vmstate loads).
    "gt_rollout_warm_pool",
    "gt_rollout_vmstate_load_stagger_s",
    "gt_rollout_serial_vmstate_load",
    "gt_rollout_concurrent_vmstate_load",
    "gt_rollout_vmstate_copies",
    "gt_rollout_vmstate_copy_base",
    "gt_rollout_qmp_vmstate_shm",
    "gt_rollout_qmp_vmstate_size",
    "gt_rollout_qmp_snapshot_vmstate_device",
    "singularity_local_overlay_base",
    "stagger_start_seconds",
    "planner_jitter_seconds",
    "vllm_auto_scale_down",
    "vllm_autoscaler",
    "max_runtime_hours",
    "overlap_post_task",
    # one-shot operational / debug flags — do not silently inherit on resume
    "task_id",
    "task_ids",
    "force_rerun_task",
    "resume_fail",
    "fix_parse_error_rwom",
    "policy_overwrite",
    "skip_proxy_tasks",
    "reuse_actions_from",
    "reuse_actions_allow_live_fallback",
    "setup_only",
    "debug_no_images",
    "print_prompts",
    # retired flags from older args.json files
    "add_call_human",
    # internal provider-pool keys set inside cli_args.py
    "_provider_pool_config",
    "_provider_counts",
    "_total_workers",
    "_total_pool_capacity",
    "_provider_worker_counts",
    "_worker_providers",
    "_worker_singularity_hosts",
    "_singularity_host_worker_indices",
}


MIRROR_MARKERS = (".hpc_mirror", ".site2_mirror")


def is_mirror_run(run_dir: str) -> bool:
    """Whether run_dir is a synced copy of another site's run."""
    return any(os.path.exists(os.path.join(run_dir, m)) for m in MIRROR_MARKERS)


def find_prior_args_json(resume_id: str, result_dir: str) -> str | None:
    """Locate args.json for *resume_id* anywhere under *result_dir*.

    The expected layout is::

        {result_dir}/{action_space}/{obs_type}/{model_name}/{run_name}/args.json

    We glob one level at a time so we don't recurse the entire NFS tree.
    """
    result_dir = resolve_result_dir_path(result_dir)
    run_name = normalize_resume_id(resume_id)
    # Try depth-4 pattern first (normal layout)
    pattern = os.path.join(result_dir, "*", "*", "*", run_name, "args.json")
    candidates = _glob.glob(pattern)
    candidates.extend(_broken_symlink_args_candidates(result_dir, run_name))
    if not candidates:
        # Fallback: depth-3 (result_dir/{obs_type}/{model_name}/{run_name})
        pattern2 = os.path.join(result_dir, "*", "*", run_name, "args.json")
        candidates = _glob.glob(pattern2)
        candidates.extend(
            _broken_symlink_args_candidates(result_dir, run_name, depth=3)
        )
    if not candidates:
        return None
    candidates = sorted(set(candidates))
    # A synced copy belongs to the other site: resume
    # it there, never here (the next sync would overwrite what this writes).
    mirrors = [c for c in candidates if is_mirror_run(os.path.dirname(c))]
    if mirrors and len(mirrors) == len(candidates):
        raise SystemExit(
            f"--resume {run_name}: {os.path.dirname(mirrors[0])} is a copy of a run "
            "on another site (.hpc_mirror/.site2_mirror); resume it there"
        )
    candidates = [c for c in candidates if c not in mirrors]
    candidates = sorted(candidates, key=_prior_args_candidate_score, reverse=True)
    if len(candidates) > 1:
        logger.warning(
            "--resume: found multiple args.json for %s, using %s",
            run_name,
            candidates[0],
        )
    return candidates[0]


def _broken_symlink_args_candidates(
    result_dir: str, run_name: str, depth: int = 4
) -> list[str]:
    """Return args.json paths reachable through saved broken-symlink sidecars."""
    if depth == 4:
        pattern = os.path.join(
            result_dir, "*", "*", "*", f"{run_name}.broken-symlink.*", "args.json"
        )
    else:
        pattern = os.path.join(
            result_dir, "*", "*", f"{run_name}.broken-symlink.*", "args.json"
        )
    return [os.path.realpath(path) for path in _glob.glob(pattern)]


def _prior_args_candidate_score(path: str) -> tuple[int, int, str]:
    """Prefer a real populated run dir over an empty dir created by a bad resume."""
    run_dir = os.path.dirname(path)
    return (*_count_result_markers(Path(run_dir)), path)


def _count_result_markers(run_dir: Path) -> tuple[int, int]:
    """Return (result_files, task_dirs) for a run directory."""
    task_dirs = 0
    result_files = 0
    try:
        for domain_entry in os.scandir(run_dir):
            if not domain_entry.is_dir() or domain_entry.name.startswith("."):
                continue
            if domain_entry.name in {
                "gt_rollouts",
                "onboard",
            } or domain_entry.name.startswith("worker_"):
                continue
            try:
                for task_entry in os.scandir(domain_entry.path):
                    if not task_entry.is_dir():
                        continue
                    task_dirs += 1
                    if os.path.isfile(os.path.join(task_entry.path, "result.txt")):
                        result_files += 1
            except OSError:
                continue
    except OSError:
        pass
    return (result_files, task_dirs)


def _recoverable_broken_symlink_sources(
    run_dir: Path,
) -> Iterable[tuple[int, int, str, Path, Path]]:
    """Yield populated sidecar symlinks for a metadata-only local run dir."""
    parent = run_dir.parent
    pattern = f"{run_dir.name}.broken-symlink.*"
    for sidecar in sorted(parent.glob(pattern)):
        if not sidecar.is_symlink():
            continue
        raw_target = os.readlink(sidecar)
        target = (
            Path(raw_target)
            if os.path.isabs(raw_target)
            else (sidecar.parent / raw_target)
        )
        if not target.is_dir() or not (target / "args.json").is_file():
            continue
        result_files, task_dirs = _count_result_markers(target)
        if result_files <= 0:
            continue
        yield (result_files, task_dirs, str(target), sidecar, target)


def recover_metadata_only_run_dir_from_broken_symlink(
    run_dir: str | Path,
) -> str | None:
    """Restore a saved scratch symlink over a failed metadata-only resume dir."""
    run_path = Path(run_dir)
    if run_path.is_symlink() or not run_path.is_dir():
        return None
    result_files, _task_dirs = _count_result_markers(run_path)
    if result_files:
        return None

    candidates = sorted(
        _recoverable_broken_symlink_sources(run_path),
        key=lambda item: (item[0], item[1], item[2]),
        reverse=True,
    )
    if not candidates:
        return None

    _result_files, _task_dirs, _target_str, sidecar, target = candidates[0]
    backup = run_path.parent / f"{run_path.name}.metadata-only-dir.{os.getpid()}"
    suffix = 1
    while os.path.lexists(backup):
        backup = run_path.parent / (
            f"{run_path.name}.metadata-only-dir.{os.getpid()}.{suffix}"
        )
        suffix += 1
    os.rename(run_path, backup)
    os.rename(sidecar, run_path)
    return str(target)


def load_prior_args_for_restore(resume_id: str, result_dir: str) -> dict | None:
    """Return a filtered dict of prior CLI args suitable for parser.set_defaults().

    Returns None if no args.json is found (non-fatal; caller decides whether to warn).
    """
    path = find_prior_args_json(resume_id, result_dir)
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw: dict = json.load(f)
    except Exception as exc:
        logger.warning("--resume: could not read prior args.json at %s: %s", path, exc)
        return None

    filtered = {
        k: v
        for k, v in raw.items()
        if k not in _SKIP_RESTORE_KEYS
        and (not k.startswith("_") or k in _PRESERVED_INTERNAL_RESTORE_KEYS)
    }
    # A skipped key is not restored, so it must not count as explicit either;
    # otherwise mode defaults skip it and the attribute is never set.
    explicit = filtered.get("_gta1_explicit_options")
    if isinstance(explicit, list):
        filtered["_gta1_explicit_options"] = [
            k for k in explicit if k not in _SKIP_RESTORE_KEYS
        ]
    logger.info("--resume: restoring %d args from prior run (%s)", len(filtered), path)
    return filtered


def validate_resume_flags_match_prior_run(
    args: argparse.Namespace, run_dir: str
) -> None:
    """When resuming, ensure key flags match the original run's args.json."""

    def _to_tristate_bool(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        if isinstance(v, str):
            s = v.strip().lower()
            if s in ("1", "true", "yes", "y", "on"):
                return True
            if s in ("0", "false", "no", "n", "off"):
                return False
        return None

    def _fmt_tristate(v):
        if v is True:
            return "Yes"
        if v is False:
            return "No"
        if isinstance(v, (int, str)):
            return str(v)
        return "N/A"

    def _pick_bool(d: dict, *keys):
        for key in keys:
            if key in d:
                parsed = _to_tristate_bool(d.get(key))
                if parsed is not None:
                    return parsed
        return None

    def _normalize_prior_flags(d: dict) -> dict:
        return {
            "rag_policy": _pick_bool(d, "rag_policy"),
            "rag_judge": _pick_bool(d, "rag_judge", "rag"),
            "ai_tutorials": _pick_bool(d, "ai_tutorials"),
            "policy_only": _pick_bool(d, "policy_only", "vannila", "vanilla"),
            "policy_judge": _pick_bool(d, "policy_judge", "judge"),
            "rwom": _pick_bool(d, "rwom"),
            "webdreamer": _pick_bool(d, "webdreamer"),
            "add_fail_done": _pick_bool(d, "add_fail_done", "add_done_fail"),
            # Runs from before the flag never pre-grounded.
            "preground_candidates": bool(_pick_bool(d, "preground_candidates")),
        }

    def _normalize_new_flags(ns: argparse.Namespace) -> dict:
        return {
            "rag_policy": _to_tristate_bool(getattr(ns, "rag_policy", None)),
            "rag_judge": _to_tristate_bool(
                getattr(ns, "rag_judge", getattr(ns, "rag", None))
            ),
            "ai_tutorials": _to_tristate_bool(getattr(ns, "ai_tutorials", None)),
            "policy_only": _to_tristate_bool(
                getattr(
                    ns,
                    "policy_only",
                    getattr(ns, "vannila", getattr(ns, "vanilla", None)),
                )
            ),
            "policy_judge": _to_tristate_bool(
                getattr(ns, "policy_judge", getattr(ns, "judge", None))
            ),
            "rwom": _to_tristate_bool(getattr(ns, "rwom", None)),
            "webdreamer": _to_tristate_bool(getattr(ns, "webdreamer", None)),
            "add_fail_done": _to_tristate_bool(
                getattr(ns, "add_fail_done", getattr(ns, "add_done_fail", None))
            ),
            "preground_candidates": bool(
                _to_tristate_bool(getattr(ns, "preground_candidates", None))
            ),
        }

    def _find_prior_args_path() -> str | None:
        direct = os.path.join(run_dir, "args.json")
        if os.path.isfile(direct):
            return direct

        run_name = os.path.basename(os.path.normpath(run_dir))
        base = os.path.join(args.result_dir, args.action_space, args.observation_type)
        if not os.path.isdir(base):
            return None
        candidates = []
        for model_name in os.listdir(base):
            path = os.path.join(base, model_name, run_name, "args.json")
            if os.path.isfile(path):
                candidates.append(path)
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise ValueError(
                "Resume run config mismatch detected. Found multiple candidate args.json files for "
                f"{run_name}; cannot determine which run to resume safely.\n"
                f"  candidates: {candidates}\n"
                "Fix: resume with the same action_space/observation_type/model as the original run."
            )
        return None

    if not getattr(args, "resume", None) or not (args.resume or "").strip():
        return

    prior_args_path = _find_prior_args_path()
    if not prior_args_path:
        raise ValueError(
            "Resume run config mismatch detected. Could not find args.json for the run being resumed.\n"
            f"  resume: {args.resume}\n"
            f"  expected_run_dir: {run_dir}\n"
            "Fix: resume with the same action_space/observation_type/model/result_dir as the original run."
        )

    try:
        with open(prior_args_path, "r", encoding="utf-8") as f:
            prior = json.load(f)
    except Exception as exc:
        raise ValueError(
            "Resume run config mismatch detected. Unable to read original args.json for validation.\n"
            f"  args_path: {prior_args_path}\n"
            f"  error: {exc}"
        ) from exc

    keys = [
        "rag_policy",
        "rag_judge",
        "ai_tutorials",
        "policy_only",
        "policy_judge",
        "rwom",
        "webdreamer",
        "add_fail_done",
        "preground_candidates",
    ]
    prior_flags = _normalize_prior_flags(prior if isinstance(prior, dict) else {})
    new_flags = _normalize_new_flags(args)
    mismatches = []
    for key in keys:
        old_v = prior_flags.get(key)
        new_v = new_flags.get(key)
        if old_v is None:
            continue
        if new_v != old_v:
            mismatches.append((key, old_v, new_v))
    # One run dir must hold one horizon (rollout methods read it per step).
    if isinstance(prior, dict) and any(
        prior.get(k) for k in ("webdreamer", "rwom", "gt_rollout")
    ):
        old_h, new_h = (
            prior.get("rollout_horizon"),
            getattr(args, "rollout_horizon", None),
        )
        if old_h is not None and new_h is not None and int(old_h) != int(new_h):
            mismatches.append(("rollout_horizon", old_h, new_h))
    # Runs from before --webdreamer_value_samples used upstream's 10.
    if isinstance(prior, dict) and prior.get("webdreamer"):
        old_n = prior.get("webdreamer_value_samples", 10)
        new_n = getattr(args, "webdreamer_value_samples", 10)
        if int(old_n) != int(new_n):
            mismatches.append(("webdreamer_value_samples", old_n, new_n))
    # One run dir must hold one tutorial set (runs before the flag had none).
    if isinstance(prior, dict):
        old_t = prior.get("tutorial_model") or ""
        new_t = getattr(args, "tutorial_model", "") or ""
        if old_t != new_t:
            mismatches.append(("tutorial_model", old_t or None, new_t or None))
    # One run dir must hold one step budget.
    if isinstance(prior, dict):
        old_s, new_s = prior.get("max_steps"), getattr(args, "max_steps", None)
        if old_s is not None and new_s is not None and int(old_s) != int(new_s):
            mismatches.append(("max_steps", old_s, new_s))

    if mismatches:
        lines = [
            "Resume run config mismatch detected. These flags must match the original run:",
            f"  run_dir: {run_dir}",
            f"  args_path: {prior_args_path}",
            "  expected (original): "
            + " ".join(
                [f"--{key}={_fmt_tristate(prior_flags.get(key))}" for key in keys]
            ),
            "  provided (resume):  "
            + " ".join(
                [f"--{key}={_fmt_tristate(new_flags.get(key))}" for key in keys]
            ),
        ]
        for key, old_v, new_v in mismatches:
            lines.append(
                f"  - {key}: original={_fmt_tristate(old_v)} new={_fmt_tristate(new_v)}"
            )
        lines.append(
            "Fix: re-run with the same flags as the original run, or start a new run without --resume."
        )
        raise ValueError("\n".join(lines))
