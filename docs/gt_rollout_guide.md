# Ground Truth Rollout Guide

**Purpose**: This document explains how GT-Rollout works end-to-end so you can run ground truth rollout + judge experiments (like `--rwom` but with real VM execution instead of LLM-imagined world model).

---

## 1. What is GT-Rollout?

GT-Rollout is an action selection strategy where:

1. The **policy LLM** proposes K candidate actions (same as vanilla/RWOM)
2. Each candidate is **actually executed on the real VM** using QEMU savevm/loadvm
3. A **screenshot is captured** after each execution (ground-truth next state)
4. The VM is **restored** to its pre-action state
5. A **judge LLM** sees all K next-state screenshots and picks the best one

With `--rollout_horizon H` where `H > 1`, each candidate is extended for up to
H real VM steps. After a candidate action is executed and captured, a
single-action horizon policy call chooses the next action from that actual
intermediate screenshot, then rollout continues.

**Key difference from RWOM**: RWOM uses an LLM to *imagine* what would happen after each action. GT-Rollout *actually does it* on the VM and shows the judge real screenshots.


|                             | GT-Rollout         | RWOM                        | Vanilla (policy_only) |
| --------------------------- | ------------------ | --------------------------- | --------------------- |
| **Candidates**              | K (policy LLM)     | K (policy LLM)              | 1 (policy LLM)        |
| **Next-state source**       | Real VM execution  | LLM imagination             | N/A                   |
| **Judge input**             | Actual screenshots | Predicted text trajectories | N/A                   |
| **Requires QEMU snapshots** | Yes                | No                          | No                    |
| **Rollout horizon**           | Real VM horizon via `--rollout_horizon` | Imagined text horizon via `--rollout_horizon` | 1 action              |
| **CLI flag**                | `--gt_rollout`     | `--rwom`                    | `--policy_only`       |
| **Provider**                | Singularity only   | Any                         | Any                   |

> New dataset-aware launches should prefer `scripts/bash/run_eval.sh --dataset osworld`.
> Existing `scripts/bash/run_gta.sh` commands remain supported.

---

## 2. Per-Step Flow Diagram

```
               +--->| obs_t (screenshot)                                |
               |    +---------------------------------------------------+
               |                        |
               |                        v
               |    +---------------------------------------------------+
               |    | [instrumentation, top of step]                    |
               |    |   _probe_vm_count(env, step_idx)                  |
               |    |     -> "VM count before step N:                   |
               |    |         host=X active_vms=K/cap"                  |
               |    |     -> WARNING if K > cap                         |
               |    |   log_step_diagnostics() (qemu_pid, iostat_hot,   |
               |    |     top_threads)                                  |
               |    |     -> WARNING "HOST DISK SATURATED ..."          |
               |    |         if any device util >= 90%                 |
               |    | [lib_run_single.py,                               |
               |    |  desktop_env/controllers/python.py]               |
               |    +-------------------+-------------------------------+
               |                        |
               |                        v
               |    +---------------------------------------------------+
               |    | start_async_savevm(agent) — background thread     |
               |    |   gated by GT_ROLLOUT_ASYNC_SAVEVM=1 (default)    |
               |    |   short-circuits on chained source / active snap |
               |    | [mm_agents/gta1/gt_rollout/snapshot.py]           |
               |    +-------------------+-------------------------------+
               |                        |
               |                        v
               |    +---------------------------------------------------+
               |    | Policy LLM                                        |
               |    |   K candidate actions (~2s)                       |
               |    |   RUNS IN PARALLEL WITH the background savevm     |
               |    | [mm_agents/gta1/gta1_agent.py]                    |
               |    +-------------------+-------------------------------+
               |                        |
               |                        v
               |    +---------------------------------------------------+
               |    | ensure_snapshot_ready — join point                |
               |    |   async: thread.join(), re-raise error, log       |
               |    |     "async savevm completed (bg=X wait=Y)"        |
               |    |   sync (flag off): agent._snapshot_mgr.savevm(...)|
               |    |     -> "GT-Rollout: savevm gt_rollout_state       |
               |    |         completed in X.XXs"                       |
               |    |   overlay at $SINGULARITY_LOCAL_OVERLAY_BASE      |
               |    |     (default: /dev/shm/osworld-singularity)       |
               |    | [mm_agents/gta1/gt_rollout/snapshot.py,           |
               |    |  scripts/python/qemu/hmp.py]                      |
               |    +-------------------+-------------------------------+
               |                        |
               |                        v
               |    +---------------------------------------------------+
               |    | SERIAL (K <= 5) -- one at a time                  |
               |    | [pre_ground_candidates() + rollout_single_action()]|
               |    |                                                   |
               |    |  PRE-GROUNDING (overlapped with savevm wait):     |
               |    |    All K in parallel via ThreadPoolExecutor:      |
               |    |      ground(a1): ACI "agent.click('X')"          |
               |    |        -> grounding vLLM call w/ obs screenshot   |
               |    |        -> pixel coords (x,y)                      |
               |    |        -> pyautogui.click(x,y)                    |
               |    |      ground(a2), ground(aK): same, concurrent    |
               |    |    wall-time: ~2.5s (or ~5.5s with --zoom_in)    |
               |    |    net cost: ~0s (savevm ~7s > grounding ~5.5s)  |
               |    |  [mm_agents/gta1/gt_rollout/grounding.py          |
               |    |   :: pre_ground_candidates()]                     |
               |    |                                                   |
               |    |  ROLLOUT (pre-grounded h=0 per candidate):        |
               |    |  loadvm -> exec a1 -> settle -> screenshot s'1    |
               |    |         -> if rollout_horizon>1:                    |
               |    |              vanilla-format horizon policy        |
               |    |              -> exec next action -> screenshot    |
               |    |              -> repeat until horizon/max_steps      |
               |    |         -> wait_for_recovery                      |
               |    |  loadvm -> exec a2 -> settle -> screenshot s'2    |
               |    |         -> optional horizon-policy extension      |
               |    |         -> wait_for_recovery                      |
               |    |  loadvm -> exec aK -> settle -> screenshot s'K    |
               |    |         -> optional horizon-policy extension      |
               |    |         -> start_async_last_loadvm (bg thread)    |
               |    |            gated by GT_ROLLOUT_ASYNC_LAST_LOADVM  |
               |    |            (default on; skipped when parallel     |
               |    |            mgr set, state0-verify enabled, or     |
               |    |            loadvm-state0 assertion enabled)       |
               |    |                                                   |
               |    |  (all savevm/loadvm hit tmpfs -> memcpy speed)    |
               |    +---------------------+-----------------------------+
               |                          | (or)
               |    +---------------------+-----------------------------+
               |    | PARALLEL (--parallel_rollout) -- K QEMU VMs       |
               |    | [ParallelRolloutManager.rollout()]                |
               |    |                                                   |
               |    |  GROUNDING (all K in parallel, then eval serial): |
               |    |    ground(a1) \                                   |
               |    |    ground(a2)  > ThreadPoolExecutor               |
               |    |    ground(aK) /   ~same wall-time as 1 call       |
               |    |    eval each result sequentially (microseconds)   |
               |    |  [mm_agents/gta1/gt_rollout/all_candidates.py     |
               |    |   :: rollout_all_candidates()]                    |
               |    |                                                   |
               |    |  pause main VM                                    |
               |    |  isolate vmstate qcow2 x K in parallel            |
               |    |  launch K VMs                                     |
               |    |                                                   |
               |    |  VM1: exec a1 -> wait 5s -> s'1 \                 |
               |    |  VM2: exec a2 -> wait 5s -> s'2  > parallel       |
               |    |  VMK: exec aK -> wait 5s -> s'K /                 |
               |    |                                                   |
               |    |  kill K VMs, resume main VM                       |
               |    +---------------------+-----------------------------+
               |                          | collected: s'1...s'K
               |                          v
               |    +---------------------------------------------------+
               |    | Judge LLM                                         |
               |    |   input: obs_t + s'1..s'K + actions + RAG         |
               |    |   output: best index j*                           |
               |    |   RUNS IN PARALLEL WITH async last-loadvm         |
               |    |     (serial+cold path, see above)                 |
               |    | [mm_agents/gta1/gt_rollout/judge.py               |
               |    |   :: judge_with_next_gt_states(),                 |
               |    |      build_judge_messages(),                      |
               |    |      call_judge_llm()]                            |
               |    +---------------------+-----------------------------+
               |                          |
               |                          v
               |    +---------------------------------------------------+
               |    | join_async_last_loadvm — join point               |
               |    |   logs "async last-loadvm completed              |
               |    |     (bg=X wait=Y)" when a thread was in flight    |
               |    | [mm_agents/gta1/gt_rollout/snapshot.py,           |
               |    |  mm_agents/gta1/gt_rollout/select.py]             |
               |    +---------------------+-----------------------------+
               |                          |
               |                          v
               |    +---------------------------------------------------+
               |    | Execute a_{j*} on main VM for real                |
               |    | [lib_run_single.py: env.step() +                  |
               |    |  mm_agents/gta1/gta1_agent_gt_rollout.py          |
               |    |   :: notify_action_committed()]                   |
               |    +---------------------+-----------------------------+
               |                          |
               |    +---------------------+-----------------------------+
               |    | obs_{t+1} (snapshot stale, savevm next)           |
               +----+---------------------------------------------------+

           [on task thread timeout / InstanceFailedError:]
           worker._close_watchdog(env, ...)
             -> runs env.close() in daemon thread, capped at 30s
             -> env.close() -> provider.stop_emulator() -> pkill qemu
             -> "env.close() succeeded/errored/hung for ..."
             -> env = None; next iteration spawns fresh VM
```

---

## 3. Code-Level Flow

```
┌───────────────────────────────────────────────────────────────┐
│  run_multienv_gta1.py                                         │
│  ├── Parse CLI args (--gt_rollout)                            │
│  ├── cli_args.py: pre-flight probe                            │
│  │    ├── _singularity_host_running_vm_count() for every host │
│  │    └── Log "[preflight] singularity/{host}: N qemu ..."    │
│  │         + WARNING if N > 0 (concurrent run or stale qemu)  │
│  ├── worker.py: _setup_gt_rollout_env()                       │
│  │    └── Auto-set: ENABLE_SNAPSHOTS=1, RAM_SIZE=...          │
│  └── Spawn worker processes                                   │
│       └── worker.py: run_env_tasks_qwen()                     │
│            ├── agent = _create_agent(args)                    │
│            │    └── GTA1AgentGTRollout(**agent_kwargs)        │
│            │                                                  │
│            └── while True: (worker main loop)                 │
│                 ├── item = _claim_next_task(queue)            │
│                 ├── if env is None: _try_create_env()         │
│                 │    └── provider.start_emulator()            │
│                 │         (overlay dir lives at               │
│                 │          $SINGULARITY_LOCAL_OVERLAY_BASE    │
│                 │          default /dev/shm/osworld-*)        │
│                 ├── desktop_env._save_state("init_state")     │
│                 │    └── "Saved init snapshot in X.XXs ..."   │
│                 │                                             │
│                 ├── env = _run_task(item, env, ...)           │
│                 │    └── threading.Thread(target=_target)     │
│                 │         └── _process_single_task()          │
│                 │              ├── gt_rollout_setup.setup_gt_rollout_agent │
│                 │              └── lib_run_single.run_single_example()    │
│                 │                   └── Per-step loop:                    │
│                 │                        ├── _probe_vm_count(env, step)   │
│                 │                        │   -> "VM count before step N"  │
│                 │                        ├── agent.predict(instruction, obs) │
│                 │                        │    ├── Policy LLM → K candidates │
│                 │                        │    └── _select_candidate()    │
│                 │                        │         ├── ensure_snapshot_ready │
│                 │                        │         │   [gt_rollout/snapshot.py] │
│                 │                        │         │   savevm (tmpfs)    │
│                 │                        │         │   -> "GT-Rollout:   │
│                 │                        │         │     savevm ... in X.XXs" │
│                 │                        │         ├── rollout_all_candidates │
│                 │                        │         │   [gt_rollout/all_candidates.py] │
│                 │                        │         │    ├── Execute on VM │
│                 │                        │         │    ├── log_step_diagnostics │
│                 │                        │         │    │   -> WARNING "HOST DISK SATURATED" │
│                 │                        │         │    │      if any dev util >= 90% │
│                 │                        │         │    ├── Screenshot    │
│                 │                        │         │    └── loadvm (restore) │
│                 │                        │         ├── Judge picks best  │
│                 │                        │         │   [gt_rollout/judge.py] │
│                 │                        │         └── Chain from best (parallel) │
│                 │                        ├── env.step(selected_action)   │
│                 │                        └── notify_action_committed()   │
│                 │                                                        │
│                 │                   Post-loop: agent.cleanup_snapshot()  │
│                 │                                                        │
│                 │    ├── t.join(timeout=_TASK_TIMEOUT=15300s)             │
│                 │    │                                                   │
│                 │    ├── if t.is_alive():  # task hung                   │
│                 │    │    ├── "Abandoning VM" warning                    │
│                 │    │    ├── _close_watchdog(env, ...)                  │
│                 │    │    │    └── daemon thread running env.close()    │
│                 │    │    │         ├── provider.stop_emulator()        │
│                 │    │    │         ├── SIGTERM/SIGKILL qemu pgid       │
│                 │    │    │         └── rmtree overlay dir              │
│                 │    │    │    └── cap at ENV_CLOSE_WATCHDOG_SEC=30s    │
│                 │    │    └── return None  (next iter spawns fresh VM) │
│                 │    │                                                   │
│                 │    ├── elif InstanceFailedError:                       │
│                 │    │    └── _close_watchdog(env, ...)                  │
│                 │    │         └── return None                           │
│                 │    │                                                   │
│                 │    └── else: return env  (reuse for next task)         │
│                 │                                                        │
│                 └── loop back to _claim_next_task                        │
└───────────────────────────────────────────────────────────────┘
```

---

## 4. Key Files


| File                                          | What it does                                                                                                                |
| --------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `scripts/python/run_multienv_gta1.py`         | CLI entrypoint; parses args and spawns workers                                                                              |
| `scripts/python/gta1/cli_args.py`             | Defines `--gt_rollout`, `--num_actions`, `--fast_screenshot`, ... and related args                                          |
| `scripts/python/gta1/worker.py`               | `_setup_gt_rollout_env()`, `_create_agent()` (instantiates GTA1AgentGTRollout), `_run_task()`, `_close_watchdog()`          |
| `scripts/python/gta1/worker_task.py`          | `_process_single_task()`, `_run_gta1_task()` — calls setup_gt_rollout_agent after env.reset, then runs task                 |
| `scripts/python/gta1/gt_rollout_setup.py`     | `setup_gt_rollout_agent()` — wires snapshot mgr, controller, parallel mgr, balloon                                          |
| `scripts/python/qemu/hmp.py`                  | `QEMUSnapshotManager` — savevm/loadvm via QEMU monitor telnet (also `info_status`, `info_balloon`)                          |
| `lib_run_single.py`                           | Main task loop: `_probe_vm_count`, calls agent.predict → env.step → notify → cleanup                                        |
| `mm_agents/gta1/gta1_agent.py`                | Base GTA1Agent (policy generation, grounding, `_ground_validate_execute`)                                                   |
| `mm_agents/gta1/gta1_agent_gt_rollout.py`     | **Core agent**: predict → savevm → rollout → judge → select; `_select_candidate`, `notify_action_committed`, `cleanup_snapshot` |
| `mm_agents/gta1/gt_rollout/snapshot.py`       | Snapshot lifecycle: `start_async_savevm`, `ensure_snapshot_ready`, `start_async_last_loadvm`, `join_async_last_loadvm`, `wait_for_vm_recovery`, `cleanup_snapshot_resources` |
| `mm_agents/gta1/gt_rollout/select.py`         | `select_candidate()` — orchestrates judge call, caches winning candidate's grounded pyautogui code                          |
| `mm_agents/gta1/gt_rollout/single_action.py`  | `rollout_single_action()` (with `grounding.py` `pre_ground_candidates()` and `all_candidates.py` `rollout_all_candidates()`) — per-candidate VM execution + screenshot  |
| `mm_agents/gta1/gt_rollout/balloon.py`        | `get_balloon_target()`, `drop_guest_page_cache()` — pre-savevm memory shrink                                                |
| `mm_agents/gta1/gt_rollout/io_utils.py`       | `save_rollout_screenshot()` — persists rollout screenshots for traj.jsonl                                                   |
| `mm_agents/gta1/gt_rollout/judge.py`          | `build_judge_messages()`, `call_judge_llm()`, `judge_with_next_gt_states()` — the GT judge LLM call                         |
| `mm_agents/gta1/gt_rollout/horizon.py`        | `policy_single_action()` — single-action vanilla-format horizon policy helper for `--rollout_horizon > 1`                    |
| `mm_agents/gta1/prompt_GT_judge.py`           | GT judge prompt constants (evaluation criteria, rules, templates)                                                           |
| `mm_agents/gta1/prompts_rwom.py`              | RWOM ranker prompt constants (criteria adapted for the GT judge)                                                            |
| `mm_agents/gta1/gt_rollout/parallel/rollout.py` | `ParallelRolloutManager.rollout()` — launches K ephemeral QEMU VMs when `--parallel_rollout` is set                         |
| `mm_agents/gta1/gt_rollout/parallel/warm_vm_pool.py` | `WarmVMPool` — keeps K rollout VMs alive across steps/tasks; `warm_reload()` overlay-based snapshot refresh                 |
| `mm_agents/gta1/gt_rollout/parallel/shared.py` | Shared parallel timing templates, action command construction, env flags, and QGA execution helpers                         |
| `desktop_env/controllers/python.py`           | `get_screenshot_fast`, `get_screenshot_rollout`, `close_connections`, `log_step_diagnostics`                                |
| `desktop_env/controllers/settle.py`           | `adaptive_settle()` — UI settle helper used by rollout                                                                      |
| `desktop_env/desktop_env.py`                  | `_save_state("init_state")` init snapshot saved on first env.reset for fast loadvm resets                                   |


---

## 5. How the Rollout Works (Step by Step)

### 5.1 Snapshot Creation (async, overlapped with policy LLM)

At the top of `predict()`, `start_async_savevm(agent)` launches `savevm` in a
background thread (gated by `GT_ROLLOUT_ASYNC_SAVEVM=1`, default on). The thread
calls `agent._snapshot_mgr.savevm(...)` while the main thread proceeds to the
policy LLM call (~2s). When savevm takes longer than the policy LLM, most of the
savevm wall-clock is hidden behind it.

Short-circuits without starting a thread when:
- `GT_ROLLOUT_ASYNC_SAVEVM != "1"` — falls back to sync savevm in `ensure_snapshot_ready`
- `agent._parallel_mgr.has_chained_source()` — prior step's best-candidate VM already has the snapshot
- `agent._has_active_snapshot` is already `True`

The main thread joins the background thread in `ensure_snapshot_ready()` before
rollout starts. Log: `"async savevm completed (bg=X.XXs, main thread waited=Y.YYs)"`.
When `Y < X`, the overlap saved `X-Y` seconds. Step log shows `savevm=Y.Y(bg=X.X)`.
Errors in the background thread are stored and re-raised at join time so they
appear in the main thread's call stack. See `start_async_savevm()` in
[mm_agents/gta1/gt_rollout/snapshot.py](../mm_agents/gta1/gt_rollout/snapshot.py).

### 5.2 Snapshot Readiness in `_select_candidate()`

Before rollout begins, `ensure_snapshot_ready()` guarantees a snapshot exists via
three paths (checked in order):

1. **Chaining** (parallel mode): if `_parallel_mgr.has_chained_source()` is true,
   the snapshot already exists from the prior step's best-candidate VM — no new
   savevm is needed.
2. **Async join**: if `_async_savevm_thread is not None`, join the background thread,
   re-raise any captured error, log timing, and set `_has_active_snapshot = True`.
   Fast path when savevm already finished before the policy LLM returned.
3. **Sync savevm**: fallback when `GT_ROLLOUT_ASYNC_SAVEVM=0` or thread was never
   started. Calls `snapshot_mgr.savevm("gt_rollout_state", ...)` inline. Optionally
   inflates the memory balloon to reduce snapshot size.

`_has_active_snapshot` caches the result within a step and is cleared by
`notify_action_committed()` after the selected action commits.

### 5.3 Serial Rollout (K <= 5 candidates)

For each candidate action ([mm_agents/gta1/gt_rollout/single_action.py](../mm_agents/gta1/gt_rollout/single_action.py) `rollout_single_action`):

1. `controller.execute_python_command(action_code)` — runs the pyautogui action on the live VM
2. `adaptive_settle()` ([desktop_env/controllers/settle.py](../desktop_env/controllers/settle.py)) — UI settle helper, polls 1–5s. Fixed-sleep fallback is `GT_FIXED_SETTLE_S` seconds (default 2.0s). Parallel and warm-pool paths reuse the same adaptive visual settle through their controller adapter, without Chrome CDP loading checks.
3. `controller.get_screenshot_fast()` ([desktop_env/controllers/python.py](../desktop_env/controllers/python.py)) — capture the next-state screenshot using mss + JPEG (q=70), ~10x faster than PNG. **On by default.** Falls back to `get_screenshot_rollout()` (PNG, tight timeouts) if the guest doesn't support `?fast=1`. Disable with `--fast_screenshot False`.
4. `snapshot_manager.loadvm("gt_rollout_state")` ([scripts/python/qemu/hmp.py](../scripts/python/qemu/hmp.py)) — restore VM to pre-action state
5. `controller.close_connections()` ([desktop_env/controllers/python.py](../desktop_env/controllers/python.py)) — kill any stale host-side HTTP connections (QEMU's SLiRP TCP state is rolled back by loadvm, invalidating pooled sockets)
6. `wait_for_vm_recovery()` ([mm_agents/gta1/gt_rollout/snapshot.py](../mm_agents/gta1/gt_rollout/snapshot.py)) — poll the `/screenshot` endpoint until it responds (up to 8 attempts, 0.5s interval). Also calls `close_connections()` at the start. If the VM doesn't respond, the recovery sequence is:
   - **NIC reset**: toggle the guest network link off/on via QEMU monitor (`set_link net0 off/on`) to clear stale TCP state, then poll again
   - **Retry loadvm**: if NIC reset didn't help, re-issue `loadvm` + NIC reset + `close_connections()` + poll again
   - **Fail-fast**: if still unresponsive, raise `InstanceFailedError` immediately (instead of wasting ~3.5 min on cascading timeouts)

**Hung QEMU diagnostics (2026-10-11).** A QMP `stop` once froze QEMU's main
loop mid-`loadvm` (one hang in ~17k loadvm ops; no backtrace survived). Now,
when the task error chain contains a QMP timeout/unreachable message
(`qemu_crash_logging.qemu_monitor_unreachable`), `write_qemu_crash_bundle`
attaches `gdb` to the local QEMU found by its `-qmp tcp:localhost:<port>,`
argument and runs `thread apply all bt` (60s cap). The full output lands in
`<run_dir>/qemu_logs/worker_<i>_<pid>/qemu_hang_backtrace_<qemu_pid>_<ts>.txt`,
which survives the task-dir wipe on rerun; its tail is the bundle's
`qemu_backtrace` field. The same predicate makes `_handle_task_error` skip
the error-step screenshot, which otherwise burned ~4 min in screendump/HTTP
retries against a dead monitor.

Non-executable actions (WAIT, FAIL, DONE) skip execution and return the current screenshot.

### 5.9 Horizon Policy Format (`--rollout_horizon > 1`)

For horizon steps after the initial candidate action, GT-Rollout calls
`mm_agents/gta1/gt_rollout/horizon.py::policy_single_action()` to choose one
next action from the latest real rollout screenshot. That call now uses the
same vanilla policy message shape as normal policy mode:

- The user message starts with policy tutorial/RAG parts when `--rag_policy` is enabled.
- The history is built with `MessageBuilder.build_history_content()`. With
  `--adaptive_max_pixels`, its history screenshots (including these
  rollout-so-far ones) get a per-step pixel budget based on whether the
  screen changed since the prior step, instead of one flat cap — see
  `docs/model_architecture.md`.
- Real task history is extended locally with the rollout-so-far actions,
  thoughts, and screenshots; `agent.thoughts`, `agent.actions`, and
  `agent.observations` are not mutated.
- The latest rollout screenshot fills the vanilla current-screenshot slot.
- The footer uses `Step {agent.current_step + horizon_index} of {agent.max_steps}`,
  so last-step semantics match vanilla policy mode.

`traj.jsonl` persists both `gt_rollouts_grounded` (per-horizon pyautogui code)
`gt_rollouts_actions` (per-horizon policy actions), and `gt_rollouts_thoughts`
(candidate rationale plus horizon-policy thoughts) for post-mortem analysis.
For `--rollout_horizon > 1`, `gt_rollouts[candidate]` is a State 1..N list of
post-action screenshots; for depth 1 it remains the legacy single path string.
Only State 1 is carried into the next real step's STATE1 live-vs-rollout
verification; State 2..N are retained for judge context and monitor inspection
only.

### Fast Screenshot Flag

GT-Rollout uses the fast path (mss + JPEG q=70) **by default**. To disable and fall back
to the legacy pyautogui + PNG path, pass `--no_fast_screenshot` or set `GT_FAST_SCREENSHOT=0`:

```bash
# Disable fast screenshot (legacy PNG path, for baseline profiling)
bash scripts/bash/run_gta.sh --gt_rollout --fast_screenshot False ...

# Or environment variable
GT_FAST_SCREENSHOT=0 bash scripts/bash/run_gta.sh --gt_rollout ...
```

**Prerequisites** for the fast path (enabled by default):
- Guest VM must have `mss` installed (`pip install mss`)
- Guest `server/main.py` must support `?fast=1` (updated version)
- Both are applied by running: `python scripts/python/bake_fast_screenshot.py`

The fast path falls back to `get_screenshot()` automatically if the guest doesn't support `?fast=1`.

### Post-loadvm Screenshot Timeout Fix

The biggest screenshot cost was not capture speed — it was **timeout failures** after `loadvm`. ~63/213 tasks hit ~75s timeouts, skewing the average from 0.6s to 8.8s.

**Root cause**: after `loadvm`, QEMU restores the VM's full TCP state (including SLiRP). Host-side sockets from previous requests may become stale. The default `get_screenshot()` path uses generous timeouts (10s connect, 20s read, 2 retries + recovery = ~75s worst case). For the rollout hot path, the server was just confirmed alive by `wait_for_vm_recovery()`, so such generous timeouts waste time when something goes wrong.

**Fix** (`get_screenshot_rollout()`):

| Parameter | Default path | Rollout path |
|-----------|-------------|-------------|
| Connect timeout | 10s | **3s** |
| Read timeout | 20s | **5s** |
| Retry count | 2 + 1 recovery | **4** (no recovery phase) |
| Worst case | ~75s | **~22s** |
| `Connection` header | (default) | `close` (prevent keep-alive) |

Additionally, `close_connections()` is called on the controller after every `loadvm` to flush any stale HTTP connection pools before the next poll or screenshot request.

**Environment variable overrides**:

| Variable | Default | Description |
|----------|---------|-------------|
| `ROLLOUT_SCREENSHOT_TIMEOUT_CONNECT` | 3.0 | Connect timeout for rollout screenshots |
| `ROLLOUT_SCREENSHOT_TIMEOUT_READ` | 5.0 | Read timeout for rollout screenshots |
| `ROLLOUT_SCREENSHOT_RETRIES` | 4 | Number of retry attempts |
| `ROLLOUT_SCREENSHOT_RETRY_INTERVAL` | 0.5 | Seconds between retries |

### Screenshot Performance Profiling

The post-action screenshot is the **second-largest time cost** per candidate (after `ui_settle`). Use the profiling tools to measure and optimize:

```bash
# Run from host against a running VM:
python scripts/python/diagnostics/profile_screenshot.py http://<vm_host>:<port> --iterations 5
```

**Per-phase breakdown** (guest-side, `GET /screenshot_profile`):

| Phase | Old path (PNG+cursor) | Fast path (mss+JPEG) | What it does |
|-------|-----------------------|----------------------|-------------|
| 1. `Xcursor()` query | ~100-200ms | **skipped** | Xlib call to read cursor image |
| 2. Screen capture | ~500-1000ms (scrot subprocess) | **~20-50ms** (mss, direct X11 SHM) | Grab framebuffer pixels |
| 3. Cursor paste | ~5-20ms | **skipped** | PIL composite cursor onto image |
| 4. Image encode | ~800-1500ms (PNG to disk) | **~100-200ms** (JPEG q=70 to BytesIO) | Compress + serialize |
| 5. Disk read-back | ~50-100ms | **skipped** (in-memory) | Read PNG file for send_file() |
| 6. HTTP transfer | ~300-800ms (2-5MB PNG) | **~50-150ms** (~200-400KB JPEG) | QEMU virtio-net to host |
| **Total per screenshot** | **~1800-3600ms** | **~200-500ms** | |
| **Total for 3 candidates** | **~5.4-10.8s** | **~0.6-1.5s** | |

The `mss` library captures via X11 shared memory (`XShmGetImage`), bypassing `scrot`'s subprocess+temp-file overhead. It must be `pip install mss` in the guest VM (done automatically by `bake_vm_packages.py`).

Timeline for 3 candidates (serial, all synchronous):

```
t=0s       t=Δ        t=2Δ       t=3Δ       t=3Δ+judge
|----------|----------|----------|----------|
 cand 0     cand 1     cand 2    judge LLM
 exec+cap   exec+cap   exec+cap
 +restore   +restore   +restore
```

### 5.4 Parallel Rollout

When `--parallel_rollout` wires `_parallel_mgr` and there is more than one candidate, `ParallelRolloutManager.rollout()` launches K ephemeral QEMU VMs:

1. **Pause** main VM (`HMP stop`) so disk files are stable
2. **Reflink-copy** the main VM's boot.qcow2 → K independent copies (instant via CoW on XFS/btrfs)
3. **Launch** K QEMU processes via `apptainer exec <sif> qemu-system-x86_64 -loadvm gt_rollout_state`
4. **Wait** for K guest Flask servers (threaded polling)
5. **Capture stable State 0** on each candidate VM before action dispatch
6. **Execute** K actions in parallel (ThreadPoolExecutor)
7. **Settle and screenshot** all K post-action states
8. **Kill** K QEMUs, **resume** main VM
9. Clean overlays (deferred if chaining — `defer_cleanup=True`)

The cold and warm parallel paths reuse the shared adaptive visual-settle loop
before retaining its final successful poll as State 0. Its shared defaults are
a first poll after 1 second, 0.5-second subsequent polls, three stable frames,
and a 5-second visual budget. This reduces the risk that an asynchronous
post-`loadvm` paint becomes the pre-action baseline; post-action settle and
capture are unchanged. After the first horizon action, candidate-local State0
capture overlaps the horizon policy and grounding calls, then action execution
validates the prepared frame against one fresh screenshot. Matching frames are
reused; drift triggers synchronous restabilization. `state0_capture_s` remains total capture work,
`state0_wait_s` records only critical-path blocking, and `state0_settle_s`
records adaptive-settle work. The monitor shows wait time as `state0` and keeps
overlapped work in parentheses.

If chaining is available, overlays from the selected VM are kept for the next step.

Timeline (parallel):

```
t=0s    t=1s          t=30s        t=32s
|-------|-------------|------------|
 pause   create K      all K VMs    kill VMs
 main    overlays +    exec+capture resume main
 VM      launch VMs    in parallel
```

### 5.5 Judge Selection

After capturing K next-state screenshots, `select_candidate()` ([mm_agents/gta1/gt_rollout/select.py](../mm_agents/gta1/gt_rollout/select.py)) calls `judge_with_next_gt_states()` ([mm_agents/gta1/gt_rollout/judge.py](../mm_agents/gta1/gt_rollout/judge.py)). That helper uses `build_judge_messages()` to assemble a multimodal prompt (evaluation criteria adapted from the RWOM ranker in `prompts_rwom.py`) and `call_judge_llm()` to issue the LLM call:

The judge image parts are policy-preprocessed. The current screenshot reuses
the already policy-encoded image when that cache is present, and rollout
post-action screenshots go through the same screenshot encoder configuration
used by policy prompts (`max_image_pixels`, model resize factor, WebP/PNG MIME)
instead of raw VM PNG base64.

```
[TUTORIAL/REFERENCE (if RAG available, via _rag_parts_to_content)]

"You are a desktop computer agent judge on Ubuntu with internet access.
You are evaluating K candidate actions for a computer task
by comparing ACTUAL next-state screenshots from VM rollouts."

"Task: <instruction>"
"Current step: X of Y"
(if last step: "THIS IS THE LAST STEP. Only agent.done() or agent.fail() can succeed.")

# Evaluation criteria
1. Feasibility — Was the action actually performed? Real state change in screenshot?
2. Correctness — Does the action target the right UI elements for the goal?
3. Effectiveness — Does the after-screenshot show meaningful progress?
4. Matchness — Does the action correspond exactly to names/nouns in the task?
5. No regression — Did the action break anything or navigate away?
6. Completion — If agent.done() is called, does the screenshot confirm task is done?

# Rules
- If tutorial starts with 'Infeasible', prefer agent.fail().
- Do NOT prefer an action tried repeatedly without progress.
- If task is already complete, prefer agent.done().
- On the LAST step, only agent.done() or agent.fail() can succeed.
- Trust ACTUAL screenshots over any rationale — screenshots are ground truth.

# Candidates

--- Current state (before any action) ---
[Current state screenshot]

Candidate 1:
Action: agent.click('submit button')
Rationale: ...
--- Screenshot after executing Candidate 1 ---
[Screenshot after Candidate 1]

Candidate 2:
Action: agent.hotkey(['ctrl', 's'])
Rationale: ...
--- Screenshot after executing Candidate 2 ---
[Screenshot after Candidate 2]

# SELECTION
```json
{
  "thought": "TASK_CHECK ...; LAST_EFFECT ...; CANDIDATE_CHECKS ...",
  "ranking": [x, x, x]
}
```
```

The judge LLM client is resolved as: `vllm_judge_client` → fallback to `vllm_policy_client` → fallback to `vllm_planner_client`. Temperature=0.0, max_tokens=1024.

The response is parsed by `extract_ranking_from_response` (shared with the R-WoM and GTA1 judges): `ranking` must list every 0-indexed candidate exactly once, and `ranking[0]` is executed. Invalid rankings are retried once, then raise rather than defaulting to candidate 0. A response cut off by `finish_reason=length` is accepted when a complete, valid `ranking` was still parsed (only the `thought` was truncated); the raw truncated text is kept as the rationale. A response truncated before any `ranking` is emitted is still retried, then raises.

Token usage is tracked via `current_step_tokens_ref` and `select_tokens_ref`.

### 5.6 Action Commitment

After the judge selects the best candidate:

1. **Grounding reuse** — `select_candidate()` stashes the winning candidate's
   horizon-0 grounded pyautogui code on `agent._selected_candidate_pyautogui`.
   At commit-dispatch, `_ground_validate_execute()` uses that cached code
   verbatim and **skips the second grounding call**. Without this, a fresh
   grounding call on the same `obs["screenshot"]` would produce different
   coordinates (vLLM batching non-determinism flips argmax on close coordinate
   tokens even at `temperature=0`), diverging the VM state from the rollout's
   post-action prediction and triggering a STATE1 MISMATCH at the next step.
2. `env.step(selected_action)` — executes the chosen action **for real** on the main VM
3. `agent.notify_action_committed()` — sets `_has_active_snapshot = False` (VM state has changed)
4. Next step will create a new savevm

### 5.7 Post-Loop Cleanup

After all steps complete, `lib_run_single.py` calls `agent.cleanup_snapshot()`:

1. `_parallel_mgr.cleanup_all()` — clean up all parallel rollout resources
2. `_snapshot_mgr.delvm("gt_rollout_state")` — delete the snapshot
3. Sets `_has_active_snapshot = False`

Parallel rollout tracks rollout-owned qcow2 files in an overlay registry. Each
record stores the file path, role, optional backing parent, owning QEMU pid, and
whether OSWorld owns the file. Cleanup first verifies that a QEMU process owns a
registered overlay before killing it, then removes registered children before
their parent/backing files. Directory-level `rm -rf` remains a best-effort final
cleanup for empty rollout directories, not the primary ownership model.

The default cold parallel rollout path still uses the existing candidate qcow2
copy behavior so internal `savevm` snapshots remain visible. Backed-overlay
cold rollout should be introduced only behind an explicit opt-in flag after the
ownership cleanup path is stable.

### 5.8 Chaining Optimization (Parallel Mode Only)

To avoid re-doing savevm every step:

- After judge selects candidate K, call `chain_from_best(K)`
- This does savevm on rollout VM K's qcow2 (background thread)
- Keeps that qcow2 as the starting point for next step's rollouts
- Kills all other rollout VMs
- Net effect: next step's savevm is already done
- In `predict()`, if `_parallel_mgr.is_chain_pending()`, skip starting a new savevm

---

## 6. How to Run

### 6.1 Basic Command

```bash
python scripts/python/run_multienv_gta1.py \
  --headless \
  --gt_rollout \
  --provider_name singularity \
  --num_envs 2 \
  --planner_model o3 \
  --num_actions 3 \
  --max_steps 50 \
  --result_dir ./results/gt_rollout_run
```

### 6.2 With Separate Judge vLLM

```bash
python scripts/python/run_multienv_gta1.py \
  --headless \
  --gt_rollout \
  --provider_name singularity \
  --num_envs 2 \
  --planner_model o3 \
  --judge_seperate_vllm \
  --vllm_judge_base_url http://localhost:8003/v1 \
  --num_actions 3 \
  --max_steps 50 \
  --result_dir ./results/gt_rollout_run
```

### 6.3 Key CLI Arguments


| Argument                      | Description                                                  | Default |
| ----------------------------- | ------------------------------------------------------------ | ------- |
| `--gt_rollout`                | Enable GT-rollout mode. Uses serial candidate rollout unless `--parallel_rollout` is also set. | off     |
| `--parallel_rollout`          | With `--gt_rollout`, execute candidate rollouts on parallel cloned VMs instead of the serial savevm/loadvm path. | off     |
| `--provider_name singularity` | **Required** — only singularity supports QEMU monitor access | —       |
| `--num_actions K`      | Number of candidate actions to generate and rollout          | 3       |
| `--rollout_horizon H`           | Rollout horizon length per candidate. In GT-Rollout, omitted means one-step real VM rollout; `H>1` uses vanilla-format single-action policy prompts for follow-up actions. In R-WoM, omitted means `RWOM_ROLLOUT_STEPS` or 3 imagined steps. Parallel GT rollout still falls back to horizon 1. | mode-specific |
| `--planner_model`             | Policy LLM model (generates candidates)                      | —       |
| `--sampling_profile`          | Sampling hyperparameter profile (auto-detects from model)    | auto    |
| `--judge_seperate_vllm`       | Use separate vLLM server for judge                           | off     |
| `--vllm_judge_base_url`       | Judge vLLM URL (if separate)                                 | —       |
| `--reuse_actions_from <run_id>`| Replay actions from a previous run (skip LLM, test pipeline) | off     |
| `--max_steps`                 | Max steps per task                                           | 15      |
| `--num_envs`                  | Number of parallel worker VMs                                | 1       |


### 6.4 Environment Variables


| Variable                | Description                                                                    | Default |
| ----------------------- | ------------------------------------------------------------------------------ | ------- |
| `ENABLE_SNAPSHOTS`      | Auto-set to `1` by `--gt_rollout`                                              | —       |
| `RAM_SIZE`              | Auto-set by `--gt_rollout` (smaller = faster savevm)                           | —       |
| `GT_ROLLOUT_BALLOON_MB` | Balloon target for savevm optimization. `-1`=auto, `0`=disabled, `>0`=fixed MB | `-1`    |
| `GT_ROLLOUT_ASYNC_SAVEVM` | Overlap `savevm` with the policy LLM call in a background thread. `1`=on (default), `0`=sync savevm (legacy). The thread starts at the top of `predict()` and is joined inside `ensure_snapshot_ready()` during candidate selection. Log lines `async savevm ... completed (bg=X, main thread waited=Y)` show the savings — when `Y < X`, the overlap is hiding `(X-Y)` of savevm wall-clock behind the policy LLM call. Step-level rollout log prints `savevm=Y.Y(bg=X.X)`. | `1`     |
| `GT_ROLLOUT_ASYNC_REF_STATE0` | After async `savevm`, overlap the reference-main `loadvm`+recovery+State0 settle/capture with the remaining policy call and warm candidate reload. Candidate disk/vmstate copies complete before the reference restore starts; the settled main VM is paused until selection consumes it. Failure resumes the main VM and uses the existing synchronous reference restore. Monitor timing shows critical-path `ref_ss` plus full background work as `bg`. | `1` |
| `OSWORLD_SNAPSHOT_MAX_CONCURRENT` | Per-host cross-process cap for snapshot-heavy QEMU monitor ops (`savevm`/`loadvm`/`delvm`). Keeps large fleets such as `local:40 vmhost1:20` alive while only this many snapshot ops run at once on each VM host. Set to `0` to disable; lower it if host memory or VM reachability becomes unstable. | `40` |
| `GT_ROLLOUT_ASSERT_LOADVM_STATE0` | Assert that every captured post-`loadvm` State 0 screenshot matches one restored baseline, and that the live VM is back at that baseline before commit-dispatch. When enabled, it forces State0 capture even if `GT_ROLLOUT_SKIP_STATE0_VERIFY=1`, so the last-candidate restore runs inline instead of async. | `1` |
| `GT_ROLLOUT_STATE0_SETTLE` | Enable capture-until-stable for pre-action State 0 in cold and warm parallel candidate paths. `0` preserves the legacy single immediate capture. | `1` |
| `GT_ROLLOUT_ASYNC_LAST_LOADVM` | Overlap the **last candidate's** `loadvm`+`wait_for_vm_recovery` with the Judge LLM call in a background thread. `1`=on (default), `0`=sync (legacy). Applies only to the serial+cold path (no warm pool, no parallel rollout, `GT_ROLLOUT_SKIP_STATE0_VERIFY=1`, and `GT_ROLLOUT_ASSERT_LOADVM_STATE0=0`). The thread is spawned inside `rollout_single_action()` when `is_last=True` and joined in `select.py` right after the Judge call returns. `rollout_sub_timings` exposes `async_last_loadvm_bg_s` and `async_last_loadvm_wait_s`; when `wait_s < bg_s`, the overlap hid `(bg_s - wait_s)` of loadvm wall-clock behind the Judge LLM call. | `1`     |
| `GT_ROLLOUT_WARM_POOL`  | Enable warm VM pool (`1`=on). Keeps K VMs alive across steps. Auto-enabled for `--gt_rollout --parallel_rollout`. | `1` with `--parallel_rollout`, else `0` |
| `OSWORLD_QMP_VMSTATE_SHM` | Store the external QMP vmstate qcow2 on `/dev/shm` for parallel rollout savevm/loadvm. | `1` with `--parallel_rollout` |
| `OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE` | QMP block node used for external vmstate. | `osworld-vmstate` with `--parallel_rollout` |
| `GT_ROLLOUT_CONCURRENT_VMSTATE_LOAD` | Deprecated compatibility flag. Isolated candidate vmstate files load concurrently by default; this flag cannot make a shared external file valid. | unset |
| `GT_ROLLOUT_SERIAL_VMSTATE_LOAD` | Force serialized `loadvm` for debugging even when candidates have isolated vmstate copies. Shared external vmstate loads are refused, not serialized. | unset |
| `GT_ROLLOUT_VMSTATE_LOAD_STAGGER_S` | Legacy delay retained for compatibility. The isolated external-vmstate path does not use it. | `0.15` (code default) |
| `GT_ROLLOUT_VMSTATE_COPIES` | Required external-vmstate isolation mode. `per_candidate` copies the saved master vmstate once for each rollout VM so their QMP `snapshot-load` operations can overlap safely. | `per_candidate` with `--parallel_rollout` |
| `OSWORLD_QMP_VMSTATE_ROOT` | Root of the per-instance vmstate dirs (default `/dev/shm/osworld-qmp-vmstate`, tmpfs). Set it to the reflink XFS that `scripts/bash/mount_vmstate_xfs.sh SIZE` mounts on a sparse loop image in `/dev/shm` (`/dev/shm/osworld-qmp-vmstate-xfs`): the K per-candidate copies then share the master's blocks (3 copies of a 4.2G Lean vmstate: 0.13 s, 0 extra bytes; a copy's `snapshot-load` writes only its own CoW blocks; `rm` returns the pages to tmpfs at once). When set, the copies skip copy admission (only while `GT_ROLLOUT_VMSTATE_COPY_BASE` keeps them on the root; run_gta.sh refuses a `GT_ROLLOUT_VMSTATE_COPY_BASE` or `OSWORLD_QMP_VMSTATE_DIR` outside it), the preflight counts one master per worker at device capacity instead of K+1 copies and also checks the root's own free space (the image is smaller than `/dev/shm`; it caps the auto-fit worker count too), and the vmstate blockdev opens with `cache.direct=on` (`config.sh` at launch, warm-reload `blockdev-add` later: the XFS page cache would otherwise hold each copy's 4.2G separately on top of the tmpfs blocks). Measured on vmhost2 (2026-10-10), it cuts a Lean GT env from ~37G to ~24G. The image must be smaller than the `/dev/shm` share budgeted for vmstate: a tmpfs ENOSPC under it shuts the XFS down and fails every VM on it at once. `monitor/host_probe.py` still sums `st_blocks`, so it overcounts shared extents on this root. | unset |
| `GT_ROLLOUT_VMSTATE_COPY_BASE` | Optional scratch base for isolated vmstate copies. By default they are created beside the `/dev/shm` master as K parallel RAM copies. Each candidate's copy is deleted as soon as its `snapshot-load` returns with the vmstate blockdev detach verified (a failed load keeps it for the serialized retry/relaunch); the generation directory is removed at the end as a backstop. `cp --reflink=auto` helps only when master and destination are already on the same reflink-capable filesystem; moving the default tmpfs master to XFS is a cross-filesystem full copy and is not automatically faster. | unset |
| `GT_ROLLOUT_COPY_ADMISSION` | Host free-space admission before the K-way full copies on tmpfs: candidate vmstate copies (cold and warm) and warm-reload disk copies, which warm reload admits together with its vmstate copies in one reservation so workers cannot hold disk space while waiting for vmstate space. Cold-path disk overlays (thin `qemu-img -b` or reflink) are not admitted. On the VM host, under a `flock` ledger at `$GT_ROLLOUT_COPY_ADMISSION_DIR/osworld-copy-admission-<uid>/dev-<st_dev>/` (per user, so other users' in-flight copies are only seen once written), it waits until free bytes minus in-flight reservations cover `K x du(source)` plus headroom, records a reservation released when the copies finish (it expires after 4x the copy timeout + 60s if the worker dies), and copies without holding the lock. Waits only under pressure, so copies queue instead of failing with `No space left on device`. Raises (`TOOBIG`/`TIMEOUT`) only when the copies can never fit or the wait times out; a failed probe logs a warning and copies unadmitted. `0` disables. | `1` |
| `GT_ROLLOUT_COPY_ADMISSION_DIR` | Base directory of the admission ledger on the VM host (host-local, not shared storage). | `/tmp` |
| `GT_ROLLOUT_COPY_ADMISSION_HEADROOM_GB` | Free space admission leaves untouched on the destination filesystem for unreserved writers (overlays, master `snapshot-save`). | `4` |
| `GT_ROLLOUT_COPY_ADMISSION_TIMEOUT_S` | Maximum admission wait before the reload/rollout fails through its normal copy-failure path. | `900` |
| `GT_ROLLOUT_AUTO_STAGGER_SECONDS` | Auto worker-start stagger used only for `--gt_rollout` runs when no explicit `--stagger_start_seconds` is provided. Defaults to `0` so GT-rollout runs do not stagger workers unless this env var or `--stagger_start_seconds` is set explicitly. | `0` |
| `GT_ROLLOUT_AUTO_STAGGER` | Set to `0` to disable the GT-rollout-only auto worker-start stagger even when `GT_ROLLOUT_AUTO_STAGGER_SECONDS` is set. Explicit `--stagger_start_seconds` still wins. | `1` |
| `SINGULARITY_LOCAL_OVERLAY_BASE` | Where singularity VM overlays + storage live. Set to `/dev/shm/osworld-singularity` to put overlays on tmpfs (RAM-backed) instead of local disk. Eliminates the sda IO bottleneck that pegged gpu-node10 at 99% util with 20 parallel workers doing savevm/loadvm. **Applies to both local and remote VM hosts** (fixed 2026-04-11) — the same path is used on the remote box, so `/dev/shm` must exist and be writable there too (it's a standard Linux tmpfs; vmhost1 ships a 189 GB `/dev/shm`). Before the fix, remote-host launches silently hardcoded `/tmp`, keeping vmhost1 savevms pinned to its local xfs and driving 100+ s per-step savevm times. | `/tmp/osworld-singularity` |
| `SINGULARITY_ORPHAN_GRACE_SEC` | Minimum age (seconds) before a dead-PID instance dir is eligible for the startup orphan sweep. Prevents racing a brand-new instance whose process hasn't fully started. See §14.6. | `300` |
| `TASK_TIMEOUT_SECONDS`  | Per-task watchdog timer in `worker.py` for non-GT-rollout tasks. Its 15-minute buffer extends the 4-hour cooperative step-loop budget to 4h15m (15300s) for setup and evaluation. `--gt_rollout` skips this watchdog because closing the VM from the parent thread can race with active QMP snapshot work in the rollout thread. `task_wall_limit_seconds` defaults to **4h (14400s)**. | `15300` |
| `ENV_CLOSE_WATCHDOG_SEC` | Max time to wait for `env.close()` in the timeout / InstanceFailedError cleanup path. `env.close()` can hang on HTTP shutdown to an unreachable VM; capping lets the worker move on. If exceeded, qemu may leak until the slurm job ends. | `30` |
| `VM_TIMEOUT_SECONDS` | Legacy VM self-destruct timer. When > 0, schedules a detached `nohup sleep+kill` on the VM host at boot time. **Currently disabled (0)** because the timer is per-VM-boot (not per-task) and can kill a legitimately running task when workers reuse the VM across tasks. Keep at 0 unless you implement per-task cycling. | `0` |


---

## 7. How Judging Works After Rollout

The GT-Rollout judge uses evaluation criteria adapted from RWOM's listwise ranker but applied to **real screenshots**:

1. **Input**: Current screenshot + K next-state screenshots (interleaved with candidates) + optional RAG tutorial
2. **Evaluation criteria**: Feasibility, Correctness, Effectiveness, Matchness, No regression, Completion (adapted from RWOM ranker)
3. **Rules**: Infeasible tutorial handling, repeated action detection, last-step awareness, screenshot-as-ground-truth
4. **Output**: JSON `thought` (TASK_CHECK, LAST_EFFECT, CANDIDATE_CHECKS) then `ranking` (full permutation, `ranking[0]` executed); thought comes first so the ranking follows the checks, same contract as the R-WoM judge
5. **Fallback**: Invalid ranking is retried once, then raises; no candidate-0 parse fallback
6. **Client**: Uses `vllm_judge_client` if available, otherwise falls back to policy client
7. **Temperature**: 0.0 (greedy decoding), max_tokens=1024

**vs RWOM judge**:

- RWOM uses a full listwise ranker that outputs a JSON ranking with `failed_actions`, `candidate_evaluations`, `thought`, and `ranking` array
- GT-Rollout's judge shares the same evaluation criteria but outputs only the best candidate number — it has **real evidence** (screenshots) so it doesn't need the detailed reasoning chain
- Both use temperature=0.0 for deterministic selection

---

## 8. Results & Logging

Results are saved per-task in the standard format:

```
{result_dir}/{domain}/{example_id}/
├── result.txt              # 0.0 or 1.0
├── traj.jsonl              # One step per line with proposed_actions, select_decision
├── step_1.png              # Screenshots per step
├── step_2.png
├── final_state.png
├── evaluation_details.json
└── runtime.log
```

The `traj.jsonl` file contains per-step entries with:

- `proposed_actions`: All K candidate actions
- `select_decision`: Which candidate the judge picked and why
- `gt_rollouts_grounded`: Per-candidate grounded pyautogui action list, one entry per executed horizon step
- `gt_rollouts_actions`: Per-candidate policy action list, one entry per executed horizon step
- `gt_rollouts_thoughts`: Per-candidate rollout thoughts, starting with the candidate rationale and followed by horizon-policy thoughts
- `select_tokens`: Token usage for judge call
- Timing information for rollout and judge

---

## 9. Requirements & Constraints

1. **Singularity provider required**: GT-rollout needs QEMU monitor telnet access (only available via singularity provider)
2. **QEMU snapshot support**: The VM image must support savevm/loadvm (automatically handled by `ENABLE_SNAPSHOTS=1`)
3. **Candidate vmstate capacity**: The default `/dev/shm` path needs K real candidate copies per worker; `run_gta.sh` includes them in its RAM preflight.
4. **Optional reflink scratch**: Filesystem CoW helps only when source and destination are on the same reflink-enabled XFS/btrfs mount. A `/dev/shm` source and XFS copy base cross filesystems, so local-disk contention must be benchmarked before enabling it for worker fleets.
5. **Network ports**: Each rollout VM needs 2 ports (server + monitor). Without `--parallel_rollout`, only the main VM ports are needed

---

## 10. GT-Rollout Setup Flow (`gt_rollout_setup.py`)

The setup is a dedicated module called after `env.reset()`:

```
setup_gt_rollout_agent(agent, env)
├── _validate_provider(env)
│    └── Checks provider exists and has monitor_port
├── _setup_snapshot_manager(agent, env, provider, monitor_port)
│    ├── Determines ssh_host from provider._remote_vm_host
│    ├── Creates QEMUSnapshotManager(host="localhost", port=monitor_port, ssh_host=...)
│    ├── mgr.connect()
│    ├── agent.set_snapshot_manager(mgr)
│    ├── agent.set_controller(env.controller)
│    └── agent.set_server_url(http://{vm_ip}:{server_port})
├── if --parallel_rollout:
├── _resolve_storage_paths(provider)
│    └── Returns (storage_base, instance_base, overlay_dir)
├── _setup_parallel_rollout(agent, provider, monitor_port, ...)
│    ├── Gets SIF path from provider._sif_image_path
│    ├── Creates ParallelRolloutManager(...)
│    └── agent.set_parallel_rollout_manager(parallel_mgr)
└── _configure_balloon(agent, parallel_mgr)
     └── Reads GT_ROLLOUT_BALLOON_MB env var, sets on agent and parallel_mgr
```

Falls back to **serial mode** if storage paths are unavailable or SIF path is missing.

---

## 11. Architecture Comparison: GT-Rollout vs RWOM

```
GT-ROLLOUT:                          RWOM:
Policy LLM → K actions               Policy LLM → K actions
     │                                    │
     ▼                                    ▼
savevm (QEMU snapshot)               World Model LLM (per candidate)
     │                                    │
     ▼                                    ▼
For each action:                     For each action:
  execute on VM                        LLM imagines k future states
  screenshot (real)                    text: STATE 0 → ACTION → STATE 1 → ...
  loadvm (restore)                         │
     │                                     ▼
     ▼                               Listwise Ranker LLM
Judge LLM                              ranks all trajectories
  sees real screenshots                    │
  picks best                               ▼
     │                               Best candidate selected
     ▼
Best candidate selected
```

**When to use GT-Rollout**: When you want the highest accuracy judge decisions (real evidence, no hallucination risk). Trade-off: slower per step due to VM snapshot/restore cycles.

**When to use RWOM**: When you want faster inference without QEMU snapshot infrastructure. Trade-off: LLM imagination may hallucinate outcomes.

---

## 12. Optimizations

### Option 1: Chaining (Parallel Mode)

- After judge selects VM_best, async savevm on that VM's qcow2
- Reuse as backing for next step's overlays (skip full savevm)
- `is_chain_pending()` / `has_chained_source()` track state

### Option 2: Page Cache Pre-warming (Parallel Mode)

- Pre-warm OS page cache by reading overlay files in parallel before QEMU launch
- Speedup: ~4s loadvm (cached) vs ~14s (SSD cold)
- Controlled via `prewarm_page_cache` flag on ParallelRolloutManager

### Option 2b: Warm VM Pool (Parallel Mode, cross-task)

- `WarmVMPool` ([mm_agents/gta1/gt_rollout/parallel/warm_vm_pool.py](../mm_agents/gta1/gt_rollout/parallel/warm_vm_pool.py)) keeps K rollout QEMU processes alive **across steps and across tasks** on the same worker.
- After the judge picks a winner, `_register_warm_pool()` stores the live VMs on `ParallelRolloutManager._warm_pool` instead of killing them.
- On the next step, `warm_reload()` refreshes all warm VMs with the main VM's new savevm snapshot using **full disk copies + a QMP drive-mirror pivot** (2026-07-13 redesign, see note below):
  1. Pause main VM
  2. Create K **full sparse copies** of main.qcow2 (`cp --reflink=auto --sparse=always`, parallel) — same contract as the cold-launch candidate disks: each copy carries the main disk's internal snapshot table, which QMP `snapshot-load` requires on every writable qcow2 device it auto-targets
  3. Resume main VM
  4. Per warm VM (parallel): QMP `drive-mirror` (`sync=none`, `mode=existing`, device `ide0-hd0`) + `block-job-complete` pivots the stopped VM onto its fresh copy in <0.1s, then the usual external-vmstate `snapshot-load` (or HMP `loadvm` when no external vmstate device is configured) + `cont`
  5. Verify the active disk via `info block ide0-hd0` (fail closed), then wait for guest recovery (`_wait_for_guest_recovery` in `warm_probes.py`, 30s timeout). A VM passes when the guest X check succeeds after either (a) `GT_ROLLOUT_RECOVERY_STABLE_SCREENSHOTS` (3) near-identical usable frames spanning ≥ `GT_ROLLOUT_RECOVERY_STABLE_SECONDS` (1s), or (b) `GT_ROLLOUT_RECOVERY_DYNAMIC_ACCEPT_S` (5s) of continuously usable frames that never settle. Path (b) exists for playing video / animated pages (VLC tasks restore mid-playback on every loadvm): before it, those steps always timed out at 30s and fell back to cold launch (~46s lost per step, ~1.6% of warm reloads in Sep 2026 runs, almost all VLC). A missing/unusable frame resets both paths, so a dead display still fails; the window is floored at 1s; set the env var high to disable (b). Known ceiling: a display still transitioning after 5s is accepted too (same as cold launch); per-candidate State0 adaptive settle still runs afterwards.
- **Why drive-mirror instead of HMP `change` (2026-07-13)**: `change ide0-hd0 <disk>` has NEVER worked on this stack — QEMU 9.1 rejects medium changes on non-removable ide-hd with `Error: Device 'ide0-hd0' is not removable`. The old `_hmp_commands` did not inspect HMP responses, so the error was silently swallowed for months: warm candidates kept their registration-time disk while loading current-step RAM (a standing disk/RAM mismatch — prime suspect for the VS Code renderer crash / EROFS / black-screen mismatch taxonomy). The fail-closed HMP validation added in the warm-host refactor surfaced the error. `drive-mirror sync=none` on a stopped VM is ready immediately and `block-job-complete` pivots the block layer onto the prepared copy without touching the device topology that vmstate load expects.
- **Why full copies instead of thin `-b` overlays**: QMP `snapshot-load` auto-targets every writable qcow2 device and needs the named internal snapshot present in each; a thin overlay has an empty snapshot table (backing-file snapshots are not visible through it). The full copy also reverts the disk to the exact savevm state, closing the savevm→pause drift window.
- **Why not FICLONE**: FICLONE replaces the disk file contents under a running QEMU process, leaving QEMU's cached L1/L2/refcount tables stale. `loadvm` then reads corrupted metadata → I/O error. The mirror pivot makes QEMU open the new qcow2 fresh, so metadata is clean.
- Shutdown only on worker teardown or K (n_proposed_actions) mismatch.
- Enabled via `warm_pool_enabled=True` on ParallelRolloutManager; `defer_cleanup` in the per-step rollout path gates whether VMs are killed or handed to the pool.

**Benchmark results (2026-04-10, K=3, chrome task, 18 steps)**:

| Approach | Avg/step | Warm reload | Notes |
|----------|----------|-------------|-------|
| Serial chain | 33.6s | N/A | Simplest, rock solid |
| Parallel + warm overlay | ~35s | 5.2s | 0.5s recovery, all hashes match |
| Parallel + warm FICLONE (old) | 59.9s | 30s+ | Broken — stale QEMU cache |
| Cold parallel | ~45s | N/A | Works but slow |

For K=3, serial and parallel+warm are nearly tied (savevm dominates). Parallel+warm pulls ahead at K≥5.

> **Note:** the 2026-04-10 table above used the **HMP backing-chain loadvm** path (`change ide0-hd0` + `loadvm` reading vmstate from each candidate overlay), which is naturally concurrent across warm VMs. It does **not** establish that multiple QEMUs can safely run QMP `snapshot-load` against one shared external vmstate qcow2.
>
> **Correction (2026-07-13):** `change ide0-hd0` was later proven to have never succeeded (non-removable device; QEMU error silently swallowed by the pre-validation `_hmp_commands`). The historical warm timings above therefore measured loads against **stale registration-time disks**, not freshly swapped ones. Current swap mechanism: QMP `drive-mirror sync=none` + `block-job-complete` pivot onto full main-disk copies.

**Benchmark results (2026-06-30, K=3, chrome task, gpub-1, 4 steps, RAM 5G, `/dev/shm` overlays, no balloon)** — external-vmstate path, steady-state warm step (steps 2–4):

| Approach | Avg/step (4) | Steady-state warm step | phase4 loadvm | warm reload |
|----------|--------------|------------------------|---------------|-------------|
| Serial chain | 30.8s | 31.2s | ~15s (3× serial) | N/A |
| Warm + serialized shared external vmstate (**unsafe; disabled**) | 36.1s | 36.7s | 14.0–14.9s | 21–25s |
| Warm + shared concurrent external vmstate (**unsafe; disabled**) | 27.4s | 26.1s | 6.6–6.9s | 13–18s |

Both shared-file rows are retained only as historical performance data. A live df67 production repro first showed silent wrong-application and renderer-crash states with overlapping loads. A serialized follow-up then restored candidate 2 correctly, but later loads from that same file changed it into an `EXT4-fs` journal-aborted console. Qcow2 snapshot loading switches active metadata, so command serialization does not isolate already-restored candidates.

The second historical benchmark showed the same speed/safety tradeoff:

| Approach | Avg/step (4) | phase4 loadvm |
|----------|--------------|---------------|
| Serial chain | 35.2s | — |
| Warm + serialized shared external vmstate (**unsafe; disabled**) | 26.5s | 14.7–16.3s |
| Warm + shared concurrent external vmstate (**unsafe; disabled**) | 16.5s | 5.5–5.8s |

The safe default creates one vmstate copy per rollout candidate and loads those copies concurrently. `run_gta.sh` charges the master plus K copies before launch, and the runtime fails closed if any external-vmstate rollout lacks a concrete candidate path.

```bash
export OSWORLD_QMP_VMSTATE_SHM=1
export OSWORLD_QMP_SNAPSHOT_VMSTATE_DEVICE=osworld-vmstate
export SINGULARITY_LOCAL_OVERLAY_BASE=/dev/shm/osworld-singularity
export GT_ROLLOUT_VMSTATE_COPIES=per_candidate
# isolated candidate vmstate loads run concurrently
```

The /dev/shm config is **required** for `--parallel_rollout`: `run_gta.sh`'s memory preflight accounts for overlays and **K+1 vmstate files per worker** (one saved master plus K isolated candidate copies). Warm-pool copies use a calibrated 2.0 GiB physical reservation per effective VM while retaining their full `RAM_SIZE + 1 GiB` qcow2 device capacity. This is a time-averaged budget: on tmpfs each copy actually allocates about the guest RAM size (~4.8 GiB for `-m 5G` on himeji), so the peak is held under the /dev/shm cap at runtime by `GT_ROLLOUT_COPY_ADMISSION` (for this user's admitted copies) and shortened by early per-candidate deletion, not by the preflight. Size `num_envs` for CPU as well: with `-smp 2`, K=3 and 72 cores, about 16 workers (64 QEMUs) is the ceiling on vmhost2; non-warm paths keep the full-capacity reservation. `OSWORLD_QMP_VMSTATE_PREFLIGHT_SIZE` remains an explicit override. Plain `--parallel_rollout` also uses 512 MB/VM default overhead, overridable with `OSWORLD_PARALLEL_ROLLOUT_PROVIDER_VM_OVERHEAD_MB`, and fails the launch when the copies do not fit. The headroom probe uses the Slurm cgroup cap when present, with reclaimable page cache (`inactive_file` + `slab_reclaimable` from `memory.stat`) subtracted from `memory.current`; on uncapped shared hosts it uses `/proc/meminfo` MemAvailable. Parallel workers are pinned to their requested `--providers` entry, so expanded candidate-QEMU `pool_max` capacity cannot move base workers from a remote entry onto the higher-priority local host. Each base VM is admitted with weight `1 + n_proposed_actions` against the provider and host VM caps (`OSWORLD_VM_WEIGHT`, see `docs/pipeline_architecture.md`), so a parallel run only starts envs whose candidates also fit. Reduce the local env count rather than falling back to disk. The deprecated `--parallel_rollout_max_ram` compatibility path keeps the conservative 1536 MB/VM overhead default unless `OSWORLD_PROVIDER_VM_OVERHEAD_MB` overrides it. `--resume` deliberately does not restore these transport args from the prior run's `args.json`; they re-resolve from the YAML each launch.

### Host capacity reservation (one GT-rollout launcher per VM host)

Before the memory preflight, `run_gta.sh` takes an exclusive `flock` on
`tmp/gta-host-capacity-locks/<host>.lock` (`local` resolves to `local-<hostname>`)
and holds it through VM cleanup, so two launchers cannot both admit capacity on
the same VM host. A blocked launcher prints the holder line stored in the lock
file (`launcher=<host> pid=<pid> target=<host> acquired_utc=...`) and waits;
`GT_ROLLOUT_HOST_CAPACITY_WAIT_SEC` bounds that wait (`0` = wait forever).

The vLLM readiness waits (`_wait_for_vllm`, `_wait_for_vllm_chat_completion`,
`_wait_for_vllm_multimodal_chat_completion`) abort the run once
`VLLM_WAIT_ABORT_SEC` elapses — default `max(6 × max_wait, 3600)`s, `0` restores
the old wait-forever behavior. Without this ceiling, a remote batch process whose
slurm job was cancelled (its vLLM dies with the job) spins on the readiness probe
forever while holding the host reservation, blocking every later run on that host.

With `GTA1_VLLM_WAIT_IN_WORKERS=1` these
waits return at once: VMs boot while the servers load, and each worker waits for
them after booting its first VM: up to `GTA1_VLLM_WORKER_WAIT_SEC` (default
600) for a server that does not answer `/models`, up to
`GTA1_VLLM_PREFLIGHT_CHAT_WAIT` (default 1800) for one that answers but is busy.
The launcher sets the flag only when every server's weights (and on amd the
AITER GEMM module) are already cached; otherwise it waits for the servers before
booting VMs.
See "Worker Lifecycle" in `docs/pipeline_architecture.md`.

Another warm-reload bottleneck was **phase2 "create K overlays" (4–8s, high variance)**: it issued `3+K` serial `_run_on_host` ssh calls (`rm`, `mkdir`, `qemu-img info`, K× `qemu-img create`) that don't reliably get the ControlMaster fast path under the pool's concurrent ssh-channel load (per-VM QMP tunnels open during the same window). **Fixed (2026-06-30):** `_reload_parallel` batched `rm`+`mkdir`+the K `qemu-img create`s into one remote command and cached the main-disk virtual size, so steady-state phase2 was a single round-trip (phase2 **4–8s → 0.7s**). **Superseded (2026-07-13):** phase2 now makes K full sparse copies of main.qcow2 in parallel (correctness fix — see Option 2b); copy cost matches the cold path's per-candidate disk copies.

### Option 3: Async Savevm (`GT_ROLLOUT_ASYNC_SAVEVM=1`, default on)

`savevm` runs in a background thread started at the top of `predict()`, overlapping
with the policy LLM call. The thread is joined inside `ensure_snapshot_ready()`
before rollout starts. When savevm finishes before the policy LLM returns, the
entire savevm cost is hidden; when it's slower, the main thread waits only the
remainder.

The earlier incarnation of this optimization had an HMP monitor race (`savevm` +
`info balloon` on the same telnet socket interleaved bytes). The current implementation
resolves the contention by routing `info balloon` through the snapshot manager's lock
and sequencing balloon inflation before the background savevm thread starts.

Disable with `GT_ROLLOUT_ASYNC_SAVEVM=0` to fall back to sync savevm inside
`ensure_snapshot_ready()`. Sub-timings: `savevm_s` (main-thread wait) +
`async_savevm_bg_s` (background duration) in `rollout_sub_timings`.

### Option 4: Async Last Loadvm (`GT_ROLLOUT_ASYNC_LAST_LOADVM=1`, default on)

After the last serial candidate's screenshot is captured, `loadvm` + `wait_for_vm_recovery`
run in a background thread while the judge LLM call runs on the main thread. The thread
is joined inside `select.py` after the judge returns. When the judge takes longer than
the restore, the entire last-loadvm cost is hidden.

Applies only to the serial + cold path (`K <= 5`, no warm pool, no parallel rollout,
`GT_ROLLOUT_SKIP_STATE0_VERIFY=1` and `GT_ROLLOUT_ASSERT_LOADVM_STATE0=0`).
Sub-timings: `async_last_loadvm_bg_s` and
`async_last_loadvm_wait_s` in `rollout_sub_timings`.

Disable with `GT_ROLLOUT_ASYNC_LAST_LOADVM=0`.

### Balloon Memory Optimization

- Inflates QEMU virtio-balloon before savevm to skip free guest pages
- Auto-detect (`-1`): queries guest `free -m`, target = `max(1500, used + 512)`
- Fixed (`>0`): use specified MB target
- Disabled (`0`): no balloon inflation
- Configured via `GT_ROLLOUT_BALLOON_MB` env var

---

## 13. Key Constants & Defaults


| Constant                           | Value                   | Location                                          |
| ---------------------------------- | ----------------------- | ------------------------------------------------- |
| `_snapshot_name`                   | `"gt_rollout_state"`    | `mm_agents/gta1/gta1_agent_gt_rollout.py`         |
| `_balloon_target_mb`               | `0` (disabled)          | `mm_agents/gta1/gta1_agent_gt_rollout.py`         |
| `_rollout_depth`                   | `1` (default one-step rollout; `>1` extends each candidate with real VM horizon steps) | `mm_agents/gta1/gta1_agent_gt_rollout.py`         |
| Parallel threshold                 | `--parallel_rollout` and `K > 1` | `mm_agents/gta1/gt_rollout/select.py`, `mm_agents/gta1/gt_rollout/all_candidates.py` |
| VM recovery max_attempts           | `8` (0.5s each ≈ 20s, + loadvm retry if first fails) | `mm_agents/gta1/gt_rollout/snapshot.py` |
| UI settle (serial)                 | `adaptive_settle()` (1–5s, fallback `GT_FIXED_SETTLE_S=2.0s`) | `desktop_env/controllers/settle.py`, `mm_agents/gta1/gt_rollout/single_action.py` |
| UI settle (parallel / warm pool)   | `5.0s` fixed sleep      | `mm_agents/gta1/gt_rollout/parallel/rollout.py`, `mm_agents/gta1/gt_rollout/parallel/warm_vm_pool.py` |
| Judge temperature                  | `0.0`                   | `mm_agents/gta1/gt_rollout/judge.py`              |
| Judge max_tokens                   | `512`                   | `mm_agents/gta1/gt_rollout/judge.py`              |
| savevm/loadvm timeout              | `60s`                   | `scripts/python/qemu/hmp.py`                      |
| `NUM_PROPOSED_ACTIONS` (default K) | `3`                     | `mm_agents/gta1/gta1_agent.py`                    |


---

## 14. Infrastructure Hardening (2026-04-11)

Run `run_20260410@224926_gpu-node10` hit a cascade failure: 118 task timeouts,
peak `active_vms=84/60` on gpu-node10, widespread HTTP hangs. Root-cause analysis
exposed three independent bugs that compounded each other. All fixed in the
same session.

### 14.1 Root cause — local disk saturation (the real story)

**Symptom:** host diag at step 1 of every task reported
`util_hot=[{'dev': 'sda', 'util_pct': 99.9}]`. Guest Python HTTP servers
started returning 150s read timeouts from step ~12 onwards. Chrome → tinyproxy
calls stalled. QEMU HMP monitor probe timed out *every step*. Judge rationales
like *"all three candidates result in identical screenshots"* showed that
pyautogui actions weren't landing in the 5s UI-settle window.

**Cause:** `SINGULARITY_LOCAL_OVERLAY_BASE` defaults to `/tmp/osworld-singularity`,
which lives on gpu-node10's local XFS disk (`/dev/sda1`). With 20 parallel
GT-rollout workers each doing savevm + 3 loadvms per step, sda hit 99% util
within the first minute. Guest I/O (screenshots, logs, pyautogui event dispatch)
was serialized behind disk queue → everything stalled.

**Fix:** point overlays at tmpfs:

```bash
# .env
SINGULARITY_LOCAL_OVERLAY_BASE=/dev/shm/osworld-singularity
```

`/dev/shm` on gpu-node10 is a 504 GB tmpfs. VM overlays + savevm/loadvm become
memcpy-speed. Expected before/after timing on the per-step savevm:

| Overlay location | `savevm gt_rollout_state` elapsed |
| --- | ---: |
| NFS | 60–120s+ |
| Contended local HDD (old run) | 15–60s |
| Fast local SSD | 3–10s |
| **tmpfs `/dev/shm`** | **0.5–1.5s** |

tmpfs is accounted against the node's `MemTotal`, not any slurm cgroup. Budget
check: 15 VMs × ~6 GB overlay peak ≈ 90 GB; 504 GB total is 5.6× headroom.
Watch with `du -sh /dev/shm/osworld-singularity/`.

### 14.2 Zombie qemu leak on task timeout

**Symptom:** 118 tasks hit `TASK_TIMEOUT_SECONDS=3600`. Each one logged
`Abandoning VM`. `active_vms` climbed monotonically from 20 → 84 over 10 hours
because no process killed the orphan qemu.

**Cause:** the timeout path in `scripts/python/gta1/worker.py` just did
`return None` — it never called `env.close()` or `stop_emulator`. The worker
spawned a fresh VM for the next task on top of the abandoned one. The
`VM_TIMEOUT_SECONDS` self-destruct safety net was (and is) disabled because
its timer is per-VM-boot, not per-task, so it would kill live tasks when
VMs are reused.

**Fix for non-GT-rollout tasks:** watchdog `env.close()` in `worker.py:_run_task`.
Runs close in its own daemon thread with a 30s cap so close itself can't hang
the worker:

```python
if t.is_alive():
    logger.warning("... Abandoning VM.")
    _close_watchdog(env, logger, f"{domain}/{example_id} (timeout)")
    if env in active_environments:
        active_environments.remove(env)
    return None
```

`--gt_rollout` bypasses this parent-thread task watchdog because the rollout
thread can still hold QMP snapshot state when the parent observes the timeout.
Closing the VM underneath that thread turns the timeout into misleading
`QMP monitor is not connected` / `snapshot-load` / `snapshot-save` errors.

Also applied to the `InstanceFailedError` path, which previously bare-called
`env.close()` and could hang the worker when the VM was unreachable.

### 14.3 Cascading failure mechanism

The two bugs above are independent but amplified each other:

1. 20 workers on disk-saturated gpu-node10 → tasks start hanging on guest HTTP
   around step 12 (§14.1).
2. After 1h wall time, task thread watchdog trips → worker abandons env
   *without* killing qemu (§14.2).
3. Worker spawns a fresh VM *on top of* the abandoned one → host load + disk
   contention climb further.
4. More guests hang → more timeouts → more zombies. Positive feedback until
   run cap at 12h.

Fixing either bug alone prevents the cascade. Fixing both restores linear
scaling.

### 14.4 Observability additions

Logging additions so the next occurrence of *any* of the above shows up
immediately in the run log:

| Log site | What it emits | Purpose |
| --- | --- | --- |
| `cli_args.py` preflight | `[preflight] singularity/local: N qemu running (requested=15, cap=60)` at startup; with `--parallel_rollout`, logs `requested=N workers, required_vms=N*(num_actions+1)`. `WARNING: local has N qemu owned by $USER` if N > 0 | Catches stale qemu / concurrent sessions before the new run inherits contention. |
| `lib_run_single._probe_vm_count` | `VM count before step N: host=X active_vms=K/cap` at the top of each step; `WARNING: VM count over cap` if K > cap | Real-time view of zombie accumulation. In a healthy run K should stay ≈ num_workers. |
| `desktop_env.controllers.python.log_step_diagnostics` | `HOST DISK SATURATED before trajectory 0, step N: sda=99.7%` when any device ≥ 90% util | Immediate alert on disk bottleneck. Silent in tmpfs-backed runs. |
| `desktop_env.desktop_env._save_state` | `Saved init snapshot 'init_state' in 4.37s for fast loadvm resets` | Direct measurement of init-phase savevm speed — tmpfs should drop this to ~1s. |
| `mm_agents.gta1.gt_rollout.snapshot.ensure_snapshot_ready` | `GT-Rollout: savevm gt_rollout_state completed in 3.42s` per step | Direct measurement of the per-step savevm that dominates rollout wall time. |
| `worker._close_watchdog` | `env.close() succeeded/errored/hung >30s for ...` | Confirms timeout-path cleanup actually killed qemu (or flags leaks). |

### 14.5 Tunable limits after the fix

With tmpfs overlays + watchdog close in place, the immediate bottlenecks are
now CPU (60 cores on gpu-node10) and QEMU monitor slot contention, not disk.
Safe worker counts per host:

| Host | Cores | Suggested `local:`/`vmhost1:` | Headroom notes |
| --- | ---: | ---: | --- |
| gpu-node10 | 60 | **local:15–20** | load1 stays ≤ 50. Stepping to 25 requires watching monitor pool queue depth. 30 borderline on CPU, hits vLLM `max_num_seqs=50` policy cap. |
| vmhost1 | 20 | **vmhost1:12–14** | 14-worker warm rollout reached 56 QEMUs and 330.6/350 GiB cgroup usage; 14 is a measured ceiling, not comfortable headroom. |

`local:30` is feasible on RAM (~460 GB of 1008 GB node) but borderline on CPU
and will likely serialize on the savevm/loadvm monitor pool. Measure at 20
and 25 first before jumping.

### 14.6 Orphan overlay sweep on startup

**Symptom:** `/dev/shm` fills to 100% (e.g. 504 GB / 504 GB). New VMs fail
with `ENOSPC`. Inspection shows many `instance-*` dirs under
`/dev/shm/osworld-singularity/overlays/` and `storage/` whose owning PIDs
are dead — zero live `qemu-system-x86_64`, zero active overlay mounts.

**Cause:** when a worker is OOM-killed, SIGKILL'd by Slurm, or crashes
before reaching `env.close()`, the overlay/storage dirs are never cleaned
up. The watchdog `env.close()` (§14.2) handles task-level timeouts but
cannot survive a hard process kill (SIGKILL bypasses Python `finally`
blocks and signal handlers).

**Fix:** `SingularityProvider.start_emulator()` now runs a one-time orphan
sweep before allocating resources for the new VM. The sweep:

1. Lists `instance-{ts}-{pid}` dirs under `overlays/`, `storage/`,
   and the overrides root.
2. Skips dirs younger than `SINGULARITY_ORPHAN_GRACE_SEC` (default 300s /
   5 min) to avoid racing newly created instances.
3. Checks if the owning PID is still alive (`os.kill(pid, 0)`).
4. Removes dirs whose PID is dead — these are guaranteed orphans.
5. For remote VM hosts (`SINGULARITY_SSH_VM_HOST`), does the same via SSH
   on the remote base directory.

The sweep runs once per overlay-base per process (class-level dedup), so
a 20-worker run triggers at most 20 sweeps total (one per worker's first
`start_emulator()` call). Only the first worker to run will find orphans;
the rest see a clean directory.

Logs to watch:

| Log message | Meaning |
| --- | --- |
| `Orphan sweep: removed /dev/shm/.../instance-1712851200-12345 (dead PID 12345, age 3600s)` | One orphaned dir reclaimed |
| `Startup orphan sweep: removed 111 orphaned dir(s) under /dev/shm/osworld-singularity` | Summary of total dirs reclaimed |
| `Orphan sweep (remote vmhost1): removed ...` | Remote-host orphan reclaimed |

**Manual emergency cleanup** (when you can't wait for the next run):

```bash
# Verify nothing is alive first
pgrep -c qemu-system-x86_64  # should be 0
mount | grep osworld          # should be empty

# Then remove
rm -rf /dev/shm/osworld-singularity/overlays/instance-*
rm -rf /dev/shm/osworld-singularity/storage/instance-*
```

| Env var | Effect | Default |
| --- | --- | --- |
| `SINGULARITY_ORPHAN_GRACE_SEC` | Minimum age (seconds) before an instance dir is considered for orphan removal. Prevents racing newly-created instances. | `300` |

### 14.7 VM recovery after loadvm (NIC reset + retry)

After `loadvm`, the guest's Flask HTTP server occasionally freezes — the QEMU
snapshot restores cleanly but the guest TCP stack has stale connections that
block new HTTP requests (`fw2` count spikes to 30+ in host diagnostics). This
is a stochastic failure (happens ~1 in 40+ loadvms).

**Recovery sequence** (in `wait_for_vm_recovery()`):

1. Poll `/screenshot` up to 8 times (~20s)
2. If unresponsive: **NIC reset** — `set_link net0 off` / `set_link net0 on` via
   the QEMU monitor (clears stale TCP state in the guest kernel), then poll again
3. If still unresponsive: **retry loadvm** + NIC reset + poll again
4. If still dead: raise `InstanceFailedError` immediately (fail-fast)

Before this fix, a frozen VM wasted ~5 min on cascading timeouts (command
execution retries, screenshot retries, xdotool retries) before eventually
crashing. Now it either recovers in ~40s or fails immediately.

### 14.8 HMP probe routed through snapshot manager

The per-step QEMU HMP diagnostic probe (`info status`) previously opened its
own telnet connection to the QEMU monitor port. During GT-rollout,
`QEMUSnapshotManager` already holds the single-client telnet connection, so the
probe always timed out — producing misleading "QEMU HMP probe failed: timed
out" log lines on every step even when the VM was perfectly healthy.

**Fix:** [scripts/python/gta1/gt_rollout_setup.py](../scripts/python/gta1/gt_rollout_setup.py)
now wires the snapshot manager into the controller
(`controller._qemu_snapshot_mgr = mgr`). The HMP probe routes through the
manager's existing connection via `mgr.info_status()`, avoiding port
contention. Falls back to one-shot telnet for non-GT-rollout runs.

### 14.9 Deprecated / do-not-use

- **`VM_TIMEOUT_SECONDS` > 0** without per-task cycling — the timer fires
  mid-task when workers reuse the VM across successive tasks (§14.2). Leave
  at 0. The watchdog `env.close()` is the primary cleanup path now.
- **Default `/tmp/osworld-singularity` on gpu-node10** — always override to
  tmpfs for GT-rollout runs. Non-rollout runs can still use /tmp since they
  don't do per-step savevm/loadvm.
