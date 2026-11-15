"""
SSH command helpers used by the Singularity provider.
"""

import logging
import os
import random
import subprocess
import time


logger = logging.getLogger("desktopenv.providers.singularity.SingularityProvider")


class SSHMixin:
    """Small SSH wrapper with retry behavior for remote VM hosts."""

    # sshd MaxStartups (default 10:30:100) drops unauthenticated handshakes
    # that arrive in bursts — N workers doing their first ssh simultaneously
    # will lose ~20% to `kex_exchange_identification: Connection reset by
    # peer`. Once a ControlMaster is established, reused connections aren't
    # at risk. We retry transient errors with exponential backoff + jitter
    # so cold-boot fan-out works without forcing `--stagger_start_seconds`.
    _SSH_TRANSIENT_MARKERS = (
        "kex_exchange_identification",
        "connection closed",
        "connection reset",
        "connection refused",
        "temporary failure",
        "timed out",
        "no route to host",
    )

    def _ssh_base(self) -> list[str]:
        """Base SSH args with per-instance ControlMaster multiplexing.

        Each provider instance gets its own control socket so concurrent
        workers don't saturate sshd's MaxSessions limit on a single
        multiplexed connection.
        """
        args = ["ssh", "-o", "BatchMode=yes"]
        if self._remote_vm_host:
            ctl_path = f"~/.ssh/cm-osworld-{os.getpid()}-{id(self)}-%r@%h:%p"
            args += [
                "-o",
                "ControlMaster=auto",
                "-o",
                f"ControlPath={ctl_path}",
                "-o",
                "ControlPersist=10m",
            ]
        return args

    def _ssh_run(
        self,
        cmd: list[str],
        *,
        timeout: float,
        max_attempts: int = 5,
        context: str = "ssh",
    ) -> subprocess.CompletedProcess:
        """subprocess.run(cmd) with retry on sshd MaxStartups / transient drops.

        Returns CompletedProcess. Retries only on rc=255 + a transient marker
        in stderr/stdout; any other failure returns immediately so callers
        can inspect rc.
        """
        attempt = 0
        while True:
            attempt += 1
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if r.returncode != 255:
                return r
            combined = f"{r.stderr or ''}\n{r.stdout or ''}".lower()
            if not any(m in combined for m in self._SSH_TRANSIENT_MARKERS):
                return r
            if attempt >= max_attempts:
                return r
            delay = min(0.3 * (2 ** (attempt - 1)), 3.0) + random.uniform(0, 0.5)
            detail = (r.stderr or r.stdout or "").strip()[:200]
            logger.warning(
                "SSH transient on %s (%s) attempt %d/%d: %s; retrying in %.2fs",
                self._remote_vm_host,
                context,
                attempt,
                max_attempts,
                detail,
                delay,
            )
            time.sleep(delay)
