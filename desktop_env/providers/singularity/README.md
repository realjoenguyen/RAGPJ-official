# Singularity provider

Runs the same OSWorld environment as the Docker provider by using the Docker image via Singularity (e.g. on HPC where Docker is not available).

## Requirements

- [Singularity](https://sylabs.io/singularity/) or [Apptainer](https://apptainer.org/) installed and on `PATH`
- Same VM image as Docker: `./docker_vm_data/Ubuntu.qcow2` (downloaded automatically if missing)

## Usage

Use `--providers singularity:<count>` with `run_gta.sh`, or `--provider_name singularity` with the Python runner:

```bash
scripts/bash/run_gta.sh --providers singularity:4 ...
# or call the Python runner with an explicit image path:
python scripts/python/run_multienv_gta1.py --provider_name singularity --path_to_vm docker_vm_data/Ubuntu.qcow2 ...
```

For Apptainer (common on HPC):

```bash
export SINGULARITY_BIN=apptainer
scripts/bash/run_gta.sh --providers singularity:4 ...
```

## Behavior

- **Image**: Uses `docker://happysixd/osworld-docker` (same as Docker; Singularity pulls from Docker Hub).
- **Ports**: Each VM gets its own set of host ports (server from 5000, noVNC from 8006, Chrome from 9222, ...), allocated under a file lock as the first free port at or above each base. The ports of a VM are therefore not known before launch; the runner writes each task's VNC URL into its result directory, and the monitor shows it.
- **VM image**: Uses the same path as Docker (`./docker_vm_data/Ubuntu.qcow2`). Set `SINGULARITY_VM_PATH` to use a pre-downloaded image elsewhere (e.g. on a shared filesystem).
- **Remote host**: If the container runs on a different host (e.g. login node launches on compute node), set `SINGULARITY_REMOTE_HOST` to that hostname so the runner can reach the server.
- **Instance data location**: Per-instance storage, overlay, and overrides are created under the same directory as the VM image (e.g. `docker_vm_data/.singularity-storage/`, `docker_vm_data/.singularity-overlays/`, `docker_vm_data/.singularity-overrides/`) so all VM-related files stay in one place. When `SINGULARITY_SSH_VM_HOST` is set, instance data is on the remote host (`/tmp/osworld-singularity-*`) instead.
- **Cleanup**: When a VM is terminated, these per-instance dirs are removed (under the VM image dir, or on the remote when using `SINGULARITY_SSH_VM_HOST`).

## Launch VMs on a remote host (Python workers on one machine, VMs on another)

To run the Python script (and planner/judge) on one host (the launcher) but launch Singularity VMs on another (the VM host, e.g. `vmhost1`):

1. **Workspace and image on a shared filesystem** so both hosts see the same paths.
2. **Passwordless SSH** from the launcher to the VM host: `ssh vmhost1` must work without a password (e.g. key-based).
3. **Set before running**:
   ```bash
   export SINGULARITY_SSH_VM_HOST=vmhost1
   ```
   Then run `run_gta.sh` (or the Python runner) on the launcher as usual. Containers will start on `vmhost1`; the script will connect to `http://vmhost1:<port>/screenshot` etc. automatically. `run_gta.sh --providers vmhost1:N` does the same per provider entry and can mix local and remote hosts.
4. **Storage on remote**: When `SINGULARITY_SSH_VM_HOST` is set, per-instance storage and overlay (e.g. `data.img`) are created on the remote host (e.g. `/tmp/osworld-singularity-*`), not in the workspace, so VM disk I/O is local and the workspace is not filled. These directories are removed when the VM is terminated.
5. **Cleanup**: Set `SINGULARITY_SSH_HOST=vmhost1` so `terminate_all_instances.sh` cleans up VMs on that host too.
6. **VNC from your own machine**: forward the VM's noVNC port over SSH (through the launcher as a jump host if the VM host is not directly reachable), e.g. `ssh -J <launcher> -L 8006:localhost:<vnc port> vmhost1`, then open `http://localhost:8006/vnc.html?autoconnect=true&password=osworld-public-evaluation`.

## Optional environment variables

| Variable | Description |
|----------|-------------|
| `SINGULARITY_BIN` | Binary name (default: `singularity`; use `apptainer` if needed) |
| `SINGULARITY_VM_PATH` | Path to pre-downloaded VM image (e.g. on shared storage) |
| `SINGULARITY_REMOTE_HOST` | Hostname for requests when container runs on another host |
| `SINGULARITY_SSH_VM_HOST` | If set, launch each container on this host via SSH (Python stays local; VMs run here). Requires a shared-filesystem workspace and passwordless SSH. |
| `SINGULARITY_ORPHAN_SWEEP_INTERVAL_SEC` | Minimum seconds between cross-process orphan sweeps for one host/base (default: `300`; set `0` to sweep on every launch). |
