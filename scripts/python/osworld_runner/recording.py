from __future__ import annotations

import os
import shutil
import subprocess

import requests

from desktop_env.controllers.recording_policy import (
    recording_enabled,
    recording_unavailable_reason,
)
from desktop_env.qga_policy import qga_allowed_for_current_mode
from .common import logger


def _try_recording_storage_fallback(env, dest_path: str, logger) -> bool:
    """Try to copy recording.mp4 from the Singularity bind-mounted /storage dir.

    When the VM's Flask server dies before /end_recording can download the file,
    the recording may still exist on the host filesystem (because the server writes
    to /storage/recording.mp4 which is bind-mounted).

    Returns True if the file was successfully copied, False otherwise.
    """
    provider = getattr(env, "provider", None)
    if provider is None or getattr(env, "provider_name", None) != "singularity":
        return False

    # Local Singularity: storage dir is directly accessible
    storage_dir = getattr(provider, "_storage_dir", None)
    if storage_dir:
        src = os.path.join(storage_dir, "recording.mp4")
        if os.path.isfile(src) and os.path.getsize(src) > 0:
            try:
                shutil.copy2(src, dest_path)
                logger.info(
                    "Recording fallback: copied from local storage %s (may be truncated)",
                    src,
                )
                return True
            except Exception as e:
                logger.warning("Recording fallback: failed to copy from %s: %s", src, e)
        else:
            logger.info("Recording fallback: no file at local storage %s", src)
        return False

    # Remote Singularity: storage is on remote host, use scp
    remote_base = getattr(provider, "_remote_instance_base", None)
    remote_host = getattr(provider, "_remote_vm_host", None)
    if remote_base and remote_host:
        remote_src = f"{remote_base}/storage/recording.mp4"
        try:
            r = subprocess.run(
                [
                    "scp",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=10",
                    f"{remote_host}:{remote_src}",
                    dest_path,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if (
                r.returncode == 0
                and os.path.isfile(dest_path)
                and os.path.getsize(dest_path) > 0
            ):
                logger.info(
                    "Recording fallback: scp'd from %s:%s (may be truncated)",
                    remote_host,
                    remote_src,
                )
                return True
            else:
                logger.info(
                    "Recording fallback: scp from %s:%s failed (rc=%s, stderr=%s)",
                    remote_host,
                    remote_src,
                    r.returncode,
                    (r.stderr or "")[:200],
                )
        except Exception as e:
            logger.warning(
                "Recording fallback: scp from %s:%s exception: %s",
                remote_host,
                remote_src,
                e,
            )
        return False

    return False


def _write_recording_unavailable_note(example_result_dir, reason):
    try:
        with open(
            os.path.join(example_result_dir, "recording_unavailable.txt"), "w"
        ) as f:
            f.write(reason + "\n")
        runtime_log = os.path.join(example_result_dir, "runtime.log")
        if os.path.isfile(runtime_log):
            with open(runtime_log, "a") as rl:
                rl.write(f"\n[Post-task] {reason}\n")
    except Exception:
        pass


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _recording_hot_path_requested() -> bool:
    if not qga_allowed_for_current_mode():
        return False
    return (
        _env_flag("OSWORLD_QGA_HOT_PATH", False)
        or _env_flag("OSWORLD_CPLUS_HOST_HEALTH_FIRST", False)
        or _env_flag("OSWORLD_QEMU_SCREENSHOT_ROLLOUT", False)
    )


def _save_recording_with_fallback(env, example_result_dir, probe_base):
    recording_path = os.path.join(example_result_dir, "recording.mp4")
    if not recording_enabled():
        reason = recording_unavailable_reason()
        logger.info("%s; skipping recording save.", reason)
        _write_recording_unavailable_note(
            example_result_dir,
            f"Recording disabled via {reason}.",
        )
        return
    probe_error = None

    if _recording_hot_path_requested():
        logger.info(
            "Recording save: skipping Flask /screenshot probe under QGA/QEMU hot path."
        )
    else:
        try:
            probe_url = probe_base.rstrip("/") + "/screenshot"
            requests.get(probe_url, timeout=3)
        except Exception as e:
            probe_error = e
            logger.warning("Recording save: VM probe failed: %s", e)

    if probe_error is not None:
        logger.warning(
            "Skipping /end_recording (VM unreachable); trying storage fallback."
        )
    else:
        try:
            env.controller.end_recording(recording_path, save=True)
        except Exception as e:
            logger.warning(
                "Recording save: end_recording failed; trying storage fallback: %s",
                e,
            )

    if not os.path.exists(recording_path):
        _try_recording_storage_fallback(env, recording_path, logger)
    if not os.path.exists(recording_path):
        _write_recording_unavailable_note(
            example_result_dir,
            "Recording unavailable (VM unreachable or /end_recording failed).",
        )


def _stop_recording_without_save(env, example_result_dir, reason: str) -> None:
    recording_path = os.path.join(example_result_dir, "recording.mp4")
    if not recording_enabled():
        disabled_reason = recording_unavailable_reason()
        logger.info("%s; no recording to stop.", disabled_reason)
        _write_recording_unavailable_note(
            example_result_dir,
            f"Recording disabled via {disabled_reason}.",
        )
        return
    try:
        env.controller.end_recording(recording_path, save=False)
        logger.info("Recording stopped without saving: %s", reason)
    except Exception as e:
        logger.warning("Could not stop recording without saving: %s", e)
    _write_recording_unavailable_note(example_result_dir, reason)


def _save_call_human_recording(env, example_result_dir):
    recording_path = os.path.join(example_result_dir, "recording.mp4")
    try:
        env.controller.end_recording(recording_path, save=True)
        logger.info("Recording saved for CALL_HUMAN error task: %s", recording_path)
    except Exception as e:
        logger.warning("Could not save recording for CALL_HUMAN error task: %s", e)


def _best_effort_save_recording(env, example_result_dir):
    rec_path = os.path.join(example_result_dir, "recording.mp4")
    if not recording_enabled():
        reason = recording_unavailable_reason()
        logger.info("%s; recording unavailable.", reason)
        _write_recording_unavailable_note(
            example_result_dir,
            f"Recording disabled via {reason}.",
        )
        return
    try:
        if not os.path.exists(rec_path):
            env.controller.end_recording(rec_path, save=True)
            if not os.path.exists(rec_path):
                _try_recording_storage_fallback(env, rec_path, logger)
    except Exception as e:
        logger.warning("Best-effort recording save failed: %s", e)
    if not os.path.exists(rec_path):
        _write_recording_unavailable_note(
            example_result_dir,
            "Recording unavailable (recorder was not active or save failed).",
        )
