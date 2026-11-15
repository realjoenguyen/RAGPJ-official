# OSWorld Task Execution Pipeline Architecture

## High-Level Overview

```
                                    +---------------------------+
                                    |     vLLM GPU Servers      |
                                    |   (any reachable host)    |
                                    |                           |
                                    |  :8000 Policy (Qwen 8B)  |
                                    |  :8001 Grounding (Venus)  |
                                    +------------+--------------+
                                                 ^
                                                 | HTTP /v1/chat/completions
                                                 |
+================================================+================================================+
|                     MAIN PROCESS  (scripts/python/run_multienv_gta1.py)                                        |
|                     Entry: run_evaluation()                                                      |
|                                                                                                  |
|  1. _prepare_tasks()       — filter tasks (Google Drive, excluded_tasks.txt)                     |
|  2. _build_worker_args_list() — static provider assignment per worker                            |
|  3. _spawn_workers()       — start all worker processes                                          |
|  4. _start_autoscaler_thread() — vLLM queue-depth throttle                                      |
|  5. _wait_for_workers()    — poll is_alive(), enforce runtime limit                              |
|  6. _finalize_run()        — join workers, AWS cleanup                                           |
|                                                                                                  |
|  Shared State (multiprocessing.Manager):                                                         |
|  +------------------+  +------------------+  +-----------------+  +------------------------+     |
|  | task_queue       |  | shared_remaining |  | shared_scores   |  | shared_max_active_     |     |
|  | (Queue)          |  | (Value + Lock)   |  | (list)          |  |   workers (Value)      |     |
|  +------------------+  +------------------+  +-----------------+  +------------------------+     |
+=================================================================================================+
        |  _spawn_workers(): start num_envs worker processes
        |
        v
+-------+----------+----------+----------+--- ... ---+----------+----------+
|       |          |          |          |            |          |          |
v       v          v          v          v            v          v          v
Worker  Worker     Worker     Worker     Worker       Worker     Worker     Worker
  1       2        ...        60          61          ...        75        76-85
(local) (local)             (local)   (remote)             (remote)   (docker)
```

## Upstream Overlay

Upstream OSWorld is pinned as a read-only submodule at `benchmarks/OSWorld_OG`.
Our tree holds only what we change:

- **Code.** `desktop_env/__init__.py` and each overridden package append the
  matching upstream folder to `__path__`, so our module wins and any module we
  do not have loads from the submodule. `import desktop_env` fails if the
  submodule is not checked out.
- **Tasks.** `task_helpers.resolve_task_config` looks in `OSTutorial/tasks/examples/`
  (our changed tasks) and then `benchmarks/OSWorld_OG/evaluation_examples/examples/`.
  The base `evaluation_examples` means this chain; any other base is used alone.
  Split files live in `OSTutorial/tasks/`, with symlinks at the old
  `evaluation_examples/` paths.
- **Change record.** `OSTutorial/task_changes.jsonl` (one row per changed task),
  `function_changes.jsonl` (one row per changed evaluator or setup function) and
  the rendered `OSTutorial/CHANGES.md` record what differs from upstream.
- **ScienceBoard.** Upstream ScienceBoard is a second read-only submodule at
  `benchmarks/ScienceBoard_OG`. `ScienceBoard/` holds only our changed files
  (`main.py`, `sci/__init__.py`, `sci/base/{log,task}.py`, `sci/vm/vmanager.py`,
  `vm_config/server.py`) and our own `sci/osworld_compat.py`. `sci/__init__.py`,
  `sci/base/__init__.py` and `sci/vm/__init__.py` append the upstream folder to
  `__path__`, the same way as `desktop_env`. `ScienceBoard/tasks` is a symlink to
  the upstream tasks, so `--test_all_meta_path ScienceBoard/tasks` still works.
- **WebDreamer.** The WebDreamer baseline (`--webdreamer`) builds on a third
  read-only submodule, `benchmarks/WebDreamer_OG`. `mm_agents/gta1/webdreamer/world_model.py`
  loads upstream `world_model.py` by file path (stubbing its unused `llms.utils`
  import) and subclasses `WebWorldModel`, overriding only the three prompt calls;
  `simulation_scoring.py` copies `evaluate_simulation_inner` with desktop wording.
  The mode is a policy-judge run with tutorials forced off
  (`configs/hyperparams_mode_defaults.yaml: modes.webdreamer`); `--rollout_horizon`
  is the paper's planning horizon H (upstream `k = H - 1`; default 1).
- **Benchmarks.** `scripts/python/eval_harness/benchmarks.py` has one `Benchmark`
  per benchmark (`get_benchmark(args.dataset)`): `list_tasks`, `task_path`,
  `load_task` and `make_env`. The worker and orchestrator call these, so they have
  no ScienceBoard branches for task loading or env creation. Scoring is `env.evaluate()`.

## Module Structure

```
scripts/python/run_multienv_gta1.py       Orchestrator: task prep, worker spawn, wait loop
scripts/python/launch_manual_task_vm.py   Manual testing: boot one VM, run task setup, keep alive for VNC/SSH inspection
  |
  +-- run_evaluation()        Main entry point
  |     +-- _prepare_tasks()
  |     +-- _build_worker_args_list()
  |     +-- _spawn_workers()
  |     +-- _start_autoscaler_thread()
  |     |     (every 30 s: append_vllm_stats_log() scrapes each vLLM /metrics into
  |     |      run_dir/vllm_stats_log.jsonl: running/waiting, KV usage, counter deltas,
  |     |      busy_requests = avg requests in flight)
  |     +-- _wait_for_workers()
  |     +-- _finalize_run()
  |
scripts/python/gta1/
  +-- worker.py               Worker main loop + helper defs
  |     +-- run_env_tasks_qwen()    Main worker entry point
  |     +-- _preflight_check()      Host reachable? Docker RAM?
  |     +-- _setup_gt_rollout_env() GT-Rollout env vars
  |     +-- _should_exit_autoscaler()
  |     +-- _claim_next_task()      Dequeue from shared queue
  |     +-- _try_create_env()       Create VM (DesktopEnv)
  |     +-- _run_task()             Execute one task + handle errors
  |     +-- _create_agent()         Instantiate GTA1Agent variant
  |
  +-- worker_task.py          Single-task execution
  |     +-- _process_single_task()  RAG loading, run_single_example()
  |
  +-- worker_helpers.py       Utilities: env creation, cleanup, monitor labels
  |
  +-- cli_args.py             CLI argument parsing
  +-- lifecycle.py            Session management (aws_cleanup, terminate_processes_on_error)
  +-- preflight.py            Preflight checks (Docker RAM, Singularity host reachable,
  |                           vLLM generation; a timed-out generation means busy, so
  |                           it retries up to GTA1_VLLM_PREFLIGHT_CHAT_WAIT=1800 s)
  +-- provider_pool.py        Provider resolution (resolve_provider_from_name)
  +-- task_selection.py       Task filtering and selection; force-rerun
  |                           idempotency via force_rerun_done.json marker:
  |                           resume + --task_ids force-reruns a selection at
  |                           most once per run (batch expander also counts
  |                           marker-satisfied runs as completed for --nums)
  +-- run_setup.py            Run directory setup utilities; every launch
  |                           (fresh or resume) holds .resume_active.guard +
  |                           .resume_active.lock for the run's lifetime, so
  |                           the batch expander can see in-flight runs and
  |                           count them against --nums even before they
  |                           write result markers. A fresh launch is invisible
  |                           until it writes args.json, so the batch runner
  |                           files a claim under <model>/.nums_claims/<selector>
  |                           before exec and run_setup.release_nums_claim()
  |                           drops it once args.json exists. The runner
  |                           touches the claim every
  |                           OSWORLD_NUMS_CLAIM_HEARTBEAT_S (default 300s)
  |                           while the launch waits on host capacity, so only
  |                           claims whose runner died expire after
  |                           OSWORLD_NUMS_CLAIM_TTL_S (default 3600s). Claim count + creation happen under one
  |                           flock, so runners on different hosts share one
  |                           --nums budget per config instead of one each.
  |                           If a matching run is unfinished and no process
  |                           owns it (it died after the batch queued this
  |                           command as fresh), the claim step resumes it
  |                           (--resume <run>) instead of launching a fresh
  |                           duplicate that fills the budget.
  |                           A run is complete when it has a result.txt for
  |                           every task: 360 for OSWorld (or
  |                           OSWORLD_RESUME_FULL_TASK_COUNT), the task count
  |                           of ScienceBoard/tasks/VM for ScienceBoard.
  |                           A run dir holding a .hpc_mirror or .site2_mirror
  |                           marker is a copy mirrored from another site: it
  |                           counts toward --nums only once complete and is
  |                           never resumed, not even by --resume.
  |                           Where the judge is served (--judge_port /
  |                           --judge_seperate_vllm) is not part of the
  |                           selector: run_gta.sh sets the flag from
  |                           --judge_port, which the batch expander never sees.
  |                           The judge model is not compared either, so runs
  |                           with different judge models share one --nums
  |                           budget. --tutorial_model <label> is part of
  |                           the selector: tutorial dirs are edited in place,
  |                           so a rerun on a new tutorial set (e.g.
  |                           gemini_3.8_flash for tutorial_scienceboard/)
  |                           labels its commands and neither counts nor
  |                           resumes the unlabelled older runs; the monitor
  |                           appends the label to the run's flag group
  +-- resume_utils.py         Resume handling (--resume_run_id)
  +-- rag_utils.py            RAG loading (build_interleaved_rag_parts)
  +-- aws_utils.py            AWS instance utilities
  +-- gt_rollout_setup.py     GT-Rollout setup (warm pool, RAM sizing)
  +-- vllm_autoscaler.py      Autoscaler logic (queue depth → worker limit)
  +-- vllm_utils.py           vLLM server health/stats utilities
```

## Worker Lifecycle (one worker process)

```
                         START (run_env_tasks_qwen)
                           |
                    +------v--------------+
                    | _ensure_prompts_    |
                    |   log_path()        |
                    +------+--------------+
                           |
                    +------v--------------+
                    | _preflight_check()  |  Host reachable? Docker RAM OK?
                    |                     |--FAIL--> return (worker exits immediately)
                    +------+--------------+
                           |
                    +------v--------------+
                    | _setup_singularity_ |  Configure env vars, ports (singularity only)
                    |   worker_env()      |
                    +------+--------------+
                           |
                    +------v--------------+
                    | _setup_gt_rollout_  |  ENABLE_SNAPSHOTS, RAM_SIZE (if gt_rollout)
                    |   env()             |
                    +------+--------------+
                           |
                    +------v--------------+
                    | _create_agent()     |  GTA1Agent / GTA1AgentRWoM / GTRollout
                    +------+--------------+
                           |
                    +======v======+
             +----->| MAIN LOOP   |
             |      +=============+
             |             |
             |      +------v-------------------+
             |      | _should_exit_autoscaler()|  worker_index >= max_active?
             |      |                          |--YES--> break
             |      +------+-------------------+
             |             |
             |      +------v-------------------+
             |      | _claim_next_task()       |  task_queue.get(timeout=5)
             |      |                          |  decrement shared_remaining
             |      |                          |--None--> break (queue empty)
             |      +------+-------------------+
             |             |
             |      +------v-------------------+
             |      | _try_create_env()        |  _create_desktop_env(args)
             |      |                          |--None--> break (creation failed)
             |      +------+-------------------+
             |             |
             |      +------v-------------------+
             |      | wait_for_vllm_in_worker()|  First task only, and only with
             |      |                          |  GTA1_VLLM_WAIT_IN_WORKERS=1:
             |      |                          |  poll grounding, policy, judge
             |      |                          |  until /models + chat answer
             |      +------+-------------------+
             |             |
             |      +------v-------------------+
             |      | _run_task()              |
             |      |   _process_single_task() |  Agent loop: screenshot -> policy
             |      |                          |  -> grounding -> env.step()
             |      |   Post-task: evaluate,   |  Then: settle, evaluate, record
             |      |   record                 |
             |      |                          |
             |      |   Returns env (reuse)    |  Same VM reused for next task
             |      |   Returns None if VM died|  -> create fresh VM next iter
             |      +------+-------------------+
             |             |
             |      +------v-------------------+
             |      | _clear_worker_current_   |  Clear monitor status
             |      |   task()                 |
             |      +------+-------------------+
             |             |
             +-------------+  (loop back for next task)

             EXIT --> _worker_cleanup()
```

With `GTA1_VLLM_WAIT_IN_WORKERS=1` the run can start while the vLLM servers
still load. `run_gta.sh` skips its readiness waits and reports the exported
served names (`GTA1_MODEL_NAME`, `OSWORLD_BATCH_SERVED_MODEL`) as the detected
models, and `validate_vllm_urls_before_vm` skips its launch check. Each worker
boots its first VM, then waits in `wait_for_vllm_in_worker`
(`scripts/python/gta1/preflight.py`) until every server it calls answers
`GET /models` and policy and judge generate a tiny chat completion, so VM boot
overlaps vLLM startup. Each poll makes one chat attempt. The wait raises after
`GTA1_VLLM_WORKER_WAIT_SEC` (default 600) while a server does not answer
`/models` (still loading, or dead), or after `GTA1_VLLM_PREFLIGHT_CHAT_WAIT`
(default 1800) while every server answers `/models` but one is too busy to
generate (for example another batch sharing it). The worker then requeues its
task and exits, and another worker may pick it up; the run fails only if tasks
remain once every worker has exited. All workers wait on the same servers, so a
dead server makes them all give up within about the same time.
`vllm_server_commands` and `vllm_server_configs`, empty at launch while the
servers load, are backfilled into `args.json` at run end.

## Worker Wait Loop (_wait_for_workers in run_multienv_gta1.py)

```
    Every PROCESS_CHECK_INTERVAL seconds:

    +-- A worker died before draining its claim? (_worker_exit_requires_fail)
    |     +-- Yes --> terminate the live workers, fail the run closed
    |     |           (non-zero exit, a task marker still naming the dead
    |     |           pid, or a clean exit with tasks left and no live
    |     |           worker to drain them)
    |     +-- No  --> continue
    |
    +-- Any workers alive?
    |     +-- No  --> "All workers finished", break
    |     +-- Yes --> continue
    |
    +-- Runtime limit exceeded?
    |     +-- Yes --> terminate alive workers, wait 5s, kill stragglers, break
    |     +-- No  --> continue polling
```

Workers are **not restarted** if they die. Each worker handles its own
preflight checks, error recovery, and task requeue internally.

A worker that finds the queue empty exits cleanly (exit code 0). Another worker
can put a task back afterwards (no free provider slot, unreachable host, or an
unwinding worker), so `remaining > 0` next to a clean exit
is not lost work while other workers are alive to drain it.

## Post-Task Pipeline (the bottleneck)

```
    TASK COMPLETE
         |
  +------v-----------+
  | Settlement sleep  |  POST_TASK_SETTLE_SECONDS (default 60s)
  | (let apps settle) |  NEEDS VM: No (just waiting)
  +------+-----------+
         |                                              ~60s
  +------v-----------+
  | VM reachability   |  GET /screenshot (3 retries, 15s timeout each)
  | probe             |  NEEDS VM: Yes
  +------+-----------+
         |                                              ~5-45s
  +------v-----------+
  | env.evaluate()    |  Domain-specific evaluation:
  |                   |  - Getters: HTTP to VM to fetch files/state
  |                   |  - Metrics: local comparison/scoring
  |                   |  NEEDS VM: Yes (for getters)
  |                   |  ScienceBoard eval connection failure (e.g.
  |                   |  POST /lean/check reset) raises
  |                   |  SBEvalUnavailableError: result.txt=ERROR,
  |                   |  not 0.0, so --resume reruns the task
  +------+-----------+
         |                                              ~10-50s
  +------v-----------+
  | Write results     |  result.txt, traj.jsonl, evaluation_details
  |                   |  NEEDS VM: No (file writes)
  +------+-----------+
         |                                              ~1s
  +------v-----------+
  | Save recording    |  HTTP GET /end_recording (streams video)
  |                   |  NEEDS VM: Yes (video is on VM)
  +------+-----------+
         |                                              ~10-100s
  +------v-----------+
  | env.close()       |  Kill VM, release ports
  +------+-----------+
         |                                              ~1-5s
         v
     POST-TASK DONE
                                            TOTAL: ~90-160s per task
```

## VM Lifecycle Between Tasks

The same VM is **reused** across tasks within a worker. Clean state is achieved
via snapshot revert at the start of each new task, not by destroying the VM.

```
    Worker starts
      |
      v
    env = None (no VM yet)
      |
    task 1: env is None -> _try_create_env() -> full VM boot
      |     env.reset(task_config)
      |       is_environment_used = False (first use)
      |       -> skip revert, run setup scripts
      |     agent runs, evaluate, record
      |     is_environment_used = True
      |     _run_task returns env (reuse)
      |
    task 2: env exists -> reuse same VM
      |     env.reset(task_config)
      |       is_environment_used = True
      |       -> _revert_to_snapshot()     -- clean state
      |       -> _start_emulator()         -- restart container
      |       is_environment_used = False
      |       -> run setup scripts
      |     agent runs, evaluate, record
      |     is_environment_used = True
      |     _run_task returns env (reuse)
      |
    task 3: same as task 2
      |
    (if VM dies: _run_task returns None -> next task boots fresh VM)
```

**How revert works per provider:**


| Provider    | `revert_to_snapshot()` fast path                        | Fallback                                                               |
| ----------- | ------------------------------------------------------- | ---------------------------------------------------------------------- |
| Singularity | `loadvm init_state` via QEMU monitor + NIC reset (~2 s) when `OSWORLD_LOADVM=1` | Kill + restart container (~60 s) by default or if loadvm fails |
| Docker      | `stop_emulator()` then `start_emulator()`               | —                                                                      |


**Singularity fast path** uses `_try_loadvm_revert()` in `desktop_env/providers/singularity/snapshots.py`:

1. Restores VM RAM to the `init_state` snapshot via QEMU HMP `loadvm`.
2. Checks for paused state (0.00 s completion is a silent-failure telltale); issues `cont` if needed.
3. Calls `reset_guest_network()` (`set_link net0 off/on`) to flush stale SLIRP TCP state.

Falls back to cold container restart if the VM remains paused after `cont`, or if `OSWORLD_LOADVM` is unset/disabled.

QEMU serves one QMP client at a time, and the controller's step diagnostics keep a
lazy QMP connection (`controller._qemu_snapshot_mgr`) open. `DesktopEnv._revert_to_snapshot()`
closes it before calling the provider; otherwise the revert's own connection never gets
the QMP greeting and every loadvm times out after 10 s, then cold-restarts.

**Cold restart cost (Singularity):** roughly 45 s per reset in our measurements:
container stop + cleanup ~5 s, `singularity run` ~2.5 s, guest boot until `/platform` responds ~26 s,
and boot-time desktop config (`desktop_config.configure_vm_desktop`) ~3 s. The GIMP pre-warm
(`desktop_config.prewarm_gimp`, capped by `OSWORLD_PREWARM_GIMP_TIMEOUT_S`, default 8 s)
runs from `DesktopEnv.reset()` only when the task's `related_apps` includes `gimp`,
and its time counts toward `vm_reset_start_s`.

## Warm VM Pool (GT-Rollout only)

When `GT_ROLLOUT_WARM_POOL=1`, workers pre-boot the next VM while the current
task is still running. This hides most of the ~30s VM boot latency.

```
    task N running on VM-A
         |
    ┌────v──────────────┐
    │ Agent loop running │  Meanwhile: warm pool boots VM-B in background
    └────┬──────────────┘
         │  task N done
    ┌────v──────────────┐
    │ Evaluate on VM-A  │  VM-B already booted and waiting
    └────┬──────────────┘
         │
    ┌────v──────────────┐
    │ Swap to VM-B      │  env.reset() uses warm VM instead of cold boot
    │ (qemu-img compact │  Overlay compacted via qemu-img + balloon deflate
    │  + balloon)       │
    └────┬──────────────┘
         │
    task N+1 starts on VM-B immediately (~27s/step vs ~63s cold)
```

Setup: `scripts/python/gta1/gt_rollout_setup.py`

## Pre-action State0 stabilization (parallel GT-Rollout)

After each candidate VM is loaded or reloaded, the cold and warm parallel paths
reuse the shared adaptive visual-settle loop before retaining its final
successful poll as pre-action State 0. The shared defaults are a first poll
after 1 second, 0.5-second subsequent polls, three stable frames, and a
5-second visual budget. This does not change the existing post-action settle or
capture. The first post-restore State0 remains blocking. Later horizon State0
captures run in candidate-local workers alongside horizon policy and grounding,
then action execution performs one cheap freshness comparison. It consumes a
matching frame directly and restabilizes synchronously only when the VM drifted.
`state0_capture_s` records total work, `state0_wait_s` records critical-path
blocking, and `state0_settle_s` records adaptive-settle work; all are surfaced
in `rollout_sub_timings`.

`GT_ROLLOUT_STATE0_SETTLE=1` enables this by default; set it to `0` for the
legacy single capture. The shared `GT_ADAPTIVE_SETTLE_*` variables tune the
settle policy for both live and rollout paths.

## Async savevm overlap (GT-Rollout)

In GT-Rollout mode, `savevm` is launched in a background thread at the top of
`GTA1AgentGTRollout.predict()` and joined inside `ensure_snapshot_ready()`
during candidate selection, so it overlaps with the policy LLM call (~2s).
When the policy LLM takes longer than savevm, the entire savevm cost is
hidden; when it's shorter, the main thread waits only the remainder.

Disable with `GT_ROLLOUT_ASYNC_SAVEVM=0` to fall back to the legacy sync path.
Sub-timings (`rollout_sub_timings`) expose both the main-thread wait
(`savevm_s`) and the background savevm duration (`async_savevm_bg_s`); when
async is off the second field is `0.0`. See `gt_rollout_guide.md` for the flow
diagram and log format details.

## Post-loadvm Chrome socket-pool reset (GT-Rollout)

Savevm captures Chrome's HTTP socket pool. Guest TCP state rolls back each
loadvm, but SLiRP's external sockets + the remote server TCP don't — so the
guest's replayed packets land outside the remote's receive window and get
silently dropped. Cycle-2+ navigations stall at "1 request then timeout."

Fix: after `wait_for_vm_recovery`, send a `pgrep -f network.mojom.NetworkService`
+ `kill -9` into the VM. Chrome's browser process auto-respawns the Network
Service within ~1.5 s with an empty socket pool; browser, tabs, renderers,
cookies, and user-data-dir are untouched. The next `Page.navigate` opens a
fresh TCP 4-tuple and bypasses the divergence entirely.

- Helper: `kill_chrome_network_service` in [`desktop_env/controllers/browser/chrome_snapshot.py`](../desktop_env/controllers/browser/chrome_snapshot.py).
- Env-gated wrapper: `_maybe_kill_network_service` in [`mm_agents/gta1/gt_rollout/snapshot_chrome.py`](../mm_agents/gta1/gt_rollout/snapshot_chrome.py).
- Wired into the sync loadvm path and the async-last-loadvm worker.
- Enable with `GT_ROLLOUT_CHROME_NETSVC_KILL=1` (default off).

## Post-loadvm Flask hang + NIC reset (all modes)

**Root cause**: After `loadvm init_state`, the guest's TCP stack is restored from snapshot
but QEMU's SLIRP (host-side user-mode networking) retains stale TCP state from the
*previous* task — FIN-WAIT-2 sockets on the host side. New HTTP requests open a TCP
connection fine (SYN-ACK succeeds) but the Flask server can't process them because the
guest's socket layer is confused. Manifests as `Read timed out` (not connection refused)
on port 5000 for all subsequent tasks on a reused VM.

Secondary symptom: `QEMU monitor: loadvm init_state completed in 0.00s (op=0.00s)` is
a telltale that the VM may have landed in a paused state after loadvm (the HMP command
returned the prompt immediately, but the VM is still performing the restore).

**Fix** (`desktop_env/providers/singularity/snapshots.py::_try_loadvm_revert`):

1. **Paused-VM check**: after `mgr.loadvm()`, call `info_status`; if paused, issue `cont_vm()`;
  if still paused after cont, fall back to cold container restart.
2. **NIC reset**: after every successful loadvm, call `mgr.reset_guest_network()`
  (`set_link net0 off` → `set_link net0 on`). This forces the guest kernel to
   re-initialise the NIC and flush stale TCP connections so Flask can serve again.

**Retry budget** (`desktop_env/desktop_env.py`, `desktop_env/controllers/setup.py`):

- Outer `MAX_RETRIES` is 2 (the NIC reset prevents most hangs, so more retries only waste time)
- `SETUP_CONNECT_MAX_TIME_SEC` defaults to 180 (3 min per attempt)

**Flight recorder for non-GT-rollout** (`desktop_env/desktop_env.py`):
When setup still fails after all retries, SSH into the guest via `sshpass` and dump
Flask thread wchan, `/proc/<pid>/stack`, `ss -tanp`, and `dmesg`. Fires whenever
`_vm_ip` and `provider.ssh_port` are available and `sshpass` is installed.

**Enable loadvm**: set `OSWORLD_LOADVM=1` to allow `_try_loadvm_revert`; otherwise
Singularity uses cold container restart by default (~60 s vs ~2 s). The default favors
deterministic cold state across domains.

Related: GT-Rollout has a more elaborate recovery path in
`mm_agents/gta1/gt_rollout/snapshot_recovery.py` (NIC reset + retry loadvm + second NIC reset).
The proactive NIC reset in `_try_loadvm_revert` applies to all modes including GT-Rollout,
so that reactive recovery remains as a backstop.

### Postconfig Flask hang recovery

Same wedge signature can hit the *post-task* evaluation path: agent finishes,
pre-eval `QMP+QGA+screendump` probe passes, but `setup_controller.setup(postconfig)`
times out for 184s on `Read timed out` (port 5010 in singularity, 5000 elsewhere).
Without recovery the task is marked `InstanceFailedError` even though the agent
likely succeeded.

**Fix** (`desktop_env/evaluation.py::evaluate_env`): when `setup()` returns False,
call `_try_postconfig_flask_recovery(env)` which uses the existing
`restart_guest_http_server` (SSH → restart `osworld.service` / `main.py`) and
verifies Flask is back via `GET /platform`. On success, retry `setup()` once.
At-most-one retry; if Flask restart fails (no ssh_port, sshpass missing,
`/platform` never returns 200), raise the original RuntimeError without retrying
so we don't waste another 180s.

## Serving notes

**Bearer-protected endpoints.** The runner reaches vLLM at
`http://localhost:<port>/v1`. For a remote endpoint that needs
`Authorization: Bearer <token>`, run `scripts/python/bearer_proxy.py` on the
local port; it adds the header and streams responses through.

**Qwen3.8.** Qwen3.8 thinks by default and puts the thinking in `content`, which
breaks action parsing. vLLM ignores the top-level `enable_thinking` the agents
send (only `chat_template_kwargs` reaches the template), so the policy server
runs with `--default-chat-template-kwargs '{"enable_thinking": false}'` and
`--reasoning-parser qwen3` (see
`scripts/bash/qwen3.8/GTA1_server_policy_qwen38_27b.sh`): non-thinking mode for
policy, judge and world model. Qwen3.8 is the Qwen3.5 architecture
(`model_type: qwen3_5`): `_resolve_qwen_planner_model` in `run_gta.sh` maps
`--model *3.8*` to `Qwen/Qwen3.8-27B-FP8`, and
`sampling_params._detect_model_family` gives it the `qwen3.5-vl` sampling
profile.

## VM Provider Architecture

Workers are statically pinned to a provider at spawn time (set via `args.provider_name`).
Each worker runs `_preflight_check()` once at startup, then reuses the VM across tasks.

```
    Providers (static assignment per worker):

    Local Singularity
    +---------------------------------------------------------+
    | Preflight: host reachability via SSH probe               |
    | Ports: dynamic allocation under file lock                |
    | RAM: 5-6.5G per VM (configurable via RAM_SIZE)           |
    +---------------------------------------------------------+

    Remote Singularity (e.g. --providers vmhost1:N)
    +---------------------------------------------------------+
    | Preflight: SSH reachability check at worker startup       |
    | Ports: dynamic allocation via SSH                        |
    | Worker exits if host unreachable                         |
    +---------------------------------------------------------+

    Docker (remote via DOCKER_HOST)
    +---------------------------------------------------------+
    | Preflight: available RAM check at worker startup          |
    | Worker exits if RAM below threshold                      |
    +---------------------------------------------------------+

    Concurrency Controls:
    +------------------------------------------------------------------+
    | Lock / Mechanism          | Scope      | Purpose                 |
    |---------------------------|------------|-------------------------|
    | Port state file lock      | Per host   | Serialize port alloc    |
    | shared_remaining_lock     | All workers| Protect task counter    |
    | task_queue                | All workers| Atomic task dequeue     |
    | shared_max_active_workers | All workers| vLLM autoscaler gate    |
    +------------------------------------------------------------------+
```

### VM Admission Gates (`provider_pool.acquire_slot` / `check_available`)

Before launching a VM for a task, a worker passes through up to three
independent gates (in order). A saturated boot-storm gate parks the claimed
task and retries quietly when a launch reservation clears; other temporary
admission failures return the task to the queue quietly. Tasks are never lost,
only deferred.

| Gate | Condition (singularity) | Env knob | Clears when |
|------|-------------------------|----------|-------------|
| **Host pressure** | `load_per_core > MAX` or `mem_available < MIN` | `OSWORLD_PROVIDER_PRESSURE_MAX_LOAD_PER_CORE` (default 4.0; `run_gta.sh` exports 8), `OSWORLD_PROVIDER_PRESSURE_MIN_FREE_MB` (4096), `OSWORLD_PROVIDER_PRESSURE_SCHEDULING` (1=on) | host load/RAM recovers |
| **Boot-storm** | `launching ≥ max_launching` | disabled for `--parallel_rollout`; otherwise `VM_LAUNCH_OVERCOMMIT_RATIO` (code default 1.5; `configs/batch/*.yaml` set 0.56 → 20 on 72 cores) → `floor(ratio·cores/CPU_CORES)` | in-flight cold boots finish (seconds) |
| **Capacity** (fallback) | `running+launching ≥ max_capacity` | set by `--providers host:N` | a task frees a VM |

Key points:
- `max_capacity` (`--providers host:N`) is a **hard per-run cap**: a run never
  exceeds its own `N` running+launching VMs. Pressure scheduling can only
  *reject* additional launches (load/RAM), never *expand* a run past `N`.
- The qemu count is **scoped per run** by `OSWORLD_RUN_SESSION_ID`: the counter
  (`gta1.preflight.singularity_host_running_vm_count`) tallies only VMs whose
  `/proc/<pid>/environ` carries this run's session id (same per-run matching as
  `scripts/terminate_run_vms.sh`). So **concurrent runs on one host do not count
  against each other's caps** — two independent runs can take `local:40` and
  `local:30` and fill up to 70 VMs together, each enforcing its own cap. Set
  `OSWORLD_PER_RUN_VM_COUNT=0` to restore the legacy host-wide count (all
  `qemu-system` processes), which makes co-located runs share one ceiling.
- A **global host VM cap** applies across runs: `check_available` also counts
  every `qemu-system` process of the user on the host plus launch reservations,
  against `OSWORLD_PROVIDER_HOST_VM_CAPS` (`host:N`, `local` for the local host,
  `*` for any) and a memory-derived cap
  (`0.85 x MemTotal / (RAM_SIZE + 1.5G)`, MemTotal being the cgroup limit
  under Slurm), whichever is lower: an explicit cap can only lower the memory
  one (`OSWORLD_PROVIDER_AUTO_HOST_CAP=0` drops the memory cap). An explicit
  cap above the memory-derived one can run the host out of memory.
  Both counts are weighted: each `qemu-system` counts as its
  `OSWORLD_VM_WEIGHT` environ value (default 1). A `--parallel_rollout` run
  sets it to `1 + n_proposed_actions` (4) for its workers, so the base VM and
  its launch reservation hold the candidates' room before they boot, and the
  candidates launch with 0. Admission needs `count + weight <= cap`, so with
  50 VMs up under a cap of 100 a GT run gets `(100 - 50) / 4 = 12` envs. The
  lock/launching-reservation files live in a shared `_LOCK_DIR`, so the cap and
  boot-storm staggering coordinate across runs. Every spelling of the local
  host (`local`, `localhost`, `127.0.0.1`, the hostname) maps to one lock file,
  and an unknown host-wide VM count reads as full.
- A reset without loadvm (`OSWORLD_LOADVM=0`) stops QEMU and starts it again.
  The worker sets `DesktopEnv.restart_hold` to `SlotLock.hold_capacity`, which
  keeps a launch reservation through that restart. Without it the VM is
  missing from the host count during the restart, a waiting worker passes the
  cap, and the host ends over it.
  A hold has no TTL; it ends when the restart ends or its process dies.
- The boot-storm gate is a concurrency *stagger*, not a total cap — it limits
  how many VMs cold-boot simultaneously, then reopens as boots complete.
- A recognized transient VM-creation failure retries the same claimed task once.
  If that retry also fails, the worker records `task_failure.json`, moves to the
  next task, and the default run-end error pass retries the failed task once.
- `_enforce_vm_limit` (`desktop_env/providers/singularity/ports.py`) applies
  **only** when `SINGULARITY_MAX_VMS` is set to a positive number.

## Singularity VM Port Allocation

Each VM gets 9 always-allocated ports plus up to 2 conditional ports:

```
    Port       | Base   | Allocated Example | When
    -----------|--------|-------------------|---------------------------
    Server     | 5000   | 5005              | always
    VNC Web    | 8006   | 8011              | always
    Chrome     | 9222   | 9227              | always
    VLC        | 8080   | 8085              | always
    Monitor    | 7100   | 7105              | always
    QMP        | 7200   | 7205              | always
    WebSocket  | 5700   | 5705              | always
    SSH        | 2222   | 2227              | always
    RDP        | 3390   | 3395              | always
    QGA        | 7300   | 7305              | GT-rollout only (OSWORLD_ENABLE_QGA)
    App        | 18000  | 18005             | ScienceBoard only (OSWORLD_ENABLE_APP_PORT)

    Allocation: under file lock, scan for first free port >= base
    Release: on env.close(), remove from state file
    State file: /tmp/singularity_ports_state_<uid>.json (local VMs, one per user;
                remote hosts use .singularity_ports_state_remote_<host>.json in the repo)
```

The QEMU Guest Agent (QGA) port is reserved **only** for GT-rollout: `config.sh`
adds the QGA virtio-serial device only when `OSWORLD_ENABLE_QGA` is truthy
(`OSWORLD_GT_ROLLOUT_ACTIVE` must also be set), and the launcher passes
`OSWORLD_ENABLE_QGA` truthy for gt_rollout only. Normal VM runs skip the slot so
they don't consume a host port for an unused device.

The App port forwards the guest's REST port (guest `8000`) to a host port based
at `18000` (avoids colliding with host services like vLLM on `8000`). It is
reserved only for ScienceBoard, where `ScienceBoardDesktopEnv` sets
`OSWORLD_ENABLE_APP_PORT=1` before launch. `DesktopEnv.app_port` is read from the
forwarded host port for the singularity provider, or defaults to guest `8000`
for bridged providers (VMware-style real guest IP).

Task configs start the app with a fixed wait (GrassGIS: 5 s) before the first
REST init request. `desktop_env/scienceboard/adapter.py` additionally waits
for a valid read-only app response before sending the first request of each
init attempt: GrassGIS `GET /dump` must return HTTP 200 and a JSON object
with a `toolbars` object; Celestia/KAlgebra `GET /version` must return HTTP
200 with a non-empty body. The app API version is independent of the task's
VM image version. ChimeraX (including TeXstudio's ChimeraX setup steps)
uses the guest server's `/chimerax/run` bridge with the read-only `version`
command and requires HTTP 200 and JSON with `error: null`.

Connection errors, unsuccessful HTTP responses and empty probe replies
(also invalid JSON for GrassGIS/ChimeraX) are retried in place for
`SB_APP_READY_TIMEOUT_S` (default 120 s per init attempt). Request timeouts
are capped to the remaining budget, and responses arriving at or after the
deadline cannot pass readiness. Requests' read timeout limits inactivity;
an in-flight response can still overrun the budget before being rejected.
Five failed attempts can consume 600 s of readiness waits, plus VM reverts,
boot/setup time and ordinary request timeouts.

Timeout fails the attempt without sending its app command. Task mutations
are never replayed by this gate. A final init step checks readiness if no
earlier app request did, including launch-only Celestia/KAlgebra tasks and
ChimeraX. Its timeout uses the same init retry/revert path; exhausted retries
produce an initialization error, not an evaluation score of zero. Lean and
TeXstudio have no separate app probe; TeXstudio's ChimeraX setup calls use
the bridge gate above. Successful init leaves the gate disarmed, so evaluation
retains normal request failure behavior without an extra readiness wait.
Each successful retry revert refreshes the mixin's forwarded
host address/port and re-arms the gate: cold restarts can allocate new ports.

## Monitor Status Line

The monitor dashboard renders a status line per run with live worker/VM counts:

```
    host@gpu-node10: 60 cores (load 29.9), RAM 4.3G/450.0G, disk 1365.4G/1536.0G
    --num_envs: 72 (68 stepping, 4 evaluating) / 81 active VMs (gpu-node10:59, vmhost1:9, docker:4) ⚡ throttled to 58 (vLLM wait: 53)
    ├────────┤ ├──────────────────────────┤   ├─────────┤ ├──────────────────────────────────┤   ├──────────────────────────────────────┤
    num_envs    worker phase breakdown       VM count    per-host breakdown                      autoscaler throttle
    (from        (from worker_*_task.json     (from       (from vm_host.txt                       (from autoscaler_state.json)
     args.json)   phase field)               running      per task dir)
                                             tasks set)
```

The `host` line above shows resources for the machine the monitor itself runs on.
Under slurm this is intentionally cgroup-scoped (not `/proc/meminfo` / `os.cpu_count()`),
so it reflects **what the monitor's slurm job actually has**, not the physical host:


| Field             | Source                                                                                                                                                          |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| CPU cores         | `os.sched_getaffinity(0)` (slurm-allocated CPU set)                                                                                                             |
| Load avg          | `os.getloadavg()` (host-wide 1-min load — unavoidable)                                                                                                          |
| RAM used / limit  | Cgroup v2 `memory.current` / `memory.max`, walked up from the process's own cgroup path (resolved via `/proc/self/cgroup`) to pick the tightest effective limit |
| Disk used / total | `shutil.disk_usage(cwd)` of the monitor's working directory                                                                                                     |


### Data sources


| Field                     | Source                                               | How computed                                                                                                                                                                                                                                                              |
| ------------------------- | ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `num_envs`                | `args.json`                                          | The `--num_envs` flag from the run's saved args                                                                                                                                                                                                                           |
| `stepping` / `evaluating` | `worker_<N>_task.json`                               | Each worker writes its current phase; `get_worker_phase_counts()` tallies them                                                                                                                                                                                            |
| Active VMs                | `get_currently_running_tasks()`                      | Task dirs that have a `worker_*_task.json` but no `result.txt` yet                                                                                                                                                                                                        |
| Per-host counts           | `vm_host.txt` per task dir (+ `model_args` fallback) | Written right after `env` is ready in the worker main loop; when the file is missing (pre-boot window), `_count_active_vms_by_host()` falls back to `host_utils._get_task_vm_host_label()` which infers from `model_args` (provider / current_server / singularity_hosts) |
| Throttled / vLLM wait     | `autoscaler_state.json`                              | The vLLM autoscaler reduces `shared_max_active_workers` when inference queue backs up                                                                                                                                                                                     |


### Worker phase lifecycle

```
    Worker claims task
         │
    ┌────v─────────────┐
    │ phase: "stepping" │  Worker writes worker_<N>_task.json with phase="stepping"
    │                   │  Agent loop: screenshot → policy → grounding → env.step()
    └────┬─────────────┘
         │  _on_eval_start() callback
    ┌────v───────────────┐
    │ phase: "evaluating" │  Post-task: settlement, evaluation, recording, close VM
    └────┬───────────────┘
         │  result.txt written → task leaves "active" set
         v
    Worker loops back for next task
```

### Autoscaler throttle

When `shared_max_active_workers < num_envs`, the status line shows a red throttle indicator.
Workers check `_should_exit_autoscaler()` before claiming each task — if their
`worker_index >= shared_max_active_workers`, they exit. The autoscaler adjusts this value
based on vLLM inference queue depth to prevent GPU memory exhaustion.

### Key files

- `**monitor/routes/timing.py**`: Computes aggregate payload including `num_envs`, `worker_phase_counts`, `active_vm_by_host`, `monitor_host_info`, `autoscaler`
- `**monitor/run_utils.py**`: `get_worker_phase_counts()`, `get_currently_running_tasks()`
- `**monitor/routes/route_helpers.py**`: `_count_active_vms_by_host()`, `_get_monitor_host_info()` (cgroup-aware CPU/RAM/disk)
- `**monitor/static/index.js**`: Renders the status line (lines ~1670-1745)
- `**scripts/python/gta1/worker.py**`: `_write_worker_current_task()` writes phase to JSON
- `**scripts/python/gta1/worker_helpers.py**`: `_write_worker_current_task()` definition
