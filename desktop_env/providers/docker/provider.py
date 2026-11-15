import fcntl
import logging
import os
import random
import subprocess
import time
import docker
import psutil
import requests

from desktop_env.providers.base import DEFAULT_RAM_SIZE, Provider

logger = logging.getLogger("desktopenv.providers.docker.DockerProvider")
logger.setLevel(logging.INFO)

WAIT_TIME = 3
RETRY_INTERVAL = 1

_MEMORY_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
}


def _parse_memory_bytes(raw, default_unit="g"):
    value = (raw or "").strip()
    if not value:
        return None

    number = []
    unit = []
    for char in value:
        if char.isdigit() or char == ".":
            if unit:
                return None
            number.append(char)
        elif not char.isspace():
            unit.append(char.lower())

    if not number:
        return None
    multiplier = _MEMORY_UNITS.get("".join(unit) or default_unit.lower())
    if multiplier is None:
        return None
    try:
        parsed = int(float("".join(number)) * multiplier)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _docker_per_vm_memory_budget_bytes(ram_size=None):
    explicit = (
        os.environ.get("DOCKER_PER_VM_RAM_GB")
        or os.environ.get("DOCKER_VM_RAM_BUDGET_GB")
        or os.environ.get("DOCKER_PER_VM_RAM_BUDGET_GB")
    )
    parsed = _parse_memory_bytes(explicit, default_unit="g")
    if parsed is not None:
        return parsed

    ram_bytes = _parse_memory_bytes(
        ram_size or os.environ.get("RAM_SIZE", DEFAULT_RAM_SIZE["docker"]),
        default_unit="g",
    )
    if ram_bytes is None:
        ram_bytes = _parse_memory_bytes(DEFAULT_RAM_SIZE["docker"], default_unit="g")
    if ram_bytes is None:
        ram_bytes = 4 * 1024**3

    overhead_bytes = _parse_memory_bytes(
        os.environ.get("DOCKER_VM_OVERHEAD_GB", "0.5"),
        default_unit="g",
    )
    if overhead_bytes is None:
        overhead_bytes = int(0.5 * 1024**3)
    return max(1, ram_bytes + max(0, overhead_bytes))


class PortAllocationError(Exception):
    pass


class DockerProvider(Provider):
    def _build_client(self):
        """Create a Docker SDK client from current environment."""
        docker_host = (os.environ.get("DOCKER_HOST") or "").strip()
        self._docker_host = docker_host
        self._docker_over_ssh = docker_host.startswith("ssh://")
        default_max_attempts = 3 if self._docker_over_ssh else 2
        try:
            max_attempts = max(
                1,
                int(
                    os.environ.get(
                        "DOCKER_CLIENT_MAX_RETRIES", str(default_max_attempts)
                    )
                ),
            )
        except (TypeError, ValueError):
            max_attempts = default_max_attempts
        init_jitter_max = 0.0
        if self._docker_over_ssh:
            try:
                init_jitter_max = max(
                    0.0,
                    float(os.environ.get("DOCKER_SSH_INIT_JITTER_MAX_SECONDS", "0")),
                )
            except (TypeError, ValueError):
                init_jitter_max = 0.0
        attempt = 0
        while True:
            attempt += 1
            if self._docker_over_ssh and attempt == 1 and init_jitter_max > 0:
                # De-phase simultaneous SSH handshakes across workers.
                jitter = random.uniform(0.0, init_jitter_max)
                if jitter > 0.05:
                    logger.info(
                        "Applying Docker SSH init jitter: %.2fs (DOCKER_HOST=%s)",
                        jitter,
                        docker_host,
                    )
                    time.sleep(jitter)
            try:
                if self._docker_over_ssh:
                    logger.info("Using Docker over SSH: %s", docker_host)
                    client = docker.DockerClient(
                        base_url=docker_host, use_ssh_client=True
                    )
                else:
                    client = docker.from_env()
                return client
            except Exception as e:
                if attempt < max_attempts and self._looks_like_transport_error(e):
                    backoff = min(8.0, float(2 ** (attempt - 1)))
                    backoff += random.uniform(0.0, 0.5)
                    logger.warning(
                        "Transient Docker client init failure (attempt %d/%d). "
                        "Retrying in %.1fs. Error: %s",
                        attempt,
                        max_attempts,
                        backoff,
                        e,
                    )
                    time.sleep(backoff)
                    continue
                raise

    def _reset_client(self):
        """Recreate Docker SDK client (for transient transport errors)."""
        try:
            if getattr(self, "client", None) is not None:
                self.client.close()
        except Exception:
            pass
        self.client = self._build_client()

    @staticmethod
    def _looks_like_transport_error(exc: Exception) -> bool:
        """Detect transient Docker transport errors (SSH/TCP connection drops)."""
        msg = str(exc).lower()
        return any(
            token in msg
            for token in (
                "broken pipe",
                "connection aborted",
                "connection reset",
                "remote disconnected",
                "connection closed by remote host",
                "kex_exchange_identification",
                "eof",
                "unexpected eof",
                "protocolerror",
                "transport endpoint is not connected",
                "timed out",
                "timeout",
                "ssh",
            )
        )

    def __init__(self, region: str):
        # Remote Docker: TCP (tcp://host:2375) or SSH (ssh://user@host).
        self.client = self._build_client()

        # Docker VMs typically boot the OSWorld server quickly; use a shorter default
        # initial connect delay than AWS unless the user explicitly overrides it.
        if "SETUP_CONNECT_INITIAL_DELAY" not in os.environ:
            os.environ["SETUP_CONNECT_INITIAL_DELAY"] = "5"

        self.server_port = None
        self.vnc_port = None
        self.chromium_port = None
        self.vlc_port = None
        self.container = None

        # Auto-shutdown timeout in seconds (default: 3600 = 60 minutes).
        # Set VM_TIMEOUT_SECONDS env var to override, or 0 to disable.
        # The timer runs INSIDE the container so it survives host process exit.
        try:
            self._vm_timeout = int(os.environ.get("VM_TIMEOUT_SECONDS", "3600"))
        except (TypeError, ValueError):
            self._vm_timeout = 0
        self.environment = {
            "DISK_SIZE": "32G",
            "RAM_SIZE": os.environ.get("RAM_SIZE", DEFAULT_RAM_SIZE["docker"]),
            "CPU_CORES": "2",
        }  # Modify if needed

    def _docker_host_for_requests(self) -> str:
        """Host for HTTP requests to container ports (VM server, etc.). Remote Docker => that host; else localhost."""
        host = os.environ.get("DOCKER_REMOTE_HOST")
        if host:
            return host
        # Infer from DOCKER_HOST=ssh://user@host so VM URLs point at the host where containers run
        docker_host = (os.environ.get("DOCKER_HOST") or "").strip()
        if docker_host.startswith("ssh://"):
            # e.g. ssh://user@docker-host or ssh://user@docker-host:22
            part = docker_host[6:].split("@")[-1].split("/")[0]
            host = part.rsplit(":", 1)[0] if ":" in part else part
            if host:
                return host
        return "localhost"

    def _docker_daemon_is_remote(self) -> bool:
        """Best-effort check whether Docker daemon runs on a remote host."""
        if (os.environ.get("DOCKER_REMOTE_HOST") or "").strip():
            return True

        docker_host = (os.environ.get("DOCKER_HOST") or "").strip().lower()
        if docker_host.startswith("ssh://"):
            return True
        if docker_host.startswith("tcp://"):
            endpoint = docker_host[6:].split("/", 1)[0]
            host = endpoint.rsplit(":", 1)[0] if ":" in endpoint else endpoint
            return host not in {"localhost", "127.0.0.1", "::1"}
        return False

    def _docker_host_available_ram_bytes(self):
        if self._docker_daemon_is_remote():
            docker_host = (os.environ.get("DOCKER_HOST") or "").strip()
            remote_host = None
            if docker_host.startswith("ssh://"):
                remote_host = docker_host[6:].split("/")[0]
            remote_host = (
                remote_host or os.environ.get("DOCKER_REMOTE_HOST", "").strip()
            )
            if remote_host:
                ssh_target = (
                    remote_host.rsplit(":", 1)[0]
                    if ":" in remote_host.rsplit("@", 1)[-1]
                    else remote_host
                )
                out = subprocess.check_output(
                    [
                        "ssh",
                        "-o",
                        "ConnectTimeout=5",
                        ssh_target,
                        "awk '/MemAvailable/ {print $2 * 1024; exit}' /proc/meminfo",
                    ],
                    timeout=10,
                    text=True,
                ).strip()
                return int(float(out)), ""
        return int(psutil.virtual_memory().available), ""

    @staticmethod
    def _looks_like_kvm_mount_error(exc: Exception) -> bool:
        """Detect Docker API errors related to /dev/kvm device passthrough."""
        msg = str(exc).lower()
        return "/dev/kvm" in msg and (
            "no such file" in msg
            or "not found" in msg
            or "invalid mount config" in msg
            or "invalid device" in msg
            or "operation not permitted" in msg
            or "permission denied" in msg
        )

    def _get_used_ports(self):
        """Deprecated: previously used for manual host port allocation. Kept for backward
        compatibility but no longer used now that Docker's dynamic port mapping is used."""
        return set()

    def _wait_for_vm_ready(self, timeout: int = 300):
        """Wait for VM to be ready by checking screenshot endpoint."""
        start_time = time.time()
        host = self._docker_host_for_requests()
        check_count = 0

        def check_screenshot():
            try:
                response = requests.get(
                    f"http://{host}:{self.server_port}/screenshot", timeout=(10, 10)
                )
                return response.status_code == 200
            except Exception:
                return False

        while time.time() - start_time < timeout:
            if check_screenshot():
                return True
            check_count += 1
            if check_count == 1 or check_count % 10 == 0:
                logger.info(
                    "Checking if virtual machine is ready... (attempt %d)",
                    check_count,
                )
            time.sleep(RETRY_INTERVAL)

        raise TimeoutError("VM failed to become ready within timeout period")

    def _ensure_vm_packages(self) -> None:
        """Install xdotool/xclip on the VM if missing (needed for typing special chars)."""
        host = self._docker_host_for_requests()
        url = f"http://{host}:{self.server_port}/execute"
        cmd = (
            "dpkg -s xdotool xclip >/dev/null 2>&1 || "
            "(echo 'password' | sudo -S apt-get update -qq && "
            "echo 'password' | sudo -S DEBIAN_FRONTEND=noninteractive apt-get install -y -qq xdotool xclip)"
        )
        try:
            r = requests.post(url, json={"command": cmd, "shell": True}, timeout=60)
            if r.status_code == 200:
                logger.info("VM packages OK (xdotool, xclip)")
            else:
                logger.warning("VM package install returned status %d", r.status_code)
        except Exception as e:
            logger.warning("Failed to ensure VM packages: %s", e)

    def _schedule_container_self_destruct(self):
        """Schedule the container to stop itself after VM_TIMEOUT_SECONDS.

        Runs a background process INSIDE the container (via docker exec) that
        sleeps for the timeout then sends SIGTERM to PID 1, causing the
        container to exit. This survives host process crashes/disconnects
        because the timer lives in the container, not the host.
        """
        if self._vm_timeout <= 0 or self.container is None:
            return
        cmd = f"sleep {self._vm_timeout} && pkill -9 qemu-system 2>/dev/null; kill 1"
        try:
            self.container.exec_run(
                ["sh", "-c", cmd],
                detach=True,
            )
            logger.info(
                "Container self-destruct scheduled in %d seconds (%.1f minutes)",
                self._vm_timeout,
                self._vm_timeout / 60.0,
            )
        except Exception as e:
            logger.warning("Failed to schedule container self-destruct: %s", e)

    def start_emulator(
        self,
        path_to_vm: str,
        headless: bool,
        os_type: str,
        on_launch_accepted=None,
    ):
        # Start Docker container and let Docker assign host ports dynamically.
        # We then read back the chosen host ports from container.attrs so
        # concurrent workers do not need a shared lock for port allocation.

        # RAM guard: serialize check+launch, then require at least one full
        # Docker VM slot from MemAvailable / per-VM budget.
        legacy_min_ram_gb = os.environ.get("DOCKER_MIN_RAM_GB")
        ram_check_enabled = (legacy_min_ram_gb or "").strip() != "0"
        per_vm_budget = _docker_per_vm_memory_budget_bytes(
            self.environment.get("RAM_SIZE", DEFAULT_RAM_SIZE["docker"])
        )
        legacy_min_bytes = _parse_memory_bytes(legacy_min_ram_gb, default_unit="g")
        if legacy_min_bytes is not None:
            per_vm_budget = max(per_vm_budget, legacy_min_bytes)

        # Determine lock file path keyed by Docker host (so different hosts
        # don't block each other, but same-host launches serialize).
        docker_host_id = (
            (os.environ.get("DOCKER_HOST") or "local")
            .replace("/", "_")
            .replace(":", "_")
        )
        lock_path = os.path.join("/tmp", f"osworld_docker_launch_{docker_host_id}.lock")

        lock_fd = None
        try:
            # Acquire lock before RAM check so check+launch is atomic.
            lock_fd = open(lock_path, "w")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

            if ram_check_enabled:
                try:
                    available_bytes, _ = self._docker_host_available_ram_bytes()
                    available_slots = available_bytes // per_vm_budget
                    if available_slots < 1:
                        raise RuntimeError(
                            "Not enough RAM on Docker host: "
                            f"{available_bytes / (1024**3):.1f} GB available, "
                            f"0 Docker slots fit at "
                            f"{per_vm_budget / (1024**3):.1f} GB each. "
                            f"Reduce num_envs or wait for other VMs to finish. "
                            f"Set DOCKER_MIN_RAM_GB=0 to disable this check."
                        )
                    logger.info(
                        "RAM check OK: %.1f GB available on Docker host "
                        "(%d Docker slot(s) at %.1f GB each)",
                        available_bytes / (1024**3),
                        available_slots,
                        per_vm_budget / (1024**3),
                    )
                except RuntimeError:
                    raise
                except Exception as e:
                    raise RuntimeError(
                        f"Could not check Docker host RAM before launch: {e}"
                    ) from e

        except RuntimeError:
            if lock_fd:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                lock_fd.close()
            raise
        # Lock is held — container creation below will release it after
        # Docker accepts the request (the container is queued/starting).

        try:
            # Runtime env for this launch only (do not mutate shared default env).
            runtime_env = dict(self.environment)

            daemon_is_remote = self._docker_daemon_is_remote()
            local_kvm_exists = os.path.exists("/dev/kvm")
            local_kvm_writable = local_kvm_exists and os.access("/dev/kvm", os.W_OK)
            try_kvm = daemon_is_remote or local_kvm_exists

            if daemon_is_remote:
                logger.info(
                    "Remote Docker daemon detected; attempting /dev/kvm passthrough on daemon host."
                )
            elif local_kvm_writable:
                logger.info("KVM device found locally, using hardware acceleration")
            elif local_kvm_exists:
                logger.info(
                    "Local /dev/kvm exists but is not writable by the current user; "
                    "attempting passthrough via Docker daemon."
                )
            else:
                raise RuntimeError(
                    "KVM is required for Docker VMs, but local /dev/kvm is missing."
                )

            def _run_container(devices):
                # Hard memory limit: RAM_SIZE for QEMU + 512MB container overhead.
                # Prevents a single VM from consuming all host memory.
                _ram_str = runtime_env.get("RAM_SIZE", DEFAULT_RAM_SIZE["docker"])
                try:
                    _ram_val = float(_ram_str.rstrip("GgMm"))
                    _ram_unit = (
                        _ram_str[-1].lower()
                        if _ram_str[-1].lower() in ("g", "m")
                        else "g"
                    )
                    if _ram_unit == "g":
                        _mem_limit = f"{_ram_val + 0.5:.1f}g"
                    else:
                        _mem_limit = f"{int(_ram_val + 512)}m"
                except (ValueError, IndexError):
                    _mem_limit = "3g"
                return self.client.containers.run(
                    "happysixd/osworld-docker",
                    environment=runtime_env,
                    cap_add=["NET_ADMIN"],
                    devices=devices,
                    volumes={
                        os.path.abspath(path_to_vm): {
                            "bind": "/System.qcow2",
                            "mode": "ro",
                        }
                    },
                    ports={
                        "8006/tcp": None,  # VNC
                        "5000/tcp": None,  # OSWorld server
                        "9222/tcp": None,  # Chrome devtools
                        "8080/tcp": None,  # VLC
                    },
                    mem_limit=_mem_limit,
                    detach=True,
                )

            devices = ["/dev/kvm"] if try_kvm else []
            default_start_attempts = (
                3 if getattr(self, "_docker_over_ssh", False) else 2
            )
            try:
                max_start_attempts = max(
                    1,
                    int(
                        os.environ.get(
                            "DOCKER_CONTAINER_START_MAX_RETRIES",
                            str(default_start_attempts),
                        )
                    ),
                )
            except (TypeError, ValueError):
                max_start_attempts = default_start_attempts
            attempt = 0
            while True:
                attempt += 1
                try:
                    # Let Docker pick free host ports for each exposed container port.
                    self.container = _run_container(devices)
                    break
                except docker.errors.APIError as e:
                    if devices and self._looks_like_kvm_mount_error(e):
                        raise RuntimeError(
                            "KVM is required for Docker VMs, but the Docker daemon "
                            "rejected /dev/kvm passthrough."
                        ) from e
                    if (
                        attempt < max_start_attempts
                        and self._looks_like_transport_error(e)
                    ):
                        logger.warning(
                            "Transient Docker API transport error during container start "
                            "(attempt %d/%d). Reconnecting and retrying. Error: %s",
                            attempt,
                            max_start_attempts,
                            e,
                        )
                        try:
                            self._reset_client()
                        except Exception as reset_e:
                            if (
                                attempt < max_start_attempts
                                and self._looks_like_transport_error(reset_e)
                            ):
                                logger.warning(
                                    "Docker client reconnect failed after API error "
                                    "(attempt %d/%d). Retrying anyway. Error: %s",
                                    attempt,
                                    max_start_attempts,
                                    reset_e,
                                )
                                time.sleep(min(3, attempt + 1))
                                continue
                            raise
                        time.sleep(min(2, attempt))
                        continue
                    raise
                except (
                    requests.exceptions.ConnectionError,
                    requests.exceptions.ReadTimeout,
                    requests.exceptions.ChunkedEncodingError,
                    docker.errors.DockerException,
                    OSError,
                    BrokenPipeError,
                ) as e:
                    if (
                        attempt < max_start_attempts
                        and self._looks_like_transport_error(e)
                    ):
                        logger.warning(
                            "Transient Docker transport error during container start "
                            "(attempt %d/%d). Reconnecting and retrying. Error: %s",
                            attempt,
                            max_start_attempts,
                            e,
                        )
                        try:
                            self._reset_client()
                        except Exception as reset_e:
                            if (
                                attempt < max_start_attempts
                                and self._looks_like_transport_error(reset_e)
                            ):
                                logger.warning(
                                    "Docker client reconnect failed after transport error "
                                    "(attempt %d/%d). Retrying anyway. Error: %s",
                                    attempt,
                                    max_start_attempts,
                                    reset_e,
                                )
                                time.sleep(min(3, attempt + 1))
                                continue
                            raise
                        time.sleep(min(2, attempt))
                        continue
                    raise

            # Release the launch lock now that Docker has accepted the container.
            # This lets the next worker proceed with its own RAM check + launch.
            if lock_fd:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                lock_fd.close()
                lock_fd = None

            # Reload to get up-to-date NetworkSettings
            self.container.reload()
            ports = (
                self.container.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
            )

            def _host_port(key: str) -> int:
                mappings = ports.get(key)
                if not mappings:
                    raise RuntimeError(f"No host port mapping found for {key}")
                host = mappings[0].get("HostPort")
                if not host:
                    raise RuntimeError(
                        f"Invalid host port mapping for {key}: {mappings}"
                    )
                return int(host)

            self.vnc_port = _host_port("8006/tcp")
            self.server_port = _host_port("5000/tcp")
            self.chromium_port = _host_port("9222/tcp")
            self.vlc_port = _host_port("8080/tcp")

            logger.info(
                "Started container with ports - VNC: %s, Server: %s, Chrome: %s, VLC: %s",
                self.vnc_port,
                self.server_port,
                self.chromium_port,
                self.vlc_port,
            )

            if callable(on_launch_accepted):
                on_launch_accepted()

            # Wait for VM to be ready
            self._wait_for_vm_ready()
            self._ensure_vm_packages()

            # Schedule in-container self-destruct if configured
            self._schedule_container_self_destruct()

        except Exception as e:
            # Release the launch lock if still held (e.g. container creation failed)
            if lock_fd:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    lock_fd.close()
                except Exception:
                    pass
            # Clean up if anything goes wrong
            if self.container:
                try:
                    self.container.stop()
                    self.container.remove()
                except:
                    pass
            raise e

    def get_ip_address(self, path_to_vm: str) -> str:
        if not all(
            [self.server_port, self.chromium_port, self.vnc_port, self.vlc_port]
        ):
            raise RuntimeError("VM not started - ports not allocated")
        host = self._docker_host_for_requests()
        return f"{host}:{self.server_port}:{self.chromium_port}:{self.vnc_port}:{self.vlc_port}"

    def save_state(self, path_to_vm: str, snapshot_name: str):
        raise NotImplementedError("Snapshots not available for Docker provider")

    def revert_to_snapshot(self, path_to_vm: str, snapshot_name: str):
        self.stop_emulator(path_to_vm)

    def stop_emulator(self, path_to_vm: str, region=None, *args, **kwargs):
        # Note: region parameter is ignored for Docker provider
        # but kept for interface consistency with other providers
        if self.container:
            logger.info("Stopping VM...")
            container_id = self.container.id
            try:
                # Kill QEMU inside container first to prevent orphan processes on host
                self.container.exec_run(["pkill", "-9", "qemu-system"], detach=False)
            except Exception:
                pass
            try:
                self.container.stop(timeout=10)
                self.container.remove(force=True)
                # Verify container is actually gone before returning.
                # Prevents resource overcommit when the next task starts a new container
                # while the old one's resources haven't been fully freed.
                for _check in range(5):
                    try:
                        self.client.containers.get(container_id)
                        time.sleep(1)  # still exists, wait
                    except docker.errors.NotFound:
                        break  # confirmed gone
                    except Exception:
                        break  # API error, assume gone
            except Exception as e:
                logger.error(f"Error stopping container: {e}")
                # Force-remove as fallback
                try:
                    self.client.containers.get(container_id).remove(force=True)
                except Exception:
                    pass
            finally:
                self.container = None
                self.server_port = None
                self.vnc_port = None
                self.chromium_port = None
                self.vlc_port = None
