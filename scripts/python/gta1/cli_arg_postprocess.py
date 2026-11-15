"""Post-parse setup and validation for run_multienv_gta1 CLI args."""

from __future__ import annotations

import argparse
import logging
import math
import os
import subprocess

from desktop_env.qga_policy import disable_qga_control_plane_for_normal_vm
from gta1.preflight import (
    VM_WEIGHT_ENV,
    check_ssh_host_reachable as _check_ssh_host_reachable,
    docker_host_running_container_count as _docker_host_running_container_count,
    docker_local_kvm_status as _docker_local_kvm_status,
    docker_remote_kvm_status as _docker_remote_kvm_status,
    singularity_host_max_vms as _singularity_host_max_vms,
    singularity_host_running_vm_count as _singularity_host_running_vm_count,
)
from gta1.mode_defaults import apply_mode_defaults


_TRUE_VALUES = {"1", "true", "yes", "on"}
DEEPINFRA_DEFAULT_BASE_URL = "https://api.deepinfra.com/v1/openai"
DEEPINFRA_DEFAULT_PLANNER_MODEL = "Qwen/Qwen3-VL-30B-A3B-Instruct"
HUMAN_TUTORIAL_TASK_IDS_FILE = "OSTutorial/task_lists/tasks_with_human_tutorials.txt"
# Pre-OSTutorial name, still in old commands and resumed runs' args.
LEGACY_HUMAN_TUTORIAL_TASK_IDS_FILE = "tasks_with_human_tutorials.txt"
_GT_ROLLOUT_TRANSPORT_ENV = (
    "OSWORLD_SAVE_INIT_STATE",
    "OSWORLD_QMP_SNAPSHOTS",
    "GT_ROLLOUT_AUTO_STAGGER_SECONDS",
    "GT_ROLLOUT_WARM_POOL",
    "GT_ROLLOUT_VMSTATE_LOAD_STAGGER_S",
    "GT_ROLLOUT_SERIAL_VMSTATE_LOAD",
    "GT_ROLLOUT_CONCURRENT_VMSTATE_LOAD",
    "GT_ROLLOUT_VMSTATE_COPIES",
    "GT_ROLLOUT_VMSTATE_COPY_BASE",
    "SINGULARITY_LOCAL_OVERLAY_BASE",
    "OSWORLD_QMP_VMSTATE_SHM",
    "OSWORLD_QMP_VMSTATE_SIZE",
    "OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE",
)
_GT_ROLLOUT_MODE_ARG_FIELDS = {
    "gt_rollout_save_init_state",
    "gt_rollout_qmp_snapshots",
    "gt_rollout_auto_stagger_seconds",
    "gt_rollout_warm_pool",
    "gt_rollout_vmstate_load_stagger_s",
    "gt_rollout_serial_vmstate_load",
    "gt_rollout_concurrent_vmstate_load",
    "gt_rollout_vmstate_copies",
    "gt_rollout_vmstate_copy_base",
    "singularity_local_overlay_base",
    "gt_rollout_qmp_vmstate_shm",
    "gt_rollout_qmp_vmstate_size",
    "gt_rollout_qmp_snapshot_vmstate_device",
}


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUE_VALUES


def _env_enabled(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", "n"}


def _vmstate_copies_enabled() -> bool:
    mode = os.environ.get("GT_ROLLOUT_VMSTATE_COPIES", "").strip().lower()
    mode = mode.replace("-", "_")
    return mode in {"1", "true", "yes", "on", "per_candidate", "candidates"}


def _local_kvm_status() -> tuple[bool, str]:
    if not os.path.exists("/dev/kvm"):
        return False, "/dev/kvm not found on local host"
    if not os.access("/dev/kvm", os.W_OK):
        return False, "/dev/kvm is not writable on local host"
    return True, ""


def _remote_kvm_status(ssh_target: str) -> tuple[bool, str]:
    try:
        probe = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                ssh_target,
                "test -e /dev/kvm && test -w /dev/kvm",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return False, "ssh probe timed out while checking /dev/kvm"
    except OSError as e:
        return False, str(e)

    if probe.returncode == 0:
        return True, ""

    detail = (
        probe.stderr or probe.stdout or f"ssh returned {probe.returncode}"
    ).strip()
    return False, detail or "remote /dev/kvm missing or not writable"


def _env_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUE_VALUES


def _clear_gt_rollout_transport_env() -> None:
    for name in _GT_ROLLOUT_TRANSPORT_ENV:
        os.environ.pop(name, None)


def _ensure_gt_rollout_mode_args(args: argparse.Namespace) -> None:
    if getattr(args, "parallel_rollout_max_ram", False):
        setattr(args, "parallel_rollout", True)
    missing = {name for name in _GT_ROLLOUT_MODE_ARG_FIELDS if not hasattr(args, name)}
    if missing:
        apply_mode_defaults(args, fields=missing)


def _set_env_bool(name: str, value, *, emit_false: bool = True) -> None:
    if value is None:
        return
    if not bool(value) and not emit_false:
        return
    os.environ[name] = "1" if bool(value) else "0"


def _set_env_value(name: str, value) -> None:
    if value is None:
        return
    text = str(value)
    if text == "":
        return
    os.environ[name] = text


def _configure_structured_output_env(args: argparse.Namespace) -> None:
    """Bridge the user-facing CLI flag to the env gate used by worker code."""
    cli_value = getattr(args, "structured_output", None)
    if cli_value is True:
        os.environ["GTA1_STRUCTURED_POLICY"] = "1"
        args.structured_output = True
    elif cli_value is False:
        if "GTA1_STRUCTURED_POLICY" in os.environ:
            os.environ["GTA1_STRUCTURED_POLICY"] = "0"
        args.structured_output = False
    else:
        if "GTA1_STRUCTURED_POLICY" in os.environ:
            args.structured_output = _env_true("GTA1_STRUCTURED_POLICY")
        else:
            os.environ["GTA1_STRUCTURED_POLICY"] = "1"
            args.structured_output = True
    # Persisted in args.json so result tables can tell R-WoM runs with the
    # per-candidate thought policy (GTA1AgentRWoM, structured only) from older
    # shared-thought runs.
    args.policy_thought_format = (
        "per_candidate"
        if getattr(args, "rwom", False) and args.structured_output
        else "shared"
    )


def _configure_cpu_cores_env_default(args: argparse.Namespace) -> None:
    """Default every run to 2 vCPUs unless the shell explicitly overrides it."""
    os.environ.setdefault("CPU_CORES", "2")


def _apply_ai_tutorials_for_human_tutorial_tasks(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
) -> None:
    if not getattr(args, "ai_tutorials_for_human_tutorial_tasks", False):
        return

    if getattr(args, "task_id", None):
        parser.error(
            "--ai_tutorials_for_human_tutorial_tasks cannot be combined with --task_id"
        )

    task_ids = getattr(args, "task_ids", None)
    if task_ids not in (
        None,
        [HUMAN_TUTORIAL_TASK_IDS_FILE],
        [LEGACY_HUMAN_TUTORIAL_TASK_IDS_FILE],
    ):
        parser.error(
            "--ai_tutorials_for_human_tutorial_tasks is a shortcut for "
            f"--ai_tutorials --task_ids {HUMAN_TUTORIAL_TASK_IDS_FILE}; "
            "do not combine it with a different --task_ids value."
        )

    args.ai_tutorials = True
    args.task_ids = [HUMAN_TUTORIAL_TASK_IDS_FILE]


def _configure_deepinfra_defaults(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    """Apply DeepInfra's OpenAI-compatible planner defaults."""
    if not getattr(args, "deepinfra", False):
        return

    args.use_vllm_planner = True
    if not getattr(args, "vllm_planner_base_url", None):
        args.vllm_planner_base_url = os.environ.get(
            "DEEPINFRA_BASE_URL", DEEPINFRA_DEFAULT_BASE_URL
        )

    if getattr(args, "planner_model", None) == parser.get_default("planner_model"):
        args.planner_model = os.environ.get(
            "DEEPINFRA_MODEL", DEEPINFRA_DEFAULT_PLANNER_MODEL
        )

    if not getattr(args, "vllm_planner_api_key", None):
        args.vllm_planner_api_key = os.environ.get("DEEPINFRA_API_KEY")
    if not getattr(args, "vllm_planner_api_key", None):
        parser.error(
            "--deepinfra requires DEEPINFRA_API_KEY or --vllm_planner_api_key."
        )


def _refresh_worker_layout(args: argparse.Namespace) -> None:
    worker_providers = list(getattr(args, "_worker_providers", []))
    worker_hosts = getattr(args, "_worker_singularity_hosts", None)
    provider_counts: dict[str, int] = {}
    for i, prov in enumerate(worker_providers):
        label = prov
        if (
            prov == "singularity"
            and worker_hosts is not None
            and i < len(worker_hosts)
            and worker_hosts[i]
        ):
            label = worker_hosts[i]
        provider_counts[label] = provider_counts.get(label, 0) + 1
    args._provider_worker_counts = provider_counts
    args.num_envs = len(worker_providers)
    if worker_providers:
        args.provider_name = worker_providers[0]
    if worker_hosts is not None:
        host_worker_indices: dict[str, list[int]] = {}
        host_counts: dict[str, int] = {}
        host_order: list[str] = []
        for new_i, host in enumerate(worker_hosts):
            if host is None:
                continue
            host_worker_indices.setdefault(host, []).append(new_i)
            if host not in host_counts:
                host_counts[host] = 0
                host_order.append(host)
            host_counts[host] += 1
        args._singularity_host_worker_indices = host_worker_indices
        if getattr(args, "singularity_hosts", None) is not None:
            args.singularity_hosts = [
                f"{host}:{host_counts[host]}" for host in host_order
            ]


def _prune_provider_pool_config(args: argparse.Namespace) -> None:
    entries = getattr(args, "_provider_pool_config", None)
    if not entries:
        return

    worker_providers = list(getattr(args, "_worker_providers", []))
    worker_hosts = getattr(args, "_worker_singularity_hosts", None)
    active_keys = set()
    for i, prov in enumerate(worker_providers):
        host = None
        if prov == "singularity" and worker_hosts is not None and i < len(worker_hosts):
            host = worker_hosts[i]
        active_keys.add((prov, host))

    args._provider_pool_config = [
        entry
        for entry in entries
        if (entry.get("provider"), entry.get("host")) in active_keys
    ]


def _filter_workers(args: argparse.Namespace, keep_indices: list[int]) -> None:
    if not hasattr(args, "_worker_providers"):
        return
    args._worker_providers = [args._worker_providers[i] for i in keep_indices]
    if getattr(args, "_worker_singularity_hosts", None) is not None:
        args._worker_singularity_hosts = [
            args._worker_singularity_hosts[i] for i in keep_indices
        ]
    _refresh_worker_layout(args)
    _prune_provider_pool_config(args)


def _restore_resume_defaults(parser: argparse.ArgumentParser) -> set[str]:
    # --resume: auto-restore all args from the prior run so the user doesn't
    # have to re-specify every flag.  We pre-parse just --resume and
    # --result_dir, find the prior args.json, and call set_defaults() so any
    # flag the user does supply on the command line still overrides the restore.
    _pre = argparse.ArgumentParser(add_help=False)
    _pre.add_argument("--resume", type=str, default=None)
    _pre.add_argument("--result_dir", type=str, default="./results/OSWorld")
    _pre_args, _ = _pre.parse_known_args()
    restored_history_options: set[str] = set()
    if _pre_args.resume and _pre_args.resume.strip():
        from gta1.resume_utils import load_prior_args_for_restore as _load_prior

        _prior = _load_prior(_pre_args.resume.strip(), _pre_args.result_dir)
        if _prior:
            if (
                _prior.get("rwom")
                and "rollout_steps" in _prior
                and _prior.get("rollout_steps") is not None
            ):
                _prior["rollout_horizon"] = _prior["rollout_steps"]
            elif (
                _prior.get("rwom")
                and "rollout_steps" in _prior
                and _prior.get("rollout_horizon") == 1
            ):
                _prior["rollout_horizon"] = None
            _prior.pop("rollout_steps", None)
            if "rollout_depth" in _prior and "rollout_horizon" not in _prior:
                _prior["rollout_horizon"] = _prior["rollout_depth"]
            _prior.pop("rollout_depth", None)
            parser.set_defaults(**_prior)
            restored_history_options = {
                name
                for name in ("num_recent_thoughts", "include_old_thought")
                if name in _prior
            }
        else:
            import logging as _logging

            _logging.getLogger(__name__).warning(
                "--resume: could not find prior args.json for '%s' under '%s'; "
                "proceeding with command-line args only.",
                _pre_args.resume.strip(),
                _pre_args.result_dir,
            )
    return restored_history_options


def _configure_gt_rollout_env_defaults(args: argparse.Namespace) -> None:
    if not getattr(args, "gt_rollout", False):
        return
    _ensure_gt_rollout_mode_args(args)
    _clear_gt_rollout_transport_env()
    os.environ["OSWORLD_GT_ROLLOUT_ACTIVE"] = "1"
    os.environ.setdefault("CPU_CORES", "2")

    _set_env_bool(
        "OSWORLD_SAVE_INIT_STATE", getattr(args, "gt_rollout_save_init_state", None)
    )
    _set_env_bool(
        "OSWORLD_QMP_SNAPSHOTS", getattr(args, "gt_rollout_qmp_snapshots", None)
    )
    _set_env_value(
        "GT_ROLLOUT_AUTO_STAGGER_SECONDS",
        getattr(args, "gt_rollout_auto_stagger_seconds", None),
    )

    if getattr(args, "parallel_rollout", False):
        _set_env_bool(
            "GT_ROLLOUT_WARM_POOL",
            getattr(args, "gt_rollout_warm_pool", None),
            emit_false=False,
        )
        _set_env_value(
            "GT_ROLLOUT_VMSTATE_LOAD_STAGGER_S",
            getattr(args, "gt_rollout_vmstate_load_stagger_s", None),
        )
        _set_env_bool(
            "GT_ROLLOUT_SERIAL_VMSTATE_LOAD",
            getattr(args, "gt_rollout_serial_vmstate_load", None),
            emit_false=False,
        )
        _set_env_bool(
            "GT_ROLLOUT_CONCURRENT_VMSTATE_LOAD",
            getattr(args, "gt_rollout_concurrent_vmstate_load", None),
            emit_false=False,
        )
        _set_env_value(
            "GT_ROLLOUT_VMSTATE_COPIES",
            getattr(args, "gt_rollout_vmstate_copies", None),
        )
        _set_env_value(
            "GT_ROLLOUT_VMSTATE_COPY_BASE",
            getattr(args, "gt_rollout_vmstate_copy_base", None),
        )
        _set_env_value(
            "SINGULARITY_LOCAL_OVERLAY_BASE",
            getattr(args, "singularity_local_overlay_base", None),
        )
        _set_env_bool(
            "OSWORLD_QMP_VMSTATE_SHM",
            getattr(args, "gt_rollout_qmp_vmstate_shm", None),
            emit_false=False,
        )
        _set_env_value(
            "OSWORLD_QMP_VMSTATE_SIZE",
            getattr(args, "gt_rollout_qmp_vmstate_size", None),
        )
        _set_env_value(
            "OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE",
            getattr(args, "gt_rollout_qmp_snapshot_vmstate_device", None),
        )
    if os.environ.get("OSWORLD_QMP_SNAPSHOTS", "1") != "0":
        qga_enabled = os.environ.get("OSWORLD_ENABLE_QGA", "1").strip().lower()
        if qga_enabled not in {"0", "false", "no", "off"}:
            os.environ.setdefault("OSWORLD_ENABLE_QGA", "1")
            os.environ.setdefault("OSWORLD_QGA_HOT_PATH", "1")
            os.environ.setdefault("OSWORLD_QGA_EXECUTE_FIRST", "1")
            os.environ.setdefault("OSWORLD_QGA_STRICT", "1")
            os.environ.setdefault("OSWORLD_CPLUS_HOST_HEALTH_FIRST", "1")
            os.environ.setdefault("OSWORLD_QEMU_SCREENSHOT", "1")
            os.environ.setdefault("OSWORLD_QEMU_SCREENSHOT_ROLLOUT", "1")
            os.environ.setdefault("OSWORLD_QEMU_SCREENSHOT_STRICT", "1")
            os.environ.setdefault("GUEST_SSH_DIAG_IN_QGA_HOT_PATH", "0")


def _configure_singularity_control_plane_env_defaults(args: argparse.Namespace) -> None:
    """Keep normal VM runs on the Flask/DesktopEnv server control path."""
    if getattr(args, "gt_rollout", False):
        return
    disable_qga_control_plane_for_normal_vm()


def _parallel_rollout_vm_multiplier(args: argparse.Namespace) -> int:
    if not (
        getattr(args, "gt_rollout", False) and getattr(args, "parallel_rollout", False)
    ):
        return 1
    try:
        num_actions = int(getattr(args, "n_proposed_actions", 3) or 3)
    except (TypeError, ValueError):
        num_actions = 3
    return max(1, num_actions) + 1


def _positive_rollout_horizon(value, parser: argparse.ArgumentParser) -> int:
    try:
        horizon = int(value)
    except (TypeError, ValueError):
        parser.error(f"rollout_horizon must be a positive integer, got {value!r}")
    if horizon < 1:
        parser.error(f"rollout_horizon must be >= 1, got {horizon}")
    return horizon


def _materialize_rollout_horizon(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    """Store the effective rollout horizon in args for run metadata."""
    current = getattr(args, "rollout_horizon", None)
    if current is not None:
        args.rollout_horizon = _positive_rollout_horizon(current, parser)
        return

    try:
        apply_mode_defaults(args, fields={"rollout_horizon"})
    except ValueError as exc:
        parser.error(str(exc))
    if getattr(args, "rollout_horizon", None) is not None:
        args.rollout_horizon = _positive_rollout_horizon(args.rollout_horizon, parser)


def _normalize_local_vm_client_password(args: argparse.Namespace) -> None:
    # Docker and Singularity use the same VM image; guest sudo password is
    # "password" per desktop_env/server/README.md.
    if (
        args.provider_name in ("docker", "singularity")
        and args.client_password == "osworld-public-evaluation"
    ):
        args.client_password = "password"


def _configure_provider_pool(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    # --providers: static worker split (e.g. --providers local:5 docker:10 vmhost1:15)
    # Names not in the valid provider set (local, vmhost1, gpu-node11, etc.) are treated
    # as singularity host shorthands. Each worker stays assigned to one configured
    # provider; assignments are interleaved so every provider starts early.
    from gta1.provider_pool import resolve_provider_from_name

    # Workers and their base QEMUs inherit this; the pool admits each base VM
    # as 1 + candidates and the host count weighs its QEMU the same. Set even
    # without --providers, since the candidates always launch with weight 0.
    _parallel_vm_multiplier = _parallel_rollout_vm_multiplier(args)
    if _parallel_vm_multiplier > 1:
        os.environ[VM_WEIGHT_ENV] = str(_parallel_vm_multiplier)
    else:
        os.environ.pop(VM_WEIGHT_ENV, None)

    if args.providers:
        _provider_pool_config = []
        _provider_counts = {}
        _total_workers = 0
        _total_pool_capacity = 0
        for spec in args.providers:
            if ":" not in spec:
                parser.error(
                    f"Invalid --providers format: '{spec}'. Expected 'name:count' (e.g. local:5 docker:10 vmhost1:15)"
                )
            name, count_str = spec.split(":", 1)
            count = int(count_str.strip())
            if count <= 0:
                parser.error(
                    f"Provider count must be positive, got {count} for '{name}'"
                )
            prov, host = resolve_provider_from_name(name)
            entry = {"provider": prov, "host": host, "max": count}
            # overlap_post_task needs spare provider-pool headroom for a fresh
            # prefetched VM while the previous task is still finishing post-task.
            # Keep worker count at local:N, but allow the local singularity slot
            # to momentarily host up to floor(1.5x) VMs (the shell preflight
            # already enforces the same RAM multiplier).
            # Docker and remote singularity (vmhost1) have hard limits — no headroom.
            if args.overlap_post_task and prov == "singularity":
                normalized_host = (host or "").strip().lower()
                if normalized_host in ("local", "localhost", "127.0.0.1", ""):
                    entry["pool_max"] = max(count, int(math.floor(count * 1.5)))
            if prov == "singularity" and _parallel_vm_multiplier > 1:
                entry["pool_max"] = max(
                    entry.get("pool_max", count),
                    count * _parallel_vm_multiplier,
                )
                entry["disable_max_launching"] = True
            _provider_pool_config.append(entry)
            label = host or prov
            _provider_counts[label] = _provider_counts.get(label, 0) + count
            _total_workers += count
            _total_pool_capacity += entry.get("pool_max", count)
        args._provider_pool_config = _provider_pool_config
        args._provider_worker_counts = _provider_counts
        args.num_envs = _total_workers
        # Set provider_name to first provider for global fallbacks (e.g. cleanup scripts)
        args.provider_name = _provider_pool_config[0]["provider"]
        logging.getLogger("run_multienv_gta1").info(
            "Provider pool: %s (total workers %d, effective pool capacity %d)",
            ", ".join(
                f"{e.get('host') or e['provider']}:{e['max']}"
                + (
                    f" (pool_max={e['pool_max']})"
                    if e.get("pool_max", e["max"]) != e["max"]
                    else ""
                )
                for e in _provider_pool_config
            ),
            _total_workers,
            _total_pool_capacity,
        )
    else:
        # Single provider mode: pool with one slot
        entry = {"provider": args.provider_name, "host": None, "max": args.num_envs}
        if args.provider_name == "singularity" and _parallel_vm_multiplier > 1:
            # Same scaling as --providers: each env is admitted as 1 + candidates.
            entry["pool_max"] = args.num_envs * _parallel_vm_multiplier
            entry["disable_max_launching"] = True
        args._provider_pool_config = [entry]
        args._provider_worker_counts = {args.provider_name: args.num_envs}

    # Build the static per-worker layout. Interleave entries rather than expanding
    # each provider as one block so staggered startup reaches every provider early.
    _worker_providers = []
    _worker_hosts: list[str | None] = []
    _host_worker_indices: dict[str, list[int]] = {}
    _wi = 0
    _remaining = [entry["max"] for entry in args._provider_pool_config]
    while any(count > 0 for count in _remaining):
        for entry_index, entry in enumerate(args._provider_pool_config):
            if _remaining[entry_index] <= 0:
                continue
            prov = entry["provider"]
            host = entry.get("host")
            _worker_providers.append(prov)
            _worker_hosts.append(host if prov == "singularity" else None)
            if prov == "singularity" and host:
                _host_worker_indices.setdefault(host, []).append(_wi)
            _wi += 1
            _remaining[entry_index] -= 1
    args._worker_providers = _worker_providers
    args._worker_singularity_hosts = (
        _worker_hosts if any(h is not None for h in _worker_hosts) else None
    )
    args._singularity_host_worker_indices = _host_worker_indices or None

    # --singularity_hosts: kept for backward compatibility but ignored when --providers
    # already includes host shorthands (which is the recommended usage).
    if args.singularity_hosts and not args.providers:
        logging.getLogger("run_multienv_gta1").info(
            "--singularity_hosts without --providers: using legacy host assignment."
        )


def _preflight_provider_hosts(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    _logger = logging.getLogger("run_multienv_gta1")

    # Pre-flight: Singularity hosts that are unreachable are skipped; reachable hosts must support KVM.
    if hasattr(args, "_worker_providers"):
        _singularity_worker_count = sum(
            1 for prov in args._worker_providers if prov == "singularity"
        )
    else:
        _singularity_worker_count = getattr(args, "_provider_worker_counts", {}).get(
            "singularity",
            (
                args.num_envs
                if getattr(args, "provider_name", None) == "singularity"
                else 0
            ),
        )
    if _singularity_worker_count > 0:
        if getattr(args, "_worker_singularity_hosts", None):
            _host_counts: dict[str, int] = {}
            _host_order: list[str] = []
            for host in args._worker_singularity_hosts:
                if host is None:
                    continue
                if host not in _host_counts:
                    _host_counts[host] = 0
                    _host_order.append(host)
                _host_counts[host] += 1

            _unreachable_hosts: set[str] = set()
            for host in _host_order:
                host_lower = (host or "").strip().lower()
                if host_lower in ("", "local", "localhost", "127.0.0.1"):
                    kvm_ok, kvm_detail = _local_kvm_status()
                    if not kvm_ok:
                        parser.error(
                            "Local singularity host does not support required KVM: "
                            f"{kvm_detail}. Refusing to launch VMs without KVM."
                        )
                    continue

                reachable, detail = _check_ssh_host_reachable(host_lower)
                if not reachable:
                    _unreachable_hosts.add(host)
                    _logger.warning(
                        "Singularity host %s is unreachable (SSH failed/timed out: %s). "
                        "Skipping %d worker(s) for this run.",
                        host,
                        detail or "ssh probe failed",
                        _host_counts.get(host, 0),
                    )
                    continue

                kvm_ok, kvm_detail = _remote_kvm_status(host_lower)
                if not kvm_ok:
                    parser.error(
                        f"Singularity host {host} does not support required KVM: {kvm_detail}. "
                        "Refusing to launch VMs without KVM."
                    )

            if _unreachable_hosts and args._worker_singularity_hosts is not None:
                _keep = [
                    i
                    for i, prov in enumerate(args._worker_providers)
                    if not (
                        prov == "singularity"
                        and args._worker_singularity_hosts[i] in _unreachable_hosts
                    )
                ]
                _filter_workers(args, _keep)
                if args.num_envs == 0:
                    parser.error(
                        "No workers remaining after skipping unreachable Singularity host(s). "
                        "Check host connectivity or remove them from --providers."
                    )
                _logger.info(
                    "Continuing with %d worker(s): %s",
                    args.num_envs,
                    ", ".join(
                        f"{p}:{c}" for p, c in args._provider_worker_counts.items()
                    ),
                )
        elif getattr(args, "provider_name", None) == "singularity":
            _single_host = (
                (
                    os.environ.get("SINGULARITY_SSH_VM_HOST")
                    or os.environ.get("SINGULARITY_REMOTE_HOST")
                    or "local"
                )
                .strip()
                .lower()
            )
            if _single_host in ("", "local", "localhost", "127.0.0.1"):
                kvm_ok, kvm_detail = _local_kvm_status()
                if not kvm_ok:
                    parser.error(
                        "Local singularity host does not support required KVM: "
                        f"{kvm_detail}. Refusing to launch VMs without KVM."
                    )
            else:
                reachable, detail = _check_ssh_host_reachable(_single_host)
                if not reachable:
                    parser.error(
                        f"Singularity host {_single_host} is unreachable ({detail or 'ssh probe failed'})."
                    )
                kvm_ok, kvm_detail = _remote_kvm_status(_single_host)
                if not kvm_ok:
                    parser.error(
                        f"Singularity host {_single_host} does not support required KVM: {kvm_detail}. "
                        "Refusing to launch VMs without KVM."
                    )

    _docker_worker_count = getattr(args, "_provider_worker_counts", {}).get(
        "docker",
        args.num_envs if getattr(args, "provider_name", None) == "docker" else 0,
    )

    # Pre-flight: if Docker workers are requested, check if the Docker host is reachable.
    # If not, skip Docker workers so the run can proceed with other providers.
    if _docker_worker_count > 0:
        _docker_host_target = os.environ.get("DOCKER_SSH_HOST", "")
        if not _docker_host_target:
            _dh = (os.environ.get("DOCKER_HOST") or "").strip()
            if _dh.startswith("ssh://"):
                _docker_host_target = _dh[len("ssh://") :]
                _docker_host_target = _docker_host_target.split(":")[0].split("/")[0]
        if _docker_host_target:
            reachable, detail = _check_ssh_host_reachable(_docker_host_target)
            if not reachable:
                _logger.warning(
                    "Docker host %s is unreachable (SSH failed/timed out: %s). "
                    "Skipping %d Docker worker(s) for this run.",
                    _docker_host_target,
                    detail or "ssh probe failed",
                    _docker_worker_count,
                )
                if hasattr(args, "_worker_providers"):
                    # Filter out docker workers; keep parallel lists in sync.
                    _keep = [
                        i for i, p in enumerate(args._worker_providers) if p != "docker"
                    ]
                    _filter_workers(args, _keep)
                else:
                    args.num_envs = 0
                if args.num_envs == 0:
                    parser.error(
                        "No workers remaining after skipping unreachable Docker host. "
                        "Check Docker host connectivity or remove docker from --providers."
                    )
                _logger.info(
                    "Continuing with %d worker(s): %s",
                    args.num_envs,
                    ", ".join(
                        f"{p}:{c}" for p, c in args._provider_worker_counts.items()
                    ),
                )
            else:
                kvm_ok, kvm_detail = _docker_remote_kvm_status(_docker_host_target)
                if not kvm_ok:
                    parser.error(
                        f"Docker host {_docker_host_target} does not support required KVM: {kvm_detail}. "
                        "Refusing to launch VMs without KVM."
                    )
                if kvm_detail:
                    _logger.warning("%s", kvm_detail)
        else:
            _local_kvm_ok, _local_kvm_detail = _docker_local_kvm_status()
            if not _local_kvm_ok:
                parser.error(
                    "Local Docker host does not support required KVM: "
                    f"{_local_kvm_detail}. Refusing to launch VMs without KVM."
                )
            if _local_kvm_detail:
                _logger.warning("%s", _local_kvm_detail)

    # ---------------------------------------------------------------
    # Pre-flight stale-qemu / container probe.
    #
    # For every configured provider host (local + remote singularity +
    # docker), probe the current qemu/container count and emit a one-line
    # log so it's visible in the run log even when the count is zero.
    #
    # Worker counts are never auto-reduced — the user controls them. If
    # anything is already running we warn loudly since that's either a
    # concurrent run or stale qemu from a crashed previous run.
    # ---------------------------------------------------------------
    if hasattr(args, "_worker_providers") and hasattr(args, "_provider_pool_config"):
        for entry in args._provider_pool_config:
            prov = entry["provider"]
            host = entry.get("host")
            requested = entry["max"]
            required_vms = entry.get("pool_max", requested)
            host_label = host or "docker"

            if prov == "docker":
                current = _docker_host_running_container_count()
                if current is None:
                    _logger.warning(
                        "[preflight] %s/%s: probe failed; using configured limit %d as-is",
                        prov,
                        host_label,
                        requested,
                    )
                    continue
                _logger.info(
                    "[preflight] %s/%s: %d containers already running (requested=%d)",
                    prov,
                    host_label,
                    current,
                    requested,
                )
                if current > 0:
                    _logger.warning(
                        "[preflight] WARNING: %s has %d containers running before run start. "
                        "Possible concurrent run or stale containers.",
                        host_label,
                        current,
                    )
            elif prov == "singularity":
                current = _singularity_host_running_vm_count(host)
                if current is None:
                    _logger.warning(
                        "[preflight] %s/%s: probe failed; using configured limit %d as-is",
                        prov,
                        host_label,
                        requested,
                    )
                    continue
                cap = _singularity_host_max_vms(host)
                if required_vms == requested:
                    _logger.info(
                        "[preflight] %s/%s: %d qemu running (requested=%d, cap=%d)",
                        prov,
                        host_label,
                        current,
                        requested,
                        cap,
                    )
                else:
                    _logger.info(
                        "[preflight] %s/%s: %d qemu running "
                        "(requested=%d workers, required_vms=%d, cap=%d)",
                        prov,
                        host_label,
                        current,
                        requested,
                        required_vms,
                        cap,
                    )
                if required_vms > cap:
                    _logger.warning(
                        "[preflight] %s/%s: requested effective VM count %d exceeds "
                        "CPU-derived advisory cap %d; preserving requested workers. "
                        "GT rollout memory preflight is the hard launch gate.",
                        prov,
                        host_label,
                        required_vms,
                        cap,
                    )
                if current > 0:
                    _logger.warning(
                        "[preflight] WARNING: %s has %d qemu owned by $USER "
                        "before run start. Possible concurrent run or stale qemu. "
                        "Check: pgrep -u $USER -af '^qemu-system'",
                        host_label,
                        current,
                    )
                    normalized_host = (host or "local").strip().lower()
                    if normalized_host in {
                        "local",
                        "localhost",
                        "127.0.0.1",
                        "",
                    } and not _env_enabled("ALLOW_PREEXISTING_LOCAL_QEMU", True):
                        parser.error(
                            f"Refusing to start local Singularity with {current} "
                            "pre-existing qemu process(es). Run "
                            "./terminate_all_instances.sh --provider_name "
                            "singularity --singularity_server local first, or unset "
                            "ALLOW_PREEXISTING_LOCAL_QEMU=1 if this is an intentional "
                            "concurrent run."
                        )


def _finalize_mode_flags(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    explicit_options: set[str] | None = None,
) -> None:
    _apply_ai_tutorials_for_human_tutorial_tasks(args, parser)

    if getattr(args, "parallel_rollout_max_ram", False):
        if not getattr(args, "gt_rollout", False):
            parser.error("--parallel_rollout_max_ram requires --gt_rollout")
        setattr(args, "parallel_rollout", True)

    if getattr(args, "parallel_rollout", False) and not getattr(
        args, "gt_rollout", False
    ):
        parser.error("--parallel_rollout requires --gt_rollout")

    if getattr(args, "policy_only", False):
        if getattr(args, "rwom", False):
            parser.error("--policy_only cannot be combined with --rwom")

    if getattr(args, "policy_judge", False):
        if getattr(args, "rwom", False) and not getattr(
            args, "vanilla_policy_judge", False
        ):
            parser.error("--policy_judge cannot be combined with --rwom")

    if getattr(args, "webdreamer", False):
        for other in ("rwom", "gt_rollout", "policy_only", "rag_policy", "rag_judge"):
            if getattr(args, other, False):
                parser.error(f"--webdreamer cannot be combined with --{other}")

    if getattr(args, "vanilla_policy_judge", False):
        if not (getattr(args, "gt_rollout", False) or getattr(args, "rwom", False)):
            parser.error("--vanilla_policy_judge requires --gt_rollout or --rwom")
        if getattr(args, "rag_policy", False) or getattr(args, "rag_judge", False):
            parser.error(
                "--vanilla_policy_judge cannot be combined with --rag_policy or --rag_judge"
            )

    try:
        apply_mode_defaults(args, explicit_options=explicit_options)
    except ValueError as exc:
        parser.error(str(exc))

    if getattr(args, "max_steps", None) is None:
        parser.error("--max_steps is required; no default is provided.")

    if getattr(args, "rollout_horizon", None) is not None:
        args.rollout_horizon = _positive_rollout_horizon(args.rollout_horizon, parser)

    # Backward compat: agent and some code still use vannila/judge.
    args.vannila = getattr(args, "policy_only", False)
    args.judge = getattr(args, "policy_judge", False)

    # Always print prompts in debug mode (num_envs=1)
    if os.environ.get("OSWORLD_DEBUG_MODE") == "1":
        args.print_prompts = True

    # When --judge_seperate_vllm is set, default judge URL to port 8003 if not provided
    if args.judge_seperate_vllm and args.vllm_judge_base_url is None:
        args.vllm_judge_base_url = os.environ.get(
            "VLLM_JUDGE_BASE_URL", "http://localhost:8003/v1"
        )

    _normalize_local_vm_client_password(args)

    # Per-step planner jitter: disabled by default (0); use --planner_jitter_seconds N to enable.
    if args.num_envs > 1 and args.planner_jitter_seconds is None:
        args.planner_jitter_seconds = float(
            os.environ.get("GTA1_PLANNER_JITTER_SECONDS", "0")
        )
