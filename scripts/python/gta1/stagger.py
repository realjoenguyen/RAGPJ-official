"""Worker launch stagger resolution for the GTA1 multi-env runner."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any


def _nonnegative_float(value: Any) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _enabled(env: Mapping[str, str], name: str, default: bool = True) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", "n"}


def resolve_stagger_seconds(
    args: Any,
    num_envs: int,
    *,
    environ: Mapping[str, str] | None = None,
    logger: Any | None = None,
) -> float:
    """Determine worker start stagger delay for high-concurrency runs."""
    env = os.environ if environ is None else environ
    stagger_sec = getattr(args, "stagger_start_seconds", 0) or 0
    if (
        num_envs > 1
        and stagger_sec <= 0
        and getattr(args, "gt_rollout", False)
        and getattr(args, "provider_name", None) == "docker"
        and _enabled(env, "DOCKER_AUTO_STAGGER", True)
    ):
        docker_host = (env.get("DOCKER_HOST") or "").strip().lower()
        if docker_host.startswith("ssh://"):
            auto_stagger = _nonnegative_float(
                env.get("DOCKER_SSH_AUTO_STAGGER_SECONDS", "0")
            )
            if auto_stagger > 0:
                stagger_sec = auto_stagger
                if logger is not None:
                    logger.info(
                        "Auto-enabling worker start stagger for Docker-over-SSH: %.2fs",
                        stagger_sec,
                    )
    if (
        num_envs > 1
        and stagger_sec <= 0
        and getattr(args, "gt_rollout", False)
        and _enabled(env, "GT_ROLLOUT_AUTO_STAGGER", True)
    ):
        auto_stagger = _nonnegative_float(
            env.get("GT_ROLLOUT_AUTO_STAGGER_SECONDS", "0")
        )
        if auto_stagger > 0:
            stagger_sec = auto_stagger
            if logger is not None:
                logger.info(
                    "Auto-enabling worker start stagger for GT-Rollout: %.2fs",
                    stagger_sec,
                )
    return stagger_sec
