
This repository is the official implementation of *Current Computer-Use
Agents Gain Little Benefit from World Models Beyond Tutorials*
([arXiv:2611.04073](https://arxiv.org/abs/2611.04073)).

## RAG-PolicyJudge (RAG-PJ)

![Overview of RAG-PJ](docs/figures/rag_pj.png)

*Overview of RAG-PJ. Given (1) the instruction, current screenshot and
trajectory history, (2) a tutorial-conditioned policy proposes candidate
actions, (3) a tutorial-conditioned judge selects one, and (4) a grounding
model maps it to keyboard and mouse inputs.*

RAG-PJ is a policy-judge agent that reads a tutorial for the task at hand. At
every step:

1. The **policy** sees the screenshot, the history and the tutorial, and
   proposes several candidate actions.
2. The **judge** sees the same tutorial and picks one candidate.
3. A grounding model turns the chosen action into a click or keystroke in the
   VM.

There is no world model in RAG-PJ itself. To measure what a world model adds
on top of tutorials, the repository also runs the same agent with rollouts:

| Variant | Flag | What the judge sees for each candidate |
| --- | --- | --- |
| RAG-PJ | `--policy_judge --rag_policy --rag_judge` | The action only |
| + text world model (R-WoM) | `--rwom --rag_policy` | A predicted description of the next states |
| + oracle rollout (GT-rollout) | `--gt_rollout` | The real next screenshot, from executing the action on a cloned VM |

### Run RAG-PJ

After the [setup](#prerequisites-and-setup) below, with the policy, judge and
grounding endpoints up, run RAG-PJ on one OSWorld task:

```bash
./scripts/bash/run_gta.sh \
  --model qwen --providers singularity:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --policy_judge --rag_policy --rag_judge
```

Drop `--task_id ...` to run all of OSWorld-Tutorial, and raise the count in
`--providers singularity:<count>` to run more VMs in parallel (or use
`docker:<count>`). For ScienceBoard-Tutorial, put `DATASET=ScienceBoard` in
front and use a task such as `Celestia/A-01`. Scores are written to
`results/` (see [Outputs](#outputs)); watch a run live with
`python monitor/main.py`.

The other modes and the two rollout variants are in
[Running OSWorld](#running-osworld).

## Benchmarks

We pair two desktop benchmarks with tutorials, so an agent can read how a task
is done before (or while) doing it. Both run on the
[official OSWorld codebase](https://github.com/xlang-ai/OSWorld), extended
with our task definitions, evaluators, [GTA1](https://arxiv.org/abs/2507.05791)
policy/judge runners, and VM providers.

| Benchmark | Tasks | Apps | Tutorials |
| --- | --- | --- | --- |
| [OSWorld-Tutorial](OSTutorial/human/) | 360 | 8 categories | 120 human-verified, 240 AI-generated |
| [ScienceBoard-Tutorial](tutorial_scienceboard/) | 169 | 6 scientific apps | 169 AI-generated |

### OSWorld-Tutorial

[OSWorld](https://os-world.github.io/) asks multimodal agents to finish real
desktop tasks inside a virtual machine. OSWorld-Tutorial gives each task a
step-by-step tutorial with text and screenshots. It covers 360
OSWorld-Verified tasks across all eight categories. For 120 of them (33%) we
found and checked a human-written tutorial online. The other 240 (67%) use an
AI-generated tutorial.

### ScienceBoard-Tutorial

[ScienceBoard](https://github.com/OS-Copilot/ScienceBoard) moves the same
setup into scientific software. ScienceBoard-Tutorial adds a tutorial to every
task in its VM tier: 169 tasks over Celestia (33), ChimeraX (29), GrassGIS
(34), KAlgebra (31), Lean (26) and TeXstudio (16).

Each tutorial was written by Gemini (`gemini-3.8-flash`), grounded on a
reference page for that task, such as the Celestia wikibook. The reference
URLs are listed in [`scienceboard_url_lookup.csv`](scienceboard_url_lookup.csv).
Tutorials live at `tutorial_scienceboard/<app>/<task_id>/`, with the app name
in lower case (for example `tutorial_scienceboard/celestia/A-01/`). Each folder
holds `article_markdown.md` (the tutorial) and `meta.json` (task, source URL
and generator).

Lean tasks ship with a placeholder evaluator upstream, so they run but cannot
be scored. That leaves 143 scorable tasks.

<!-- GTA1's retrieval-augmented modes use `OSTutorial/human` by default, -->
<!-- though another tutorial source can be configured. -->

## Prerequisites and setup

Run commands below from the repository root.

Upstream OSWorld and ScienceBoard are read-only git submodules at
`benchmarks/OSWorld_OG` and `benchmarks/ScienceBoard_OG`. `desktop_env` and
`ScienceBoard/sci` load any module we do not override from them. Check them out
before the first run:

```bash
git submodule update --init
```

<!-- - Python 3.10 or newer.
- Conda (or a compatible environment manager).
- A working VM provider: Docker, Singularity/Apptainer, or another provider
  supported by OSWorld.
- A bootable OSWorld VM image and the permissions, virtualization support, and
  network access required by the selected provider.
- OpenAI-compatible policy/planner, grounding, and, when needed, judge
  endpoints. Local vLLM servers are one supported deployment style. -->

Some OSWorld tasks need a Google account, Google Drive credentials or a proxy.
Follow upstream's guide for those:
[`benchmarks/OSWorld_OG/SETUP_GUIDELINE.md`](https://github.com/xlang-ai/OSWorld/blob/main/SETUP_GUIDELINE.md).

Create the project environment from the checked-in definition:

```bash
conda env create -f environment.yml
conda activate osworld
python --version  # must be 3.10 or newer
```

If the environment already exists, update it and activate it again:

```bash
conda env update -f environment.yml --prune
conda activate osworld
```

### VM and provider setup

Make an OSWorld Ubuntu VM image available to the provider. The conventional
repository-relative location is:

```text
docker_vm_data/Ubuntu.qcow2
```

Private image downloads (Hugging Face sign-in required):

- [`Ubuntu.qcow2`](https://huggingface.co/datasets/realjoenguyen/ubuntu-osworld-tutorial/blob/main/Ubuntu.qcow2)
  — VM disk shared by the Docker and Singularity providers.
- [`happysixd_osworld-docker.sif`](https://huggingface.co/datasets/realjoenguyen/ubuntu-osworld-tutorial/blob/main/happysixd_osworld-docker.sif)
  — prebuilt Singularity runtime image.

We support two VM providers, Docker and Singularity. Both boot the same
OSWorld container and disk image, so policy-only, policy-judge, RAG and R-WoM
runs behave the same on either. Pick with `--providers docker:<count>` or
`--providers singularity:<count>`.

| Provider | Use it when | GT-rollout |
| --- | --- | --- |
| Docker | Docker and QEMU/KVM are available, e.g. a workstation | Not supported |
| Singularity | No Docker, e.g. most HPC clusters | Required |

GT-rollout (`--gt_rollout`, `--parallel_rollout`) runs only on Singularity. It
snapshots the live VM and restores it for every candidate action, and that
path is built on the Singularity provider.

### Singularity VM

The Singularity provider runs the OSWorld container through
[Singularity](https://sylabs.io/singularity/) or
[Apptainer](https://apptainer.org/). It needs:

- `singularity` or `apptainer` on `PATH`. For Apptainer, set
  `export SINGULARITY_BIN=apptainer`.
- KVM on the machine that runs the VM. Check that `/dev/kvm` exists and is
  readable and writable by you.

Put both downloads in `docker_vm_data/`:

```text
docker_vm_data/
  Ubuntu.qcow2                     # OSWorld guest disk
  ScienceBoard.qcow2               # ScienceBoard guest disk (ScienceBoard runs only)
  happysixd_osworld-docker.sif     # container runtime
```

If the `.sif` is missing, the provider pulls `docker://happysixd/osworld-docker`
once and caches it there. Downloading the prebuilt file avoids that pull. Each
VM boots from a throwaway overlay, so the `.qcow2` files are never modified.

Start a run with `singularity:<count>` as the provider. The count is the
number of VMs run in parallel:

```bash
./scripts/bash/run_gta.sh \
  --model qwen --providers singularity:4 --max_steps 50 \
  --policy_only
```

Each VM gets its own ports: VNC on `8006 + i` and the in-guest server on
`5000 + i`, where `i` is the worker index. To watch VM 0 from your laptop,
forward its port and open the noVNC page:

```bash
ssh -L 8006:localhost:8006 <vm-host>
# then open http://localhost:8006/vnc.html?autoconnect=true&password=osworld-public-evaluation
```

Useful environment variables:

| Variable | Use |
| --- | --- |
| `SINGULARITY_BIN` | `apptainer` if that is the binary name (default `singularity`) |
| `SINGULARITY_VM_PATH` | OSWorld disk outside `docker_vm_data/` |
| `SCIENCEBOARD_VM_PATH` | ScienceBoard disk outside `docker_vm_data/` |
| `SINGULARITY_SIF_CACHE_DIR` | Where the `.sif` is cached (default: next to the disk) |
| `SINGULARITY_LOCAL_OVERLAY_BASE` | Per-VM overlay directory on local disk (default `/tmp/osworld-singularity`) |
| `SINGULARITY_SSH_VM_HOST` | Start VMs on another host over SSH; needs a shared filesystem and passwordless SSH |

Remote hosts, cleanup, and the remaining options are covered in the
[Singularity provider README](desktop_env/providers/singularity/README.md).

Configure the model services before launching a run. At a generic level, GTA1
needs:

1. a policy/planner endpoint and its model name;
2. a grounding endpoint that converts the selected action to desktop input;
3. a judge endpoint for policy-judge, R-WoM, and GT-rollout modes. The judge
   may share the policy service or use a separate endpoint/port.

The launcher reads the repository's `.env` and the GTA1 environment/CLI
settings for base URLs, API keys, and model names. Keep credentials out of
tracked files. Confirm each endpoint is reachable from the process running the
evaluation and that its served model matches the configured model family.

## Running OSWorld

For the GTA1 mode runs documented here, use
`scripts/bash/run_gta.sh`, the compatibility/convenience launcher. It supplies
OSWorld defaults, resolves mode flags, checks model endpoints, performs
provider and rollout preflight, and invokes the evaluator:

```bash
./scripts/bash/run_gta.sh \
  --model qwen \
  --providers docker:1 \
  --max_steps 50
```

After the runner starts, launch the monitoring dashboard from the repository
root:

```bash
python monitor/main.py
```

See the [monitor README](monitor/README.md) for configuration, Docker usage,
and access details.

`--providers` accepts one or more `provider:count` entries, such as
`docker:1` or `singularity:4`; configured host shorthands may also be used.
The count controls worker capacity and overrides the single-provider worker
count. Use a provider available on your machine.

Common arguments:

- `--model`: launcher model family, such as `qwen`; the endpoint model name is
  configured separately.
- `--providers`: provider/host and worker counts, in `name:count` form.
- `--max_steps`: maximum agent steps per task.
- `--task_id domain/task_id`: run one task, for example
  `chrome/030eeff7-b492-4218-b312-701ec99ee0cc`.
- `--task_ids FILE [ID ...]`: select tasks from text files and/or
  comma-separated inline IDs. IDs may be bare task IDs or `domain/task_id`.
- `--result_dir`: repository-relative root for run artifacts; the default is
  `./results/OSWorld`.
- `--resume RUN_ID`: continue a prior run under `--result_dir`, skipping
  successful tasks and retrying unfinished or error tasks when no task
  selector is supplied. If `--resume` is combined with `--task_id` or
  `--task_ids`, the launcher force-reruns the selected tasks once. Keep the
  original result directory, model, action space, and observation type when
  resuming. `--max_steps` is restored from the run's `args.json`; passing a
  different value is rejected.

The dataset-aware one-run wrapper is `scripts/bash/run_eval.sh`. It forwards
arguments to the Python evaluator and supplies OSWorld defaults when
`--dataset osworld` is selected, but it does not activate Conda, start or wait
for model servers, or replace provider setup. Use `run_gta.sh` for the mode
handling, endpoint checks, provider selection, and memory preflight documented
here.

### Mode behavior

The effective mode contract is defined in
[`configs/hyperparams_mode_defaults.yaml`](configs/hyperparams_mode_defaults.yaml):

- `--policy_only`: one policy candidate, no judge or ranker.
- `--rag_policy` by itself implies policy-only behavior; the tutorial goes to
  the policy and no judge is called.
- `--policy_judge`: multiple policy candidates followed by a judge; no
  tutorial is added unless a RAG flag is also present.
- RAG-PJ (`--policy_judge --rag_policy --rag_judge`): tutorial context is sent
  to both policy and judge.
- `--rwom`: policy candidates are rolled out in the world model and a
  listwise judge/ranker selects among them. Tutorial context goes to the
  R-WoM judge/ranker by default.
- `--rwom --rag_policy`: tutorial context goes to both the R-WoM policy and
  its judge/ranker.
- `--gt_rollout`: automatically enables `--rag_policy`, `--rag_judge`, and
  `--policy_judge`. Each candidate action is executed on a real VM and judged
  from the resulting state rather than only from an imagined rollout.
- `--parallel_rollout` is valid only with `--gt_rollout`. It runs candidate
  rollouts on parallel cloned VMs, with isolated per-candidate VM-state copies.

Default rollout horizons are three imagined steps for R-WoM and one real VM
step for GT-rollout. Singularity-host GT and parallel runs perform a memory
preflight. Parallel rollout uses `/dev/shm` for VM state and overlays; the
launch fails when the requested worker/candidate capacity does not fit. Plan
for writable `/dev/shm` and reduce provider counts or `--num_envs` when
necessary.

### Copyable mode commands

The commands below use one clearly marked example task and one Docker worker.
Replace `chrome/030eeff7-b492-4218-b312-701ec99ee0cc` with another
`domain/task_id` as needed. To run the full benchmark, remove the entire
`--task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc` selector. Replace
`docker:1` with a provider available on your machine. GT-rollout is designed
for the Singularity provider; use `singularity:1` or another configured
Singularity provider entry for that mode. Non-Singularity GT-rollout paths are
not supported and may fail later rather than being rejected during argument
validation.

```bash
# Example task selector: chrome/030eeff7-b492-4218-b312-701ec99ee0cc

# Policy only: one candidate, no judge.
./scripts/bash/run_gta.sh \
  --model qwen --providers docker:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --policy_only

# RAG policy: tutorial in policy; --rag_policy alone implies policy-only.
./scripts/bash/run_gta.sh \
  --model qwen --providers docker:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --rag_policy

# Policy plus judge, without tutorial context by default.
./scripts/bash/run_gta.sh \
  --model qwen --providers docker:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --policy_judge

# RAG-PJ: tutorial in both policy and judge.
./scripts/bash/run_gta.sh \
  --model qwen --providers docker:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --policy_judge --rag_policy --rag_judge

# R-WoM: tutorial in the judge/ranker by default.
./scripts/bash/run_gta.sh \
  --model qwen --providers docker:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --rwom

# R-WoM with tutorial in policy and judge/ranker.
./scripts/bash/run_gta.sh \
  --model qwen --providers docker:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --rwom --rag_policy

# GT-rollout with parallel real-VM candidate rollouts.
./scripts/bash/run_gta.sh \
  --model qwen --providers singularity:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --gt_rollout --parallel_rollout
```

For a batch selection, create a newline-delimited task-ID file and replace
`--task_id ...` with `--task_ids path/to/your_task_ids.txt`. For a
selector-free resume, add `--resume <run_id>` and keep the same
`--result_dir` used by the original run; this skips successful tasks and
continues unfinished or error tasks.

## Running ScienceBoard

The [ScienceBoard](https://github.com/OS-Copilot/ScienceBoard) VM tasks run
through the same launcher. Set `DATASET=ScienceBoard`:

```bash
DATASET=ScienceBoard ./scripts/bash/run_gta.sh \
  --model qwen --providers singularity:1 --max_steps 50 \
  --task_id Celestia/A-01 \
  --policy_only
```

Tutorial modes work the same way as on OSWorld. With `DATASET=ScienceBoard`,
the RAG flags read ScienceBoard-Tutorial instead of OSWorld-Tutorial:

```bash
DATASET=ScienceBoard ./scripts/bash/run_gta.sh \
  --model qwen --providers singularity:1 --max_steps 50 \
  --task_id Celestia/A-01 \
  --policy_judge --rag_policy --rag_judge
```

`DATASET=ScienceBoard` changes five defaults:

- The launcher passes `--dataset scienceboard` to the Python evaluator, unless
  you pass `--dataset` yourself.
- The result root becomes `./results/ScienceBoard`.
- The task manifest becomes `ScienceBoard/tasks`, a link to
  `benchmarks/ScienceBoard_OG/tasks`.
- Tutorials come from `tutorial_scienceboard/` and
  `scienceboard_url_lookup.csv`, unless you pass your own tutorial root.
- `RAM_SIZE` below 5G is raised to 5G. The Lean evaluator runs `lake build`
  on `import Mathlib`, which thrashes at 3.5GB and hits the 240 s eval
  timeout.

The launcher reads tasks from `ScienceBoard/tasks/VM/<App>/<id>.json` and
addresses each task as `<App>/<id>`, for example `Celestia/A-01`. The six apps
are Celestia, ChimeraX, GrassGIS, KAlgebra, Lean and TeXstudio (169 tasks). A
`steps` value in a task JSON overrides `--max_steps` for that task.

At boot, `ScienceBoardDesktopEnv._configure_vm_desktop`
(`desktop_env/scienceboard/sb_env.py`) turns off the image's own pop-ups so
they do not cover the task app: the Ubuntu Software Updater and its banner, the
VS Code keyring "Authentication required" prompt and update toast (Lean), and
the TeXstudio "update available" dialog.

The ScienceBoard guest image is separate from the OSWorld one. Put it at
`docker_vm_data/ScienceBoard.qcow2`, or set `SCIENCEBOARD_VM_PATH`. Our
overrides of the upstream `sci` package are in `ScienceBoard/sci`. Modules we
do not override load from the submodule.

## Tutorial lookup and optional retrieval

### Static local lookup

RAG flags read a local tutorial corpus. Which one depends on the dataset:

```text
OSWorld:       OSTutorial/human/        + url_by_category_all.csv
ScienceBoard:  tutorial_scienceboard/   + scienceboard_url_lookup.csv
```

The CSV maps each task category and task ID to its tutorial metadata. A matched
tutorial directory contains some or all of:

```text
article_markdown.md  # tutorial text
meta.json            # task/source metadata
images.json          # downloaded-image manifest and paths
images/              # local tutorial images
```

The policy, judge, and ranker receive the local markdown and any referenced
images when their mode includes tutorial context. Keep task IDs and CSV rows
aligned when adding or replacing tutorial material.

### Retrieved JSONL context

An optional retrieved-context JSONL file can provide task-specific context and
images. When supplied, its row takes precedence over the static lookup for
that task; tasks without a usable retrieved row fall back to
`url_by_category_all.csv` plus `OSTutorial/human`.

The file has one JSON row per task. Add it to any tutorial-enabled launch with
`--retrieved_context_jsonl`:

```bash
./scripts/bash/run_gta.sh \
  --model qwen --providers docker:1 --max_steps 50 \
  --task_id chrome/030eeff7-b492-4218-b312-701ec99ee0cc \
  --policy_judge --rag_policy --rag_judge \
  --retrieved_context_jsonl path/to/retrieved_context.jsonl
```

The scripts that build this file are not part of this release.

## Model and configuration customization

Use `--model` and the endpoint settings to select the policy/planner,
grounding, and judge services. Use `--judge_port` or the corresponding judge
endpoint settings when the judge runs separately. Mode defaults, including
candidate counts, RAG implications, rollout horizons, and parallel storage
settings, live in
[`configs/hyperparams_mode_defaults.yaml`](configs/hyperparams_mode_defaults.yaml).
Sampling profiles and prompt/component boundaries are described in
[`docs/model_architecture.md`](docs/model_architecture.md). The full GT-rollout
snapshot, provider, parallel-memory, and result contract is in
[`docs/gt_rollout_guide.md`](docs/gt_rollout_guide.md).

## Outputs

The default run root is `./results/OSWorld`; `--result_dir` changes it. A run
is organized approximately as:

```text
<result_dir>/
  pyautogui/screenshot/<combined-model>/<run_id>/
    args.json
    <domain>/<task_id>/
      result.txt
      traj.jsonl
      runtime.log
      evaluation_details.txt
      step_*.png, final_state.png
```

The exact combined-model and run-ID names are generated at launch. Root-level
`logs/` may also contain launcher or prompt logs. Provider-specific VM image,
overlay, and temporary state locations depend on the selected provider and its
configuration. `post_setup.png` is produced by setup-only or tutorial-capture
flows and is not guaranteed in a normal agent run.

## Troubleshooting

- **vLLM or endpoint connection errors:** check policy, grounding, and judge
  base URLs, API keys, served model names, and service readiness from the
  launcher host. A separate judge must expose the endpoint configured for the
  judge; otherwise it shares the policy service when supported.
- **VM image or provider errors:** confirm the OSWorld image exists at the
  provider's configured path, the provider executable is on `PATH`, QEMU/KVM
  is usable, and required ports and storage are available. For Singularity or
  Apptainer, consult the [provider README](desktop_env/providers/singularity/README.md).
- **Provider capacity or port exhaustion:** lower the count in
  `--providers` (or `--num_envs` when using one provider), check remote-host
  reachability, and avoid overlapping runs that consume the same capacity.
- **Parallel rollout memory failures:** make `/dev/shm` writable and large
  enough for overlays plus the master and per-candidate VM-state copies. The
  preflight intentionally fails instead of falling back to disk; reduce
  workers/candidate capacity or use serial `--gt_rollout`.
- **Resume cannot find a run:** use the run ID recorded under the same
  `--result_dir`, and keep the original model/action-space/observation
  settings. Inspect that run's `args.json` before retrying.
