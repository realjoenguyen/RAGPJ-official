"""Run directory setup, args persistence, session tracking, and tutorial lookup."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import time

from gta1.vllm_utils import (
    capture_vllm_commands_for_run as _capture_vllm_commands_for_run,
    capture_vllm_full_configs as _capture_vllm_full_configs,
    copy_vllm_logs_to_run_dir as _copy_vllm_logs_to_run_dir,
    get_vllm_server_host as _get_vllm_server_host,
)
from gta1.rag_utils import build_retrieved_context_lookup, build_tutorial_lookup
from gta1.sb_dataset import is_scienceboard

logger = logging.getLogger(__name__)
SECRET_ARG_KEYS = {"vllm_planner_api_key", "vllm_judge_api_key"}
PLACEHOLDER_API_KEYS = {"", "EMPTY", "dummy-key", "dummy"}
DEFAULT_TUTORIAL_ROOT = os.path.join("OSTutorial", "human")
AI_TUTORIAL_ROOT = os.path.join("OSTutorial", "gemini")
DEFAULT_TUTORIAL_CSV = "url_by_category_all.csv"
# ScienceBoard tutorials: tutorial_scienceboard/<app, lower case>/<task id>/.
SB_TUTORIAL_CSV = "scienceboard_url_lookup.csv"
SB_TUTORIAL_ROOT = "tutorial_scienceboard"
# Pre-OSTutorial folder names, still found in old commands and resumed runs' args.
LEGACY_TUTORIAL_ROOTS = {
    "tutorial_osworld": DEFAULT_TUTORIAL_ROOT,
    "tutorial_firecrawl": DEFAULT_TUTORIAL_ROOT,
    "tutorial_osworld_gemini": AI_TUTORIAL_ROOT,
}
_RUN_ID_PREFIX_RE = re.compile(r"^run_(\d{4})_?(\d{2})_?(\d{2})@")
_RUN_ID_DATE_RE = re.compile(r"^(\d{4})_?(\d{2})_?(\d{2})@")


def normalize_run_name(run_name: str) -> str:
    """Canonicalize run ids to YYYY_MM_DD@HHMMSS... without run_."""
    text = (run_name or "").strip()
    text = _RUN_ID_PREFIX_RE.sub(r"\1_\2_\3@", text, count=1)
    text = _RUN_ID_DATE_RE.sub(r"\1_\2_\3@", text, count=1)
    return text


# ---------------------------------------------------------------------------
# Model naming (kept here to avoid pulling in heavy worker → DesktopEnv chain)
# ---------------------------------------------------------------------------

import argparse
import socket
from dataclasses import dataclass

from gta1.resume_utils import (
    is_mirror_run,
    recover_metadata_only_run_dir_from_broken_symlink,
    resolve_result_dir_path,
)

RESUME_ACTIVE_LOCK_NAME = ".resume_active.lock"
RESUME_ACTIVE_GUARD_NAME = ".resume_active.guard"
RUN_LOCK_VERSION = 2
RESUME_ARGS_REFRESH_KEYS = {
    "_gta1_explicit_options",
    "max_image_history_pixels",
    "max_image_pixels",
    "tutorial_source_type",
    "parallel_rollout",
    "parallel_rollout_max_ram",
    "gt_rollout_warm_pool",
    "gt_rollout_serial_vmstate_load",
    "gt_rollout_concurrent_vmstate_load",
    "gt_rollout_vmstate_load_stagger_s",
    "gt_rollout_vmstate_copies",
    "gt_rollout_vmstate_copy_base",
    "gt_rollout_qmp_vmstate_shm",
    "gt_rollout_qmp_vmstate_size",
    "gt_rollout_qmp_snapshot_vmstate_device",
    "singularity_local_overlay_base",
    "providers",
    "singularity_hosts",
    "provider_name",
    "num_envs",
    "path_to_vm",
    "qga_bake",
    "_provider_pool_config",
    "_provider_worker_counts",
    "_worker_providers",
    "_worker_singularity_hosts",
    "_singularity_host_worker_indices",
    "current_server",
    "batch_command_key",
    "vllm_server_commands",
    "vllm_server_configs",
    "vllm_server_host",
    "ai_tutorials_for_human_tutorial_tasks",
    "num_recent_thoughts",
    "include_old_thought",
}
RESUME_METADATA_REFRESH_KEYS = {
    "tutorial_source_type",
    "parallel_rollout",
    "parallel_rollout_max_ram",
    "providers",
    "num_envs",
    "current_server",
    "batch_command_key",
    "ai_tutorials_for_human_tutorial_tasks",
    "num_recent_thoughts",
    "include_old_thought",
}


class ResumeActiveLockError(RuntimeError):
    """Expected ownership conflict while acquiring a run resume lock."""


def _needs_tutorial_context(args) -> bool:
    return (
        getattr(args, "rag_policy", False)
        or getattr(args, "rag_judge", False)
        or (
            getattr(args, "rwom", False)
            and not getattr(args, "vanilla_policy_judge", False)
        )
    )


def tutorial_source_type_from_args(args) -> str | None:
    if not _needs_tutorial_context(args):
        return None
    if getattr(args, "ai_tutorials", False) or getattr(
        args, "ai_tutorials_for_human_tutorial_tasks", False
    ):
        return "ai_generated"
    return "human_with_url"


def ensure_tutorial_source_type(args) -> str | None:
    source_type = tutorial_source_type_from_args(args)
    setattr(args, "tutorial_source_type", source_type)
    return source_type


@dataclass(frozen=True)
class ResumeActiveLock:
    path: str
    token: str
    guard_fd: int


def _build_combined_model_name(args: argparse.Namespace) -> tuple[str, str, str]:
    """Return (combined, planner_short, grounding_short) for results paths."""
    # Get grounding model name (default from environment or hardcoded)
    grounding_model = os.environ.get("GTA1_MODEL_NAME", "inclusionAI/UI-Venus-1.5-8B")
    # Extract short name from grounding model
    #   "Salesforce/GTA1-7B-2507"                       -> "GTA1-7B"
    #   "vocaela/KV-Ground-8B-BaseGuiOwl1.5-0315"       -> "KV-Ground-8B"
    if "/" in grounding_model:
        grounding_short = grounding_model.split("/")[-1]
        # Remove version/variant suffixes: strip trailing segments that are
        # purely numeric (e.g. "-2507") or start with "Base" (e.g. "-BaseGuiOwl1.5-0315").
        parts = grounding_short.split("-")
        # Walk backwards and drop trailing junk segments
        while len(parts) > 1:
            tail = parts[-1]
            if tail.isdigit() or tail.startswith("Base"):
                parts.pop()
            else:
                break
        grounding_short = "-".join(parts)
    else:
        grounding_short = grounding_model

    # Get planner model name
    planner_model = args.planner_model

    # Create short name for planner model
    if planner_model == "o3":
        planner_short = "o3"
    elif "/" in planner_model:
        planner_short = planner_model.split("/")[-1]
    else:
        planner_short = planner_model

    return f"{planner_short}_{grounding_short}", planner_short, grounding_short


def _get_combined_model_name(args: argparse.Namespace) -> str:
    """Generate a combined model name from planner and grounding models for the results path."""
    combined, planner_short, grounding_short = _build_combined_model_name(args)
    logger.info(f"Planner short: {planner_short}, Grounding short: {grounding_short}")
    return combined


def materialize_policy_overwrite_resume_links(
    args: argparse.Namespace, run_dir: str
) -> None:
    """Seed a new policy resume dir with symlinks to completed prior task dirs."""
    if not getattr(args, "policy_overwrite", False):
        return
    resume_id = getattr(args, "resume", None)
    if not resume_id or not resume_id.strip():
        return

    from gta1.resume_utils import find_prior_args_json

    prior_args_path = find_prior_args_json(
        resume_id.strip(), getattr(args, "result_dir", "./results")
    )
    if not prior_args_path:
        raise ValueError(
            "--policy_overwrite requested, but the original resumed run directory "
            "could not be located. Refusing to fall back to the current "
            "policy-derived result path because that would treat completed tasks "
            "as unfinished.\n"
            f"  resume: {resume_id.strip()}\n"
            f"  result_dir: {getattr(args, 'result_dir', './results')}"
        )

    source_run_dir = os.path.dirname(prior_args_path)
    args._policy_overwrite_source_run_dir = source_run_dir
    if os.path.abspath(source_run_dir) == os.path.abspath(run_dir):
        logger.info(
            "--policy_overwrite: source run dir is current run dir; no symlinks needed."
        )
        return

    linked = 0
    skipped_existing = 0
    skipped_incomplete = 0
    for domain_entry in sorted(
        os.scandir(source_run_dir), key=lambda entry: entry.name
    ):
        if not domain_entry.is_dir(follow_symlinks=True):
            continue
        if domain_entry.name.startswith(".") or domain_entry.name.startswith("worker_"):
            continue
        if domain_entry.name in {"gt_rollouts", "onboard"}:
            continue
        try:
            task_entries = sorted(
                os.scandir(domain_entry.path), key=lambda entry: entry.name
            )
        except OSError:
            continue
        for task_entry in task_entries:
            if not task_entry.is_dir(follow_symlinks=True):
                continue
            result_path = os.path.join(task_entry.path, "result.txt")
            marker = _read_result_marker(result_path)
            if not marker or marker.upper() == "ERROR":
                skipped_incomplete += 1
                continue
            target_domain_dir = os.path.join(run_dir, domain_entry.name)
            target_task_dir = os.path.join(target_domain_dir, task_entry.name)
            if os.path.lexists(target_task_dir):
                skipped_existing += 1
                continue
            os.makedirs(target_domain_dir, exist_ok=True)
            os.symlink(
                os.path.abspath(task_entry.path),
                target_task_dir,
                target_is_directory=True,
            )
            linked += 1

    logger.info(
        "--policy_overwrite: linked %d completed task dir(s) from %s into %s "
        "(skipped existing=%d, incomplete/error=%d) while keeping live planner_model=%s",
        linked,
        source_run_dir,
        run_dir,
        skipped_existing,
        skipped_incomplete,
        getattr(args, "planner_model", None),
    )


def _read_result_marker(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def setup_prompts_logging(args, datetime_str: str) -> None:
    """Set up planner/judge/grounding prompt logging when --print_prompts is active."""
    if not getattr(args, "print_prompts", False):
        args.prompts_log_path = None
        # Clear sidecar so workers do not use a stale path
        sidecar = os.path.abspath(os.path.join("logs", "current_prompts_log_path.txt"))
        try:
            with open(sidecar, "w", encoding="utf-8") as f:
                f.write("")
        except OSError:
            pass
        return

    os.makedirs("logs", exist_ok=True)
    args.prompts_log_path = os.path.abspath(
        os.path.join("logs", f"normal-{datetime_str}_prompts.log")
    )
    intro = (
        "# Planner/judge/grounding prompts (unfolded) appear below once tasks run.\n"
    )
    for path in [
        args.prompts_log_path,
        os.path.abspath(os.path.join("logs", "latest_prompts.log")),
    ]:
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(intro)
        except OSError:
            pass

    sidecar = os.path.abspath(os.path.join("logs", "current_prompts_log_path.txt"))
    try:
        with open(sidecar, "w", encoding="utf-8") as f:
            f.write(args.prompts_log_path.strip() + "\n")
    except OSError:
        pass
    logger.info("Logging planner/judge/grounding prompts to %s", args.prompts_log_path)


def resolve_run_name(args, datetime_str: str) -> str:
    """Determine run_name from --resume or generate a fresh one."""
    if getattr(args, "resume", None) and args.resume.strip():
        run_name = normalize_run_name(args.resume)
        logger.info(
            "Resuming run: %s (remaining tasks run; completed successes skipped; ERROR tasks rerun)",
            run_name,
        )
    else:
        run_name = normalize_run_name(datetime_str)
        logger.info("Run name: %s", run_name)
    args.run_name = run_name
    return run_name


def setup_run_dir(args, run_name: str) -> tuple[str, str]:
    """Create the run directory and return (run_dir, path_to_args)."""
    args.result_dir = resolve_result_dir_path(args.result_dir)
    combined_model_name = _get_combined_model_name(args)
    path_to_args = os.path.join(
        args.result_dir,
        args.action_space,
        args.observation_type,
        combined_model_name,
        run_name,
        "args.json",
    )
    run_dir = os.path.dirname(path_to_args)
    if is_mirror_run(run_dir):
        # The other site owns it: its next sync would overwrite what runs here.
        raise SystemExit(
            f"{run_dir} is a copy of a run on another site "
            "(.hpc_mirror/.site2_mirror); resume it there"
        )
    _ensure_run_dir(run_dir)
    if is_mirror_run(run_dir):  # a sync installed it since the check above
        raise SystemExit(f"{run_dir} is a copy of a run on another site; resume it there")
    args.run_dir = run_dir
    # Export run_dir to shell for cleanup (avoids slow NFS find)
    run_dir_file = os.environ.get("RUN_DIR_FILE")
    if run_dir_file:
        try:
            with open(run_dir_file, "w") as f:
                f.write(run_dir)
        except OSError:
            pass
    return run_dir, path_to_args


def _is_resume_run(args) -> bool:
    return bool(getattr(args, "resume", None) and str(args.resume or "").strip())


def _read_resume_lock_payload(lock_path: str) -> dict:
    try:
        with open(lock_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _latest_open_session(run_dir: str) -> dict | None:
    sessions_file = os.path.join(run_dir, "sessions.jsonl")
    try:
        with open(sessions_file, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return None

    for line in reversed(lines):
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(row, dict) and row.get("end") is None:
            return row
    return None


def _physical_host_aliases() -> set[str]:
    aliases: set[str] = set()
    for raw in (socket.gethostname(), socket.getfqdn()):
        host = str(raw or "").strip()
        if not host:
            continue
        aliases.add(host)
        aliases.add(host.split(".", 1)[0])
    return aliases


def _pid_exists(pid: object) -> bool:
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return True
    if pid_int <= 0:
        return True
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _open_session_owner_is_stale(
    session: dict,
    args: argparse.Namespace | None = None,
) -> bool:
    del args  # Logical CURRENT_SERVER names are not local PID namespaces.
    host = str(session.get("pid_host") or session.get("host") or "").strip()
    if not host:
        return False
    host_names = {host, host.split(".", 1)[0]}
    if host_names.isdisjoint(_physical_host_aliases()):
        return False
    return not _pid_exists(session.get("pid"))


def _run_lock_payload_is_current(payload: dict) -> bool:
    try:
        return int(payload.get("lock_version")) == RUN_LOCK_VERSION
    except (TypeError, ValueError):
        return False


def _release_run_guard(guard_fd: int) -> None:
    try:
        fcntl.flock(guard_fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(guard_fd)
    except OSError:
        pass


def _write_run_lock_sentinel(lock_path: str, payload: dict, token: str) -> None:
    """Publish a complete sentinel atomically without replacing another owner."""
    tmp_path = f"{lock_path}.tmp.{token}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp_path, lock_path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _resume_active_message(
    *,
    run_dir: str,
    lock_path: str,
    payload: dict | None = None,
    session: dict | None = None,
) -> str:
    details = []
    if payload:
        host = payload.get("host")
        pid = payload.get("pid")
        session_id = payload.get("session_id")
        if host:
            details.append(f"host={host}")
        if pid:
            details.append(f"pid={pid}")
        if session_id:
            details.append(f"session_id={session_id}")
    if session:
        session_id = session.get("session_id")
        start = session.get("start")
        if session_id:
            details.append(f"open_session_id={session_id}")
        if start is not None:
            details.append(f"open_session_start={start}")

    suffix = f" ({', '.join(details)})" if details else ""
    return (
        "Refusing --resume because this run is already active. "
        f"run_dir={run_dir}; lock={lock_path}{suffix}. "
        "If this is stale, stop the old job or mark the interrupted run inactive "
        "before resuming again."
    )


def acquire_resume_lock_if_needed(args, run_dir: str) -> ResumeActiveLock | None:
    """Hold the per-run ownership lease for every fresh or resumed launch."""
    is_resume = _is_resume_run(args)
    lock_path = os.path.join(run_dir, RESUME_ACTIVE_LOCK_NAME)
    guard_path = os.path.join(run_dir, RESUME_ACTIVE_GUARD_NAME)
    guard_fd = os.open(guard_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        existing = _read_resume_lock_payload(lock_path)
        _release_run_guard(guard_fd)
        raise ResumeActiveLockError(
            _resume_active_message(
                run_dir=run_dir,
                lock_path=lock_path,
                payload=existing,
            )
        ) from None
    except BaseException:
        _release_run_guard(guard_fd)
        raise

    token = f"{time.time_ns()}-{os.getpid()}"
    payload = {
        "lock_version": RUN_LOCK_VERSION,
        "token": token,
        "pid": os.getpid(),
        "pid_host": socket.gethostname(),
        "host": (
            getattr(args, "current_server", "")
            or os.environ.get("CURRENT_SERVER", "").strip()
            or socket.gethostname()
        ),
        "run_name": getattr(args, "run_name", ""),
        "resume": getattr(args, "resume", ""),
        "session_id": (os.environ.get("OSWORLD_RUN_SESSION_ID") or "").strip(),
        "started_at": time.time(),
    }

    if os.path.lexists(lock_path):
        existing = _read_resume_lock_payload(lock_path)
        if not (
            _run_lock_payload_is_current(existing)
            or _open_session_owner_is_stale(existing, args)
        ):
            _release_run_guard(guard_fd)
            raise ResumeActiveLockError(
                _resume_active_message(
                    run_dir=run_dir,
                    lock_path=lock_path,
                    payload=existing,
                )
            )
        try:
            os.remove(lock_path)
            logger.warning(
                "Reclaimed stale run lock: path=%s session_id=%s host=%s pid=%s",
                lock_path,
                existing.get("session_id"),
                existing.get("pid_host") or existing.get("host"),
                existing.get("pid"),
            )
        except FileNotFoundError:
            pass
        except OSError:
            _release_run_guard(guard_fd)
            raise

    try:
        _write_run_lock_sentinel(lock_path, payload, token)
    except FileExistsError:
        existing = _read_resume_lock_payload(lock_path)
        _release_run_guard(guard_fd)
        raise ResumeActiveLockError(
            _resume_active_message(
                run_dir=run_dir,
                lock_path=lock_path,
                payload=existing,
            )
        ) from None
    except BaseException:
        _release_run_guard(guard_fd)
        raise

    lock = ResumeActiveLock(path=lock_path, token=token, guard_fd=guard_fd)
    open_session = _latest_open_session(run_dir) if is_resume else None
    if open_session is not None:
        if _run_lock_payload_is_current(open_session) or _open_session_owner_is_stale(
            open_session, args
        ):
            from gta1.session_cleanup import close_open_session

            session_id = str(open_session.get("session_id") or "").strip()
            if close_open_session(run_dir, session_id=session_id):
                logger.warning(
                    "Closed stale open session before resume: run_dir=%s session_id=%s host=%s pid=%s lock_version=%s",
                    run_dir,
                    session_id or "<latest>",
                    open_session.get("pid_host") or open_session.get("host"),
                    open_session.get("pid"),
                    open_session.get("lock_version"),
                )
            else:
                release_resume_lock(lock)
                raise ResumeActiveLockError(
                    _resume_active_message(
                        run_dir=run_dir,
                        lock_path=lock_path,
                        session=open_session,
                    )
                )
        else:
            release_resume_lock(lock)
            raise ResumeActiveLockError(
                _resume_active_message(
                    run_dir=run_dir,
                    lock_path=lock_path,
                    session=open_session,
                )
            )

    args._resume_lock_path = lock.path
    args._resume_lock_token = lock.token
    logger.info("Acquired run ownership lock: %s", lock.path)
    return lock


def release_resume_lock(lock: ResumeActiveLock | None) -> bool:
    """Release the ownership lease and remove only this owner's sentinel."""
    if lock is None:
        return False
    removed = False
    try:
        payload = _read_resume_lock_payload(lock.path)
        if payload.get("token") == lock.token:
            try:
                os.remove(lock.path)
                logger.info("Released run ownership lock: %s", lock.path)
                removed = True
            except OSError:
                pass
    finally:
        _release_run_guard(lock.guard_fd)
    return removed


def _ensure_run_dir(run_dir: str) -> None:
    """Ensure run_dir is writable, replacing unusable broken symlinks safely."""
    recovered = recover_metadata_only_run_dir_from_broken_symlink(run_dir)
    if recovered:
        logger.warning(
            "Run dir %s was a metadata-only local directory; restored saved "
            "scratch symlink to %s.",
            run_dir,
            recovered,
        )
        return
    for attempt in range(8):
        if os.path.isdir(run_dir):
            return
        if os.path.islink(run_dir):
            target = os.readlink(run_dir)
            target_path = (
                target
                if os.path.isabs(target)
                else os.path.join(os.path.dirname(run_dir), target)
            )
            if os.path.isdir(target_path):
                return
            if attempt < 7:
                time.sleep(min(1.0, 0.2 * (attempt + 1)))
                continue
            backup = f"{run_dir}.broken-symlink.{os.getpid()}"
            suffix = 1
            while os.path.lexists(backup):
                backup = f"{run_dir}.broken-symlink.{os.getpid()}.{suffix}"
                suffix += 1
            os.rename(run_dir, backup)
            logger.warning(
                "Run dir symlink %s points to unavailable target %s; moved it to %s "
                "and creating a local run dir.",
                run_dir,
                target,
                backup,
            )
            break
        try:
            os.makedirs(run_dir, exist_ok=True)
            return
        except FileExistsError:
            if os.path.isdir(run_dir):
                return
            if not os.path.islink(run_dir):
                raise
        except FileNotFoundError:
            if attempt == 7:
                raise
        time.sleep(min(1.0, 0.2 * (attempt + 1)))

    os.makedirs(run_dir, exist_ok=True)


def capture_server_info(args) -> None:
    """Populate args with current_server, vLLM commands, configs, and server host."""
    args.current_server = (
        os.environ.get("CURRENT_SERVER", "").strip()
        or __import__("socket").gethostname()
    )
    logger.info("Current server (execution host for monitor): %s", args.current_server)
    args.batch_command_key = os.environ.get("OSWORLD_BATCH_COMMAND_KEY", "").strip()
    if args.batch_command_key:
        logger.info("Batch COMMANDS_DICT key: %s", args.batch_command_key)

    # AWS instance type
    args.aws_instance_type = os.getenv("AWS_INSTANCE_TYPE", "t3.xlarge")
    logger.info("AWS Instance Type: %s", args.aws_instance_type)

    # vLLM server commands
    try:
        vllm_cmds = _capture_vllm_commands_for_run(args)
        args.vllm_server_commands = vllm_cmds or {}
        if vllm_cmds:
            logger.info("Captured vLLM server command(s): %s", list(vllm_cmds.keys()))
    except Exception as e:
        logger.warning("Could not capture vLLM server commands: %s", e)
        args.vllm_server_commands = {}

    # vLLM full configs
    try:
        vllm_cfgs = _capture_vllm_full_configs(args)
        args.vllm_server_configs = vllm_cfgs or {}
        if vllm_cfgs:
            logger.info(
                "Captured full vLLM server config(s): %s", list(vllm_cfgs.keys())
            )
        else:
            logger.info("No vLLM server configs found in .vllm_server_configs/")
    except Exception as e:
        logger.warning("Could not capture vLLM server configs: %s", e)
        args.vllm_server_configs = {}

    # vLLM server host
    try:
        args.vllm_server_host = _get_vllm_server_host(args) or ""
        if args.vllm_server_host:
            logger.info("vLLM server host: %s", args.vllm_server_host)
    except Exception as e:
        logger.warning("Could not determine vLLM server host: %s", e)
        args.vllm_server_host = ""


def _serializable_args(args) -> dict:
    ensure_tutorial_source_type(args)
    out = {}
    for k, v in vars(args).items():
        if k in SECRET_ARG_KEYS and str(v or "") not in PLACEHOLDER_API_KEYS:
            out[k] = "<redacted>"
            continue
        try:
            json.dumps(v)
            out[k] = v
        except (TypeError, ValueError):
            out[k] = str(v)
    return out


def _merge_json_file(
    path: str,
    updates: dict,
    *,
    indent: int,
    remove_keys: set[str] | None = None,
) -> bool:
    if not updates:
        return True
    try:
        with open(path, "r", encoding="utf-8") as f:
            existing = json.load(f)
    except Exception as e:
        logger.warning("Could not read existing JSON for update at %s: %s", path, e)
        return False
    if not isinstance(existing, dict):
        logger.warning("Could not update non-object JSON at %s", path)
        return False

    changed = False
    for key in remove_keys or set():
        if key in existing:
            del existing[key]
            changed = True
    for key, value in updates.items():
        if existing.get(key) != value:
            existing[key] = value
            changed = True
    if not changed:
        return True
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=indent)
    except Exception as e:
        logger.warning("Could not write updated JSON at %s: %s", path, e)
        return False
    return True


def _refresh_resume_args_json(args, path_to_args: str) -> bool:
    serializable = _serializable_args(args)
    updates = {
        key: serializable[key]
        for key in RESUME_ARGS_REFRESH_KEYS
        if key in serializable
    }
    remove_keys = {"qga_bake"} if "qga_bake" not in serializable else set()
    return _merge_json_file(
        path_to_args,
        updates,
        indent=4,
        remove_keys=remove_keys,
    )


def save_args_json(args, path_to_args: str) -> None:
    """Write args.json to disk."""

    try:
        with open(path_to_args, "w", encoding="utf-8") as f:
            json.dump(_serializable_args(args), f, indent=4)
    except Exception as e:
        logger.warning("Could not write args.json: %s", e)


def _run_metadata_payload(args) -> dict:
    ensure_tutorial_source_type(args)
    return {
        "tutorial_source_type": getattr(args, "tutorial_source_type", None),
        "tutorial_model": getattr(args, "tutorial_model", None),
        "rag_policy": getattr(args, "rag_policy", None),
        "rag_judge": getattr(args, "rag_judge", None),
        "ai_tutorials": getattr(args, "ai_tutorials", None),
        "ai_tutorials_for_human_tutorial_tasks": getattr(
            args, "ai_tutorials_for_human_tutorial_tasks", None
        ),
        "policy_only": getattr(args, "policy_only", None),
        "policy_judge": getattr(args, "policy_judge", None),
        "rwom": getattr(args, "rwom", None),
        "webdreamer": getattr(args, "webdreamer", None),
        "parallel_rollout": getattr(args, "parallel_rollout", None),
        "parallel_rollout_max_ram": getattr(args, "parallel_rollout_max_ram", None),
        "providers": getattr(args, "providers", None),
        "num_envs": getattr(args, "num_envs", None),
        "max_image_history_length": getattr(args, "max_image_history_length", None),
        "num_recent_thoughts": getattr(args, "num_recent_thoughts", None),
        "include_old_thought": getattr(args, "include_old_thought", None),
        "add_fail_done": getattr(args, "add_fail_done", None),
        "preground_candidates": getattr(args, "preground_candidates", None),
        "current_server": args.current_server,
        "batch_command_key": getattr(args, "batch_command_key", ""),
    }


def save_run_metadata(args, run_dir: str) -> None:
    """Write minimal run_metadata.json for monitor fallback."""
    path = os.path.join(run_dir, "run_metadata.json")
    try:
        meta = _run_metadata_payload(args)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
    except Exception as e:
        logger.warning("Could not write run_metadata.json: %s", e)


def _refresh_resume_run_metadata(args, metadata_path: str) -> bool:
    payload = _run_metadata_payload(args)
    updates = {
        key: payload[key] for key in RESUME_METADATA_REFRESH_KEYS if key in payload
    }
    return _merge_json_file(metadata_path, updates, indent=2)


def save_run_identity_files(args, path_to_args: str, run_dir: str) -> None:
    """Persist run identity metadata without clobbering originals on resume."""
    is_resume = bool(getattr(args, "resume", None) and str(args.resume or "").strip())
    metadata_path = os.path.join(run_dir, "run_metadata.json")

    if is_resume and os.path.exists(path_to_args):
        if _refresh_resume_args_json(args, path_to_args):
            logger.info(
                "Refreshed launch-control fields in args.json for resumed run: %s",
                path_to_args,
            )
        else:
            logger.info(
                "Preserving existing args.json for resumed run: %s", path_to_args
            )
    else:
        save_args_json(args, path_to_args)

    if is_resume and os.path.exists(metadata_path):
        if _refresh_resume_run_metadata(args, metadata_path):
            logger.info(
                "Refreshed launch-control fields in run_metadata.json for resumed run: %s",
                metadata_path,
            )
        else:
            logger.info(
                "Preserving existing run_metadata.json for resumed run: %s",
                metadata_path,
            )
    else:
        save_run_metadata(args, run_dir)

    # save_args_json swallows write errors. Without args.json the batch
    # expander cannot count this run, so keep the claim in that case.
    if os.path.exists(path_to_args):
        release_nums_claim()


def release_nums_claim() -> None:
    """Drop the batch runner's --nums reservation for this launch.

    The batch runner files a claim before exec so concurrent runners on other
    hosts count this launch against --nums while it is still starting. Once
    args.json exists the run itself is countable, so the claim must go.
    """
    claim_path = os.environ.pop("OSWORLD_NUMS_CLAIM", "").strip()
    if not claim_path:
        return
    try:
        os.remove(claim_path)
    except OSError:
        pass


def clear_worker_task_files(run_dir: str) -> None:
    """Remove stale worker_*_task.json so monitor shows 0 active."""
    import glob as _glob

    for _f in _glob.glob(os.path.join(run_dir, "worker_*_task.json")):
        try:
            os.remove(_f)
        except OSError:
            pass


def write_run_start_timestamp(args, run_dir: str) -> None:
    """Persist run start time (skip on resume to preserve original)."""
    run_start_file = os.path.join(run_dir, "run_start_timestamp.txt")
    is_resume = bool(getattr(args, "resume", None) and (args.resume or "").strip())
    if not is_resume and not os.path.exists(run_start_file):
        try:
            with open(run_start_file, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
        except Exception as e:
            logger.warning("Could not write run_start_timestamp.txt: %s", e)


def record_session_start(run_dir: str) -> float:
    """Append session start to sessions.jsonl. Returns the start timestamp."""
    session_start = time.time()
    sessions_file = os.path.join(run_dir, "sessions.jsonl")
    record = {
        "lock_version": RUN_LOCK_VERSION,
        "start": session_start,
        "end": None,
        "host": os.environ.get("CURRENT_SERVER", "").strip() or socket.gethostname(),
        "pid_host": socket.gethostname(),
        "pid": os.getpid(),
    }
    session_id = (os.environ.get("OSWORLD_RUN_SESSION_ID") or "").strip()
    if session_id:
        record["session_id"] = session_id
    try:
        with open(sessions_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        logger.info("Session start recorded in %s", sessions_file)
    except Exception as e:
        logger.warning("Could not write session start: %s", e)
    return session_start


def _resolve_tutorial_root(args) -> str:
    raw_root = (
        getattr(
            args,
            "tutorial_osworld_dir",
            getattr(args, "tutorial_firecrawl_dir", ""),
        )
        or DEFAULT_TUTORIAL_ROOT
    )

    normalized = os.path.normpath(str(raw_root))
    legacy = LEGACY_TUTORIAL_ROOTS.get(os.path.basename(normalized))
    if legacy and not os.path.isdir(normalized):
        raw_root = os.path.join(os.path.dirname(normalized), legacy)
        normalized = os.path.normpath(raw_root)
        args.tutorial_osworld_dir = raw_root

    if getattr(args, "ai_tutorials", False):
        if normalized in {"", "."}:
            raw_root = AI_TUTORIAL_ROOT
        elif normalized == DEFAULT_TUTORIAL_ROOT or normalized.endswith(
            os.sep + DEFAULT_TUTORIAL_ROOT
        ):
            raw_root = normalized[: -len(DEFAULT_TUTORIAL_ROOT)] + AI_TUTORIAL_ROOT
        args.tutorial_osworld_dir = raw_root

    return os.path.abspath(str(raw_root))


def copy_vllm_logs(args, run_dir: str) -> None:
    """Copy vLLM server log files into the run directory."""
    try:
        _copy_vllm_logs_to_run_dir(args, run_dir)
    except Exception as e:
        logger.warning("Could not copy vLLM logs to run dir: %s", e)


def setup_tutorial_lookup(args, tasks_to_run: dict) -> dict:
    """Build tutorial lookup. Returns tasks_to_run unchanged."""
    if not _needs_tutorial_context(args):
        args.tutorial_lookup = {}
        args.retrieved_context_lookup = {}
        return tasks_to_run

    retrieved_context_path = os.path.abspath(
        getattr(args, "retrieved_context_jsonl", "") or ""
    )
    max_images = getattr(args, "retrieved_context_max_images", 32)
    if retrieved_context_path:
        args.retrieved_context_lookup = build_retrieved_context_lookup(
            retrieved_context_path,
            max_images=max_images,
        )
        logger.info(
            "Retrieved RAG lookup: loaded %d task contexts (JSONL=%s)",
            len(args.retrieved_context_lookup),
            retrieved_context_path,
        )
    else:
        args.retrieved_context_lookup = {}

    sb = is_scienceboard(args)
    if sb and args.tutorial_csv == DEFAULT_TUTORIAL_CSV:
        args.tutorial_csv = SB_TUTORIAL_CSV
    if sb and os.path.normpath(args.tutorial_osworld_dir or DEFAULT_TUTORIAL_ROOT) == DEFAULT_TUTORIAL_ROOT:
        args.tutorial_osworld_dir = SB_TUTORIAL_ROOT

    csv_path = os.path.abspath(args.tutorial_csv)
    tutorial_root = _resolve_tutorial_root(args)
    args.tutorial_lookup = build_tutorial_lookup(csv_path, tutorial_root)
    if sb:
        # The CSV's categories are lower case; task domains are app names (ChimeraX).
        app_by_lower = {domain.lower(): domain for domain in tasks_to_run}
        args.tutorial_lookup = {
            (app_by_lower.get(cat, cat), tid): entry
            for (cat, tid), entry in args.tutorial_lookup.items()
        }
    logger.info(
        "Tutorial lookup: loaded %d tutorial paths (CSV=%s, root=%s)",
        len(args.tutorial_lookup),
        csv_path,
        tutorial_root,
    )
    tasks_with_tutorial = set(args.tutorial_lookup.keys())

    if not _needs_tutorial_context(args):
        args.tutorial_lookup = {}

    return tasks_to_run
