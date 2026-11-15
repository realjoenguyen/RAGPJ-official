# Running GTA1 with Docker

**Docker here is a direct replacement for AWS**: same GTA1 workflow (planner, grounding, tasks), but VMs run as Docker containers on your machine instead of EC2. No AWS account or credentials needed.

This guide explains how to run GTA1 using the **Docker** provider. Typical use: SSH to a Linux host (written `user@docker-host` below), install Docker and dependencies, then run the agent with Docker-based VMs.

---

## 1. Host and SSH

- **SSH**: `ssh user@docker-host`
- **Assumptions**: Linux host with Docker (and ideally KVM for faster VMs). The repo is available on the host (clone or sync from your dev machine).

---

## 2. Prerequisites on the host

### 2.1 Docker and KVM (recommended)

- **Docker**: [Install Docker Engine](https://docs.docker.com/engine/install/) (or Docker Desktop if you have a GUI).
- **KVM**: For better performance, enable KVM. Check:  
  `egrep -c '(vmx|svm)' /proc/cpuinfo`  
  If &gt; 0, the CPU supports virtualization. Install `qemu-kvm` and ensure `/dev/kvm` exists.

### 2.2 Python environment

From the repo root (e.g. `~/OSWorld`):

```bash
cd /path/to/OSWorld
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# If you use vLLM for planner/judge/grounding, install vLLM as needed
```

### 2.3 Environment variables

- **Planner (OpenAI)**  
  For `o3`: set `OPENAI_API_KEY`.

- **Planner (vLLM, e.g. Qwen)**  
  No API key needed; ensure the vLLM server is reachable (see below).

- **Grounding model**  
  - `GTA1_SERVICE_URL`: URL of the grounding vLLM/API (e.g. `http://localhost:8001/v1`).  
  - `GTA1_MODEL_NAME`: model name (e.g. `Salesforce/GTA1-7B-2507`).  
  - `GTA1_API_KEY`: only if the service requires it (often `EMPTY` for local).

- **Optional**  
  - `HF_ENDPOINT`: e.g. `https://hf-mirror.com` if you use a Hugging Face mirror to download the Docker VM image.

---

## 3. Docker provider overview

- **Provider**: `--provider_name docker` (instead of `aws`).
- **VM image**: The Docker provider uses the image `happysixd/osworld-docker` and, on first run, downloads an Ubuntu VM image (e.g. from Hugging Face) into `./docker_vm_data/` if not already present. You do **not** need to pass `--path_to_vm` unless you want to use a specific `.qcow2` path.
- **No AWS**: No instance launch/termination or AWS credentials; all run locally (or on the machine you SSH into).

See also: `desktop_env/providers/docker/DOCKER_GUIDELINE.md`.

---

## 3.5 Run the launcher on one host with Docker on another

To run `run_gta.sh` on one machine (the launcher) while Docker containers run on another (`user@docker-host`), the Docker API must be reachable from the launcher and the provider must use the Docker host's address for VM connections.

**Step 1 – On the Docker host**  
Expose the Docker daemon on TCP (only on a trusted network):

```bash
# Option A: systemd override (often preferred)
sudo mkdir -p /etc/systemd/system/docker.service.d
echo '[Service]
ExecStart=
ExecStart=/usr/bin/dockerd -H fd:// -H tcp://0.0.0.0:2375' | sudo tee /etc/systemd/system/docker.service.d/override.conf
sudo systemctl daemon-reload
sudo systemctl restart docker
```

If your install uses `daemon.json`, add a `hosts` entry instead (see Docker docs). If your network has a firewall, allow port 2375; if all ports are open, skip that.

**Step 2 – On the launcher**  
Point the client at the remote daemon. You can use **SSH** (no port 2375 or sudo) or **TCP** (requires Step 1).

- **Option A – Docker over SSH** (recommended if you don't have sudo on the Docker host):  
  Set `DOCKER_HOST=ssh://user@host`. The provider connects to the Docker daemon over SSH; no need to open port 2375. Ensure `ssh user@host` from the launcher works (e.g. SSH key or ProxyJump in `~/.ssh/config`). The host used for VM URLs (screenshot server, etc.) is inferred from the URL; set `DOCKER_REMOTE_HOST` to override.

  ```bash
  export DOCKER_HOST=ssh://user@docker-host
  cd /path/to/OSWorld
  ./scripts/bash/run_gta.sh --model qwen 72b --num_envs 10 --port 8000 --provider_name docker
  ```

- **Option B – Docker over TCP** (requires Step 1 on the Docker host):  
  Set `DOCKER_HOST=tcp://host:2375` and `DOCKER_REMOTE_HOST` to the host IP/hostname used for VM URLs.

  ```bash
  export DOCKER_HOST=tcp://docker-host:2375
  export DOCKER_REMOTE_HOST=docker-host
  cd /path/to/OSWorld
  ./scripts/bash/run_gta.sh --model qwen 72b --num_envs 10 --port 8000 --provider_name docker
  ```

- **DOCKER_HOST**: `ssh://user@host` or `tcp://host:2375`.  
- **DOCKER_REMOTE_HOST**: (Optional for SSH.) Host for VM URLs; with `ssh://`, the host is taken from the URL if unset.
- **DOCKER_VM_PATH**: (Optional, for remote Docker.) Path **on the Docker host** to the pre-downloaded VM image (e.g. `/home/user/OSWorld/docker_vm_data/Ubuntu.qcow2`). If set, the client skips downloading the image on the machine where you run the script; the daemon mounts this path.

Planner and grounding (e.g. vLLM) are called from the launcher; run them on a host that the launcher can reach.

---

## 4. Running GTA1 with Docker

**Recommended**: run the Python script directly so you don’t trigger AWS-only logic in `run_gta.sh`. Use the same flags you would with AWS, but set `--provider_name docker` and omit `--region` (or leave it; it’s ignored for Docker).

### 4.1 Planner: OpenAI (o3)

```bash
cd /path/to/OSWorld
source .venv/bin/activate
export OPENAI_API_KEY="your-key"

python scripts/python/run_multienv_gta1.py \
  --headless \
  --observation_type screenshot \
  --planner_model o3 \
  --result_dir ./results \
  --test_all_meta_path evaluation_examples/test_all.json \
  --max_steps 50 \
  --num_envs 1 \
  --provider_name docker \
  --client_password password
```

**Important:** The Docker VM (and standard OSWorld VM per `desktop_env/server/README.md`) uses username `user` and password **`password`**, not `osworld-public-evaluation`. Use `--client_password password` so sudo/auth dialogs succeed.

### 4.2 Planner: Qwen (vLLM)

1. **Start the planner vLLM** on the host (e.g. port 8000):

   ```bash
   # Example (adjust model and port as in your setup):
   vllm serve Qwen/Qwen2.5-VL-7B-Instruct --host 0.0.0.0 --port 8000 --trust-remote-code
   ```

2. **Run GTA1** with Docker:

   ```bash
   export VLLM_PLANNER_BASE_URL="http://localhost:8000/v1"
   export VLLM_PLANNER_API_KEY="EMPTY"

   python scripts/python/run_multienv_gta1.py \
     --headless \
     --observation_type screenshot \
     --planner_model "Qwen/Qwen2.5-VL-7B-Instruct" \
     --use_vllm_planner \
     --vllm_planner_base_url "$VLLM_PLANNER_BASE_URL" \
     --vllm_planner_api_key "$VLLM_PLANNER_API_KEY" \
     --result_dir ./results \
     --test_all_meta_path evaluation_examples/test_all.json \
     --max_steps 50 \
    --num_envs 1 \
    --provider_name docker \
    --client_password password
   ```

If the planner runs on another machine, set `VLLM_PLANNER_BASE_URL` to that host (e.g. `http://docker-host:8000/v1` when calling from the same host).

### 4.3 Using `run_gta.sh` with Docker

You can still use the wrapper script by setting `PROVIDER_NAME=docker` and **not** using AWS-only options:

```bash
cd /path/to/OSWorld
source .venv/bin/activate
export PROVIDER_NAME=docker

# Example: Qwen (ensure planner vLLM is already running on PLANNER_PORT)
./scripts/bash/run_gta.sh --model qwen --num_envs 1 --port 8000
```

Notes:

- Do **not** rely on `AWS_PINNED_INSTANCE_ID` or `AWS_PINNED_INSTANCE_IDS` when using Docker; leave them unset (or remove from `.env`) so the script doesn’t try to launch or pin AWS instances.
- Cleanup in `run_gta.sh` only terminates AWS instances; with Docker it effectively no-ops.

---

## 5. Ports and services

| Service    | Default port | Env / flag |
|-----------|--------------|------------|
| Planner vLLM | 8000      | `VLLM_PLANNER_BASE_URL`, `--port` in run_gta.sh |
| Judge vLLM   | 8003      | `VLLM_JUDGE_BASE_URL`, `--judge_seperate_vllm` |
| Grounding    | (your choice) | `GTA1_SERVICE_URL` |

When running over SSH, use `localhost` for services on the same host; if services run on another machine, set the URLs to that host (e.g. `http://docker-host:8000/v1`).

---

## 6. Paths and result layout

- **Repo root**: All commands assume you are in the OSWorld repo root (e.g. `/path/to/OSWorld` or `~/OSWorld`).
- **Results**: Same as AWS: `--result_dir` (default `./results`) and under it `action_space/observation_type/model/run_<timestamp>/...`.
- **VM data**: Docker provider stores downloaded VM data under `./docker_vm_data/` (see `desktop_env/providers/docker/manager.py`).

---

## 7. Quick copy-paste (single env, Qwen planner on host)

```bash
ssh user@docker-host
cd /path/to/OSWorld
source .venv/bin/activate
export PROVIDER_NAME=docker
# Start planner in another terminal if not already running:
#   vllm serve Qwen/Qwen2.5-VL-7B-Instruct --host 0.0.0.0 --port 8000 --trust-remote-code
./scripts/bash/run_gta.sh --model qwen --num_envs 1 --port 8000
```

For **direct Python** (no `run_gta.sh`):

```bash
python scripts/python/run_multienv_gta1.py \
  --headless --observation_type screenshot \
  --planner_model "Qwen/Qwen2.5-VL-7B-Instruct" --use_vllm_planner \
  --vllm_planner_base_url "http://localhost:8000/v1" --vllm_planner_api_key EMPTY \
  --result_dir ./results --test_all_meta_path evaluation_examples/test_all.json \
  --max_steps 50   --num_envs 1 --provider_name docker \
  --client_password password
```

---

## 8. Open VNC from your own machine

The Docker VM serves noVNC on port 8006 of the Docker host. To open the desktop in a browser on your own machine, use an SSH tunnel so that `localhost:8006` forwards to the Docker host's port 8006.

**Option A – you can SSH to the Docker host directly**:

On your machine (leave this terminal open):

```bash
ssh -L 8006:127.0.0.1:8006 user@docker-host
```

Then open in your browser: **http://localhost:8006/vnc.html**

**Option B – you can only reach the launcher** (use it as a jump host):

```bash
ssh -L 8006:docker-host:8006 user@launcher
```

Then open in your browser: **http://localhost:8006/vnc.html**

---

## 9. Troubleshooting

- **Authentication / sudo dialog fails ("Sorry, that didn't work")**: The Docker VM uses password **`password`** (username `user`), not `osworld-public-evaluation`. Pass `--client_password password` (see §4).
- **“VM failed to become ready”**: Ensure Docker has enough resources and, if available, that `/dev/kvm` is present and the container can use it (see provider code: `devices` and `cap_add`).
- **Planner unreachable**: If using vLLM, ensure the server is listening on `0.0.0.0` or the address you use in `VLLM_PLANNER_BASE_URL`, and that no firewall blocks the port.
- **Grounding errors**: Check `GTA1_SERVICE_URL` and that the grounding service is up and reachable from the host where `run_multienv_gta1.py` runs.
- **First run slow**: The first run may download the VM image (Hugging Face); use `HF_ENDPOINT` for a mirror if needed.
- **VNC not loading**: Use the SSH tunnel in §8; do not open `http://docker-host:8006` directly unless your machine is on the same network and the firewall allows it.
