"""GT-Rollout agent setup: snapshot manager, parallel rollout, balloon optimization."""

from __future__ import annotations

import logging
import os
import time

from desktop_env.desktop_env import DesktopEnv
from desktop_env.qga_policy import qga_allowed_for_current_mode

logger = logging.getLogger("desktopenv.worker")


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_float(name: str, default: float, *, min_value: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r; using %.1f", name, raw, default)
        return default
    if min_value is not None and value < min_value:
        logger.warning("Invalid %s=%r; using %.1f", name, raw, default)
        return default
    return value


def _env_int(name: str, default: int, *, min_value: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r; using %d", name, raw, default)
        return default
    if value < min_value:
        logger.warning("Invalid %s=%r; using %d", name, raw, default)
        return default
    return value


def _qga_connect_with_retry(qga, *, label: str, ping_timeout: float) -> None:
    """Connect + ping a QGA client, retrying transient timeouts.

    QGA setup happens during task bring-up while the host can still be under
    cold-boot/snapshot pressure; a single short read_timeout from `_sync` would
    otherwise propagate as a strict-mode RuntimeError and kill the task.
    """
    attempts = _env_int("OSWORLD_QGA_CONNECT_ATTEMPTS", 8, min_value=1)
    backoff_s = _env_float("OSWORLD_QGA_CONNECT_BACKOFF", 2.0, min_value=0.0)
    deadline_s = _env_float("OSWORLD_QGA_CONNECT_DEADLINE_S", 90.0, min_value=0.0)
    deadline = time.monotonic() + deadline_s if deadline_s > 0 else None
    last_exc: Exception | None = None
    for i in range(1, attempts + 1):
        try:
            qga.connect()
            qga.ping(timeout=ping_timeout)
            if i > 1:
                logger.info("%s: QGA connected on attempt %d/%d", label, i, attempts)
            return
        except Exception as e:
            last_exc = e
            try:
                qga.close()
            except Exception:
                pass
            if i < attempts and (deadline is None or time.monotonic() < deadline):
                logger.warning(
                    "%s: QGA connect attempt %d/%d failed (%s); retrying in %.1fs",
                    label,
                    i,
                    attempts,
                    e,
                    backoff_s,
                )
                if backoff_s > 0:
                    if deadline is None:
                        time.sleep(backoff_s)
                    else:
                        remaining_s = max(0.0, deadline - time.monotonic())
                        time.sleep(min(backoff_s, remaining_s))
                continue
            break
    assert last_exc is not None
    raise last_exc


def _validate_provider(env, *, label: str = "GT-Rollout"):
    """Check that provider and monitor_port exist. Returns (provider, monitor_port) or None."""
    provider = getattr(env, "provider", None)
    if provider is None:
        logger.warning("%s: env has no provider; skipping setup.", label)
        return None
    monitor_port = getattr(provider, "monitor_port", None)
    if monitor_port is None:
        logger.warning("%s: provider has no monitor_port; skipping setup.", label)
        return None
    return provider, monitor_port


def setup_vm_control_plane(env: DesktopEnv) -> bool:
    """Deprecated non-GT hot path; normal VMs must use Flask/DesktopEnv."""
    if not qga_allowed_for_current_mode():
        return False
    if not (
        _env_flag("OSWORLD_CPLUS_HOST_HEALTH_FIRST", False)
        or _env_flag("OSWORLD_QGA_HOT_PATH", False)
        or _env_flag("OSWORLD_QGA_EXECUTE_FIRST", False)
        or _env_flag("OSWORLD_QEMU_SCREENSHOT", False)
        or _env_flag("OSWORLD_QEMU_SCREENSHOT_ROLLOUT", False)
    ):
        return False

    result = _validate_provider(env, label="VM control plane")
    if result is None:
        return False
    provider, monitor_port = result

    controller = getattr(env, "controller", None)
    if controller is None:
        logger.warning("VM control plane: env has no controller; skipping setup.")
        return False

    ssh_host = getattr(provider, "_remote_vm_host", None)
    if ssh_host == "local":
        ssh_host = None
    wired = False

    qmp_requested = (
        _env_flag("OSWORLD_CPLUS_HOST_HEALTH_FIRST", False)
        or _env_flag("OSWORLD_QGA_HOT_PATH", False)
        or _env_flag("OSWORLD_QEMU_SCREENSHOT", False)
        or _env_flag("OSWORLD_QEMU_SCREENSHOT_ROLLOUT", False)
    )
    if qmp_requested and getattr(controller, "_qemu_snapshot_mgr", None) is None:
        qmp_strict = _env_flag("OSWORLD_QEMU_SCREENSHOT_STRICT", False)
        try:
            from scripts.python import qemu as qemu_pkg

            qmp_port = getattr(provider, "qmp_port", None)
            logger.info(
                "VM control plane: connecting QMP/HMP manager "
                "(monitor_port=%s, qmp_port=%s, ssh_host=%s)",
                monitor_port,
                qmp_port,
                ssh_host,
            )
            mgr = qemu_pkg.make_qemu_snapshot_manager(
                host="localhost",
                monitor_port=monitor_port,
                qmp_port=qmp_port,
                ssh_host=ssh_host,
            )
            mgr.connect()
            controller._qemu_snapshot_mgr = mgr
            wired = True
        except Exception as e:
            if qmp_strict:
                raise RuntimeError(
                    f"VM control plane: QMP setup failed in strict mode: {e}"
                ) from e
            logger.warning(
                "VM control plane: QMP setup failed; HTTP fallback remains available: %s",
                e,
            )

    qga_requested = (
        _env_flag("OSWORLD_ENABLE_QGA", False)
        or _env_flag("OSWORLD_QGA_HOT_PATH", False)
        or _env_flag("OSWORLD_QGA_EXECUTE_FIRST", False)
        or _env_flag("OSWORLD_QGA_STRICT", False)
    )
    qga_strict = _env_flag("OSWORLD_QGA_STRICT", False)
    if qga_requested and getattr(controller, "_qga_client", None) is None:
        qga_port = getattr(provider, "qga_port", None)
        if qga_port is None:
            if qga_strict:
                raise RuntimeError(
                    "VM control plane: QGA requested but provider has no qga_port"
                )
            logger.warning(
                "VM control plane: QGA requested but provider has no qga_port"
            )
        else:
            try:
                from scripts.python import qemu as qemu_pkg

                qga = qemu_pkg.QGAGuestAgent(
                    host="localhost",
                    port=int(qga_port),
                    ssh_host=ssh_host,
                    timeout=_env_float(
                        "OSWORLD_QGA_CONNECT_TIMEOUT", 10.0, min_value=0.1
                    ),
                )
                _qga_connect_with_retry(
                    qga,
                    label="VM control plane",
                    ping_timeout=_env_float(
                        "OSWORLD_QGA_PING_TIMEOUT", 5.0, min_value=0.1
                    ),
                )
                if hasattr(controller, "set_qga_client"):
                    controller.set_qga_client(qga)
                setup_controller = getattr(env, "setup_controller", None)
                if setup_controller is not None and hasattr(
                    setup_controller, "set_qga_client"
                ):
                    setup_controller.set_qga_client(qga)
                logger.info(
                    "VM control plane: QGA client connected on port %s", qga_port
                )
                wired = True
            except Exception as e:
                if qga_strict:
                    raise RuntimeError(
                        f"VM control plane: QGA setup failed in strict mode: {e}"
                    ) from e
                logger.warning(
                    "VM control plane: QGA setup failed; HTTP fallback remains available: %s",
                    e,
                )

    return wired


def _setup_snapshot_manager(agent, env, provider, monitor_port):
    """Create and connect QEMUSnapshotManager, wire into agent."""
    from scripts.python.qemu import make_qemu_snapshot_manager

    ssh_host = getattr(provider, "_remote_vm_host", None)
    qmp_port = getattr(provider, "qmp_port", None)
    server_port = getattr(env, "server_port", 5000)
    vm_ip = getattr(env, "vm_ip", "localhost")
    server_url = f"http://{vm_ip}:{server_port}"

    logger.info(
        "GT-Rollout: connecting snapshot manager (monitor_port=%s, qmp_port=%s, ssh_host=%s)",
        monitor_port,
        qmp_port,
        ssh_host,
    )

    # Warm-pool regression (post-19e33f2f): env is reused across tasks with
    # close_env=False, so the previous task's SnapshotManager still holds an
    # open telnet client against qemu's monitor chardev. QEMU monitor is
    # single-client, so a fresh connect() can get 0 bytes in 10s. Close any
    # prior agent manager unless the controller already owns it for lazy QEMU
    # screenshots, in which case reuse it below.
    controller_mgr = getattr(
        getattr(env, "controller", None), "_qemu_snapshot_mgr", None
    )
    prior_mgr = getattr(agent, "_snapshot_mgr", None)
    if prior_mgr is not None and prior_mgr is not controller_mgr:
        try:
            prior_mgr.close()
        except Exception as e:
            logger.warning("GT-Rollout: prior snapshot_mgr.close() failed: %s", e)

    if controller_mgr is not None:
        mgr = controller_mgr
        try:
            ensure_connected = getattr(mgr, "_ensure_connected", None)
            if callable(ensure_connected):
                ensure_connected()
        except Exception as e:
            logger.warning(
                "GT-Rollout: existing controller snapshot manager reconnect failed; "
                "creating a fresh manager: %s",
                e,
            )
            try:
                mgr.close()
            except Exception:
                pass
            mgr = None
        else:
            logger.info("GT-Rollout: reusing controller QEMU snapshot manager")
    else:
        mgr = None

    if mgr is None:
        mgr = make_qemu_snapshot_manager(
            host="localhost",
            monitor_port=monitor_port,
            qmp_port=qmp_port,
            ssh_host=ssh_host,
        )
        mgr.connect()

    agent.set_snapshot_manager(mgr)
    agent.set_controller(env.controller)
    agent.set_server_url(server_url)

    qga_port = getattr(provider, "qga_port", None)
    qga_requested = os.environ.get("OSWORLD_ENABLE_QGA", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    }
    qga_strict = os.environ.get("OSWORLD_QGA_STRICT", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    } or os.environ.get("OSWORLD_QGA_HOT_PATH", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "y",
    }
    if qga_requested and qga_port is not None:
        try:
            from scripts.python.qemu import QGAGuestAgent

            qga = QGAGuestAgent(
                host="localhost",
                port=int(qga_port),
                ssh_host=ssh_host,
                timeout=_env_float("OSWORLD_QGA_CONNECT_TIMEOUT", 10.0, min_value=0.1),
            )
            _qga_connect_with_retry(
                qga,
                label="GT-Rollout",
                ping_timeout=_env_float("OSWORLD_QGA_PING_TIMEOUT", 5.0, min_value=0.1),
            )
            agent._qga_client = qga
            if hasattr(env.controller, "set_qga_client"):
                env.controller.set_qga_client(qga)
            setup_controller = getattr(env, "setup_controller", None)
            if setup_controller is not None and hasattr(
                setup_controller, "set_qga_client"
            ):
                setup_controller.set_qga_client(qga)
            logger.info("GT-Rollout: QGA client connected on port %s", qga_port)
        except Exception as e:
            if qga_strict:
                raise RuntimeError(
                    f"GT-Rollout: QGA setup failed in strict mode: {e}"
                ) from e
            logger.warning(
                "GT-Rollout: QGA setup failed; HTTP/SSH fallback remains available: %s",
                e,
            )
    elif qga_requested and qga_strict:
        raise RuntimeError(
            "GT-Rollout: QGA requested in strict mode but provider has no qga_port"
        )

    # ssh_port is the host port that forwards to guest:22; used by
    # `_log_guest_flask_stack` in snapshot.py to capture in-guest stacks
    # via SSH when flask is stuck post-loadvm (out-of-band reach-in).
    _ssh_port = getattr(provider, "ssh_port", None)
    if _ssh_port is not None:
        agent._vm_ssh_endpoint = (vm_ip, int(_ssh_port))
    # Wire CDP endpoint so adaptive_settle can query document.readyState.
    _vm_ip = getattr(env, "vm_ip", None)
    _chromium_port = getattr(env, "chromium_port", None)
    if _vm_ip and _chromium_port:
        agent.set_chromium_endpoint(_vm_ip, _chromium_port)

    # Let the controller route HMP probes through the snapshot manager's
    # existing telnet connection (avoids single-client port contention).
    if hasattr(env.controller, "_qemu_snapshot_mgr"):
        env.controller._qemu_snapshot_mgr = mgr

    return ssh_host


def _resolve_storage_paths(provider):
    """Determine storage/instance/overlay paths for parallel rollout.

    Returns (storage_base, instance_base, overlay_dir) or None if unavailable.
    """
    remote_base = getattr(provider, "_remote_instance_base", None)
    local_storage = getattr(provider, "_storage_dir", None)
    local_overlay = getattr(provider, "_overlay_dir", None)

    if remote_base:
        return f"{remote_base}/storage", remote_base, f"{remote_base}/overlay"
    if local_storage:
        instance_base = os.path.dirname(local_storage)
        return (
            local_storage,
            instance_base,
            local_overlay or os.path.join(instance_base, "overlay"),
        )
    return None


def _setup_parallel_rollout(
    agent, provider, monitor_port, ssh_host, storage_base, instance_base, overlay_dir
):
    """Create ParallelRolloutManager and wire into agent."""
    from mm_agents.gta1.gt_rollout.parallel.rollout import ParallelRolloutManager

    sif_path = getattr(provider, "_sif_image_path", None)
    if not sif_path:
        logger.warning("GT-Rollout: no SIF path; parallel rollout disabled.")
        if getattr(agent, "_parallel_mgr", None) is not None:
            agent.set_parallel_rollout_manager(None)
        return None

    vm_image_path = getattr(provider, "_vm_image_path", "")
    prior = getattr(agent, "_parallel_mgr", None)
    reuse_enabled = _env_flag("GT_ROLLOUT_WARM_POOL", False) and _env_flag(
        "GT_ROLLOUT_WARM_POOL_REUSE_TASKS", False
    )
    if prior is not None:
        reused = False
        if reuse_enabled:
            prepare = getattr(prior, "prepare_for_task_reuse", None)
            try:
                reused = bool(
                    getattr(prior, "warm_pool_enabled", False)
                    and getattr(getattr(prior, "_warm_pool", None), "is_warm", False)
                    and callable(prepare)
                    and prepare(
                        main_monitor_port=monitor_port,
                        ssh_host=ssh_host,
                        storage_base=storage_base,
                        instance_base=instance_base,
                        sif_path=sif_path,
                        vm_image_path=vm_image_path,
                        overlay_dir=overlay_dir,
                    )
                )
            except Exception as exc:
                # A rebind failure is not evidence that the old VMs are safe.
                # Tear them down below, then create a cold manager.
                logger.warning(
                    "GT-Rollout: warm manager rebind failed; cold fallback: %s",
                    exc,
                )
        if reused:
            logger.info("GT-Rollout: reusing warm parallel manager across tasks")
            return prior

        # This covers opt-out/default mode, identity/K/prefetch mismatches, and
        # managers that cannot prove ownership compatibility.  Cleanup happens
        # before constructing the replacement so a constructor failure cannot
        # strand the previous pool.
        agent.set_parallel_rollout_manager(None)

    parallel_mgr = ParallelRolloutManager(
        main_monitor_port=monitor_port,
        ssh_host=ssh_host,
        storage_base=storage_base,
        instance_base=instance_base,
        sif_path=sif_path,
        vm_image_path=vm_image_path,
        overlay_dir=overlay_dir,
    )
    agent.set_parallel_rollout_manager(parallel_mgr)
    return parallel_mgr


def _configure_balloon(agent, parallel_mgr):
    """Configure balloon memory optimization from GT_ROLLOUT_BALLOON_MB env var."""
    balloon_mb = int(os.environ.get("GT_ROLLOUT_BALLOON_MB", "0"))
    if balloon_mb == 0:
        return
    agent._balloon_target_mb = balloon_mb
    if parallel_mgr is not None:
        parallel_mgr.balloon_target_mb = balloon_mb if balloon_mb > 0 else 1500
    logger.info(
        "GT-Rollout: balloon optimization enabled (target=%s)",
        f"{balloon_mb}MB" if balloon_mb > 0 else "auto-detect",
    )


def setup_gt_rollout_agent(
    agent,
    env: DesktopEnv,
    example_result_dir: str | None = None,
    parallel_rollout: bool = False,
) -> None:
    """Connect snapshot manager/controller, and optionally parallel rollout, to an agent.

    Must be called after env.reset() so that the VM is running and ports are assigned.
    If example_result_dir is provided, rollout screenshots will be persisted under
    <example_result_dir>/gt_rollouts/step_<N>/candidate_<k>.<png|webp>.
    """
    os.environ["OSWORLD_GT_ROLLOUT_ACTIVE"] = "1"
    if example_result_dir and hasattr(agent, "set_output_dir"):
        agent.set_output_dir(example_result_dir)

    result = _validate_provider(env)
    if result is None:
        if getattr(agent, "_parallel_mgr", None) is not None:
            agent.set_parallel_rollout_manager(None)
        return
    provider, monitor_port = result

    ssh_host = _setup_snapshot_manager(agent, env, provider, monitor_port)
    if not parallel_rollout:
        if getattr(agent, "_parallel_mgr", None) is not None:
            # Parallel-to-serial transitions must not leave candidate VMs live.
            agent.set_parallel_rollout_manager(None)
        logger.info("GT-Rollout: agent wired up (serial mode).")
        return

    paths = _resolve_storage_paths(provider)
    if paths is None:
        if getattr(agent, "_parallel_mgr", None) is not None:
            agent.set_parallel_rollout_manager(None)
        logger.warning(
            "GT-Rollout: could not determine storage path; parallel rollout disabled."
        )
        logger.info("GT-Rollout: agent wired up (serial mode).")
        return

    storage_base, instance_base, overlay_dir = paths
    parallel_mgr = _setup_parallel_rollout(
        agent,
        provider,
        monitor_port,
        ssh_host,
        storage_base,
        instance_base,
        overlay_dir,
    )
    if parallel_mgr is None:
        logger.info("GT-Rollout: agent wired up (serial mode).")
        return

    _configure_balloon(agent, parallel_mgr)

    # Warm VM pool: keep K VMs alive across steps (GT_ROLLOUT_WARM_POOL=1)
    warm_pool_enabled = _env_flag("GT_ROLLOUT_WARM_POOL", False)
    warm_pool_reuse_tasks = warm_pool_enabled and _env_flag(
        "GT_ROLLOUT_WARM_POOL_REUSE_TASKS", False
    )
    if warm_pool_enabled:
        parallel_mgr.warm_pool_enabled = True
        parallel_mgr.warm_pool_reuse_tasks = warm_pool_reuse_tasks
        logger.info("GT-Rollout: warm VM pool ENABLED (GT_ROLLOUT_WARM_POOL=1)")
    else:
        logger.info(
            "GT-Rollout: warm VM pool disabled (set GT_ROLLOUT_WARM_POOL=1 to enable)"
        )

    logger.info(
        "GT-Rollout: agent wired up with parallel rollout (storage=%s, instance=%s).",
        storage_base,
        instance_base,
    )
