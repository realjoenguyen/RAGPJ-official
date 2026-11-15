"""Policy gates for QEMU Guest Agent control-plane usage."""

from __future__ import annotations

import os

TRUE_VALUES = {"1", "true", "yes", "on", "y"}

QGA_CONTROL_PLANE_ENV_KEYS = (
    "OSWORLD_ENABLE_QGA",
    "OSWORLD_QGA_HOT_PATH",
    "OSWORLD_QGA_EXECUTE_FIRST",
    "OSWORLD_QGA_STRICT",
    "OSWORLD_CPLUS_HOST_HEALTH_FIRST",
    "OSWORLD_QEMU_SCREENSHOT",
    "OSWORLD_QEMU_SCREENSHOT_ROLLOUT",
    "OSWORLD_QEMU_SCREENSHOT_STRICT",
    "OSWORLD_QEMU_SETTLE_SCREENSHOT_FIRST",
    "GUEST_SSH_DIAG_IN_QGA_HOT_PATH",
)


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in TRUE_VALUES


def qga_allowed_for_current_mode() -> bool:
    """Return True only for GT-rollout runs.

    Normal VM execution must use the Flask/DesktopEnv server path. GT rollout
    sets OSWORLD_GT_ROLLOUT_ACTIVE=1 before wiring QGA/QMP hot paths.
    """
    return env_flag("OSWORLD_GT_ROLLOUT_ACTIVE", False)


def qga_env_flag(name: str, default: bool = False) -> bool:
    return qga_allowed_for_current_mode() and env_flag(name, default)


def disable_qga_control_plane_for_normal_vm() -> None:
    os.environ["OSWORLD_GT_ROLLOUT_ACTIVE"] = "0"
    for key in QGA_CONTROL_PLANE_ENV_KEYS:
        os.environ[key] = "0"
