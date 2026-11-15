# Scripts Directory

This directory contains the run scripts, organized by type.

## Evaluation Entrypoints

Use `scripts/bash/run_eval.sh` for new one-run evaluation commands:

```bash
scripts/bash/run_eval.sh --dataset osworld --max_steps 50
scripts/bash/run_eval.sh --dataset scienceboard --max_steps 50
```

`scripts/bash/run_gta.sh` remains the compatibility wrapper for existing OSWorld
GTA1 commands (set `DATASET=ScienceBoard` to route its default result dir / task
manifest). `scripts/bash/GTA1_tunnels_local_ssh.sh` opens SSH tunnels to vLLM
servers on another machine.

### ScienceBoard step budget

ScienceBoard tasks normally run to their own `steps` budget (5/10/15/20 in the
task JSON) and ignore `--max_steps`; `--sb_flat_max_steps` instead gives every
task `--max_steps` (step-budget ablation). These runs match neither `--nums` nor
resume of per-task-budget runs, and the monitor labels them `flat_steps=N`.

### Screenshots over a slow link to the vLLM server

When the VM host reaches the vLLM server over a slow link, resending the
current screenshot plus the history screenshots as base64 on every step is
expensive. Set `POLICY_REMOTE_MEDIA` (policy) and `GTA1_REMOTE_MEDIA`
(grounding) to `<ssh host>:<dir>`, and start the vLLM servers with
`--allowed-local-media-path <dir>`. The client
(`mm_agents/gta1/utils/remote_media.py`) copies each screenshot there once over
SSH, named by its content hash. The request then refers to the file with a
`file://` URL. A PNG screenshot goes as lossless WebP: the same pixels in fewer
bytes. Its data-URL fallback is WebP too, since it crosses the same link. Saved
prompts and token accounting still use the PNG data URLs.

Every vLLM call goes through `create_with_remote_media()` in that module.
Judge and world-model calls use `JUDGE_REMOTE_MEDIA`, which defaults to the
`POLICY_REMOTE_MEDIA` dir. A failed `file://` request is retried with data
URLs. Uploads turn off only when vLLM says it cannot read the file (outside
`--allowed-local-media-path`, missing). A failed copy falls back to the data
URL for that image.

The worker processes on a host share a pool of SSH masters, picked by process
ID. The pool size is `REMOTE_MEDIA_SSH_CONNECTIONS` (default 8). One shared
connection caps all uploads at one TCP window; one connection per worker opens
too many handshakes at once and the remote sshd may reset them. Nothing in this
repo deletes old uploads, so clean the directory yourself.

### Reflink vmstate root for GT-rollout

A GT-rollout env keeps a master vmstate file plus one full copy per candidate
VM on tmpfs. `scripts/bash/mount_vmstate_xfs.sh SIZE` (sudo) mounts a reflink
XFS on a sparse loop image in `/dev/shm`, and
`OSWORLD_QMP_VMSTATE_ROOT=/dev/shm/osworld-qmp-vmstate-xfs` puts the vmstate files there, so the copies
share the master's blocks. Mount once per host after a reboot; a pass whose
host lacks the mount fails at VM launch. See `OSWORLD_QMP_VMSTATE_ROOT` in
`docs/gt_rollout_guide.md`.

### VM disk cache

`cache=none` (O_DIRECT) makes every VM re-read the shared base qcow2 from disk; at ~100 VMs
this saturates the disk (`HOST DISK SATURATED`). The default `OSWORLD_QEMU_DISK_CACHE=auto`
is resolved by `desktop_env/providers/singularity/config.sh` on the VM host itself:
`writeback` when that host has >=512 GiB RAM, else `none`. With writeback the base
image is cached once in reclaimable page cache and shared by all VMs. Export
`OSWORLD_QEMU_DISK_CACHE=none|writeback|...` to override.

## Structure

```
scripts/
├── bash/            # Launchers: run_gta.sh, run_eval.sh, vLLM server and tunnel scripts
├── python/          # Python entrypoints and helpers
│   ├── run_multienv_gta1.py   # Main runner behind run_gta.sh
│   ├── run_multienv*.py       # Other multi-environment runners
│   ├── gta1/                  # CLI args, workers, resume, preflight for run_multienv_gta1.py
│   ├── osworld_runner/        # Per-task step loop, recording, trajectory writing
│   ├── qemu/                  # QMP / HMP / guest-agent helpers
│   └── bake_*.py              # VM image bake scripts
└── *.sh, *.py       # One-off host setup helpers
```

## Usage

**Important**: All scripts should be run from the **project root directory** (not from within the scripts/ directory).

```bash
# From the project root
python scripts/python/run_multienv.py [args]

# Example: Run with OpenAI GPT-4o
python scripts/python/run_multienv.py \
    --provider_name docker \
    --headless \
    --observation_type screenshot \
    --model gpt-4o \
    --max_steps 15 \
    --num_envs 10 \
    --client_password password
```

## Technical Details

The Python scripts in this directory add the project root to `sys.path`, so
imports such as `lib_run_single`, `desktop_env` and `mm_agents` work when the
script is run from the project root.

## Adding New Scripts

If you create a new run script, include the following path setup at the beginning (after standard library imports but before project imports):

```python
# Add project root to path for imports
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

# Now you can import project modules
import lib_run_single
from desktop_env.desktop_env import DesktopEnv
from mm_agents.your_agent import YourAgent
```
