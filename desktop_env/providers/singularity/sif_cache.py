"""
SIF image caching: pre-pull Docker images to local SIF files (process-safe).
"""

import logging
import subprocess
from pathlib import Path

from filelock import FileLock

from desktop_env.providers.singularity.constants import (
    DOCKER_IMAGE,
    SIF_PULL_TIMEOUT_SEC,
)

logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")


def _ensure_sif_cached(
    singularity_bin: str,
    cache_dir: Path,
    docker_image: str = DOCKER_IMAGE,
) -> str:
    """Pre-pull the Docker image to a local SIF file (thread/process-safe).

    When 30+ containers start simultaneously with ``docker://`` URIs, they all
    race through Singularity's internal cache and some fail (exit 1, empty
    stderr).  By pulling once under a file-lock we guarantee the SIF is ready
    before any ``singularity run`` is issued.

    Returns the absolute path to the local ``.sif`` file.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Derive a stable filename from the image URI.
    sif_name = docker_image.replace("docker://", "").replace("/", "_").replace(":", "_") + ".sif"
    sif_path = cache_dir / sif_name
    lock_path = cache_dir / (sif_name + ".lock")

    # Fast path: SIF already exists and is non-empty.
    if sif_path.is_file() and sif_path.stat().st_size > 0:
        return str(sif_path)

    # Slow path: pull under an exclusive lock (other processes wait here).
    lock = FileLock(str(lock_path), timeout=SIF_PULL_TIMEOUT_SEC)
    with lock:
        # Re-check after acquiring lock (another process may have finished).
        if sif_path.is_file() and sif_path.stat().st_size > 0:
            logger.info("SIF image already cached (won race): %s", sif_path)
            return str(sif_path)

        tmp_sif = sif_path.with_suffix(".sif.tmp")
        logger.info(
            "Pulling %s → %s (this may take a few minutes on first run)...",
            docker_image,
            sif_path,
        )
        try:
            result = subprocess.run(
                [singularity_bin, "pull", "--force", str(tmp_sif), docker_image],
                timeout=SIF_PULL_TIMEOUT_SEC,
                capture_output=True,
            )
            if result.returncode != 0:
                stderr = result.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(
                    f"singularity pull failed (exit {result.returncode}): {stderr[:1000]}"
                )
            tmp_sif.rename(sif_path)
            logger.info("SIF image cached: %s", sif_path)
        except Exception:
            # Clean up partial file on failure.
            tmp_sif.unlink(missing_ok=True)
            raise

    return str(sif_path)
