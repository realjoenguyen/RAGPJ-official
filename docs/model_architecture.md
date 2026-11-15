# Prompt Architecture (updated 2026-07-12)

## Served 8B policy weights

Since 2026-09-30 the Qwen3-VL-8B policy is served as
`Qwen/Qwen3-VL-8B-Instruct-FP8` (block-128 FP8, `scripts/bash/qwen3/GTA1_server_policy_qwen_8b.sh`),
so results land in `Qwen3-VL-8B-Instruct-FP8_UI-Venus-1.5-8B/`. Earlier 8B cells
used BF16 `Qwen/Qwen3-VL-8B-Instruct` (`Qwen3-VL-8B-Instruct_UI-Venus-1.5-8B/`).
Do not mix the two in one table. To serve BF16 again, set
`QWEN8B_POLICY_MODEL_REPO=Qwen/Qwen3-VL-8B-Instruct` and the matching
`*_POLICY_EXPECTED_MODEL` / `--model` names. Prompts and history settings are
the same for both.

## History context per component

**Policy** receives full history via `build_history_content()`:

- All prior steps retain actions
- Most recent `num_recent_thoughts` steps retain thoughts (default `5`; `-1` keeps all; `0` keeps none)
- Recent `max_image_history_length` steps retain screenshots independently (default `5`, folded 4 at a time; see `--history_fold_size`)
- Current step: screenshot only

**Judge / R-WoM Judge / WebDreamer value** get the same history as the policy
(`build_history_content()`); each splits off the builder's own instruction and
`# HISTORY` headers with `judge_messages._split_judge_context_parts` (the
P+J judge appends the current screenshot right after the history; R-WoM and
WebDreamer put it under its own heading). `--judge_full_history` is ignored
(kept so old `args.json` files parse).

**History length cap (all components).** `build_step_history_parts()` keeps
only the newest steps whose thought + action text fits
`MAX_HISTORY_TEXT_CHARS` (default `40000`, env
`OSWORLD_MAX_HISTORY_TEXT_CHARS`). Older steps are replaced by one line
`[Steps 1-N omitted: history too long.]`. Steps inside the screenshot window
are never dropped. Measured ~2.7 chars/token on code-heavy LibreOffice Calc
history, so the cap keeps the policy prompt near 17K tokens, under the
30000-token vLLM context minus the 4096-token output reserve. Before the cap,
long `import uno` code actions pushed a few Calc tasks past the context and
ended them as `ERROR`.

### Policy/judge prompt layout (single-call-K policy + GTA-1 judge)

The policy and the judge send the same user prompt up to the end of the
current screenshot, and step t's prompt is a prefix of step t+1's between
history folds, so each role reuses its own previous step's prefix-cache KV.
Their system messages differ after the one-line intro, so the judge does not
reuse the policy's KV.

- System message: `SHARED_SYSTEM_PROMPT` (intro + action space), then one
  role's text, built by `prompt_with_answer.shared_system_prompt(allow_answer,
  role_text)`.
  - Policy: full `AGENT_CLASS`, then the filled policy role text
    (`POLICY_K_ROLE*`, tutorial/adaptive variant, starts `# ROLE: POLICY`).
    The system text never changes within a task: on the final step (fixed K)
    the policy keeps `POLICY_K_ROLE*` and gets `POLICY_FINAL_STEP_NOTE`
    (`# FINAL STEP`: return 1-2 terminal-only candidates instead of exactly K)
    after its `# YOUR ROLE` selector.
  - Step budget: "step N of maximum M" uses the task's own budget. The step
    loop calls `GTA1Agent.set_task_step_budget(max_steps, ...)` per task, so
    ScienceBoard shows its JSON `steps` (often 5), not `--max_steps`.
  - Scored last step (ScienceBoard only, `final_step_terminal_only=False`):
    the evaluator scores the final screen state, so the last step takes a
    normal action. There is no `# FINAL STEP` note and no terminal-only
    validation. Instead, the policy (K and vanilla) and the judge
    (`Judge.select`) get `SCORED_LAST_STEP_NOTE` (`# LAST STEP`, in
    `prompt_gta1_judge_common.py`) at the end of the user message. The note
    overrides the static done/fail-only last-step rules. The same note goes
    to the GT judge, the GT horizon policy footer, and the R-WoM judge.
    GT-rollout still rolls out on that step, with depth capped at the steps
    left including it.
  - Judge: compact `AGENT_METHODS_LIST` (`prompt_with_answer.compact_action_space`),
    then `JUDGE_ROLE_PROMPT` (`# ROLE: JUDGE`). Neither model sees the other
    role's rules.
- User message: `# TUTORIAL`, `# TASK INSTRUCTION`, `# HISTORY` (same history
  builder for both roles), with the current step rendered last inside the
  history as `Step t:\nScreenshot:\n<img>`. There is no `# CURRENT SCREENSHOT`
  header. Each history step with a screenshot renders as
  `Step N:\nScreenshot:\n<img>Thought:\n...\nAction:\n...`, so the current
  step's text and image stay cached when it moves into history.
- Tail: `# YOUR ROLE` selector (`POLICY_ROLE_SELECTOR` /
  `JUDGE_ROLE_SELECTOR`), then the policy step counter, or the judge's
  `# CANDIDATE ACTIONS`, `# STEP`, `# THOUGHT FORMAT` and `# OUTPUT FORMAT`.
- `--history_fold_size F` (default `4` from `configs/hyperparams_mode_defaults.yaml`;
  `0` = sliding window): the screenshot
  window drops the oldest steps `F` at a time instead of one per step, thoughts
  fold with screenshots (a text-only history, the R-WoM rollout, keeps thoughts
  for the same window steps; before 2026-10-04 it got none), and the `MAX_HISTORY_TEXT_CHARS` trim moves in
  multiples of `F`. With the defaults (`--max_image_history_length 5 --history_fold_size 4`)
  the prompt holds up to 6 images (5 history + current) and the prefix breaks
  only at steps 7, 11, 15, ... All actions stay.

History: from 2026-10-02 to 2026-10-03, `--split_role_prompts False` put both
role texts in one system message identical for both roles, so one vLLM server
reused the policy's KV for the judge (rows up to "final-step note" below). On
2026-10-03 the judge switched to the compact `AGENT_METHODS_LIST` (judge system
prompt 8835 to 6947 chars without `agent.answer`), which left only the intro
line shared, so the shared mode was removed. `--split_role_prompts` is still
accepted but ignored. With separate role texts the judge computes each step's
new history content (last thought/action + new screenshot) itself, about 1.4K
fresh tokens per step instead of about 0.38K (per step, policy + judge: about
3.8K vs 2.3K fresh tokens). The table was measured before the compact judge
action space.

Measured prefix-cache hit rate (Qwen3-VL-8B, one vLLM server, synthetic 30-step
trajectories, 3 tasks, one with a tutorial, K=3):

| Prompt layout | Policy | Judge | Overall | Fresh tokens/request |
|---|---|---|---|---|
| Before (separate judge system prompt, history 2) | 37.3% | 39.6% | 38.5% | 3437 |
| Shared system, roles after current screenshot, history 2 | 19.6% | 71.5% | 46.5% | 3017 |
| Same + history 5, fold 4 | 48.5% | 76.5% | 62.9% | 2554 |
| Both roles in system, screenshot-first history, history 2 | 50.0% | 94.6% | 72.6% | 1882 |
| Same + history 5, fold 4 | 75.6% | 95.4% | 85.6% | 1166 |
| Same + full `AGENT_CLASS` action space | 76.8% | 95.6% | 86.3% | 1168 |
| Same + final-step note in user tail, not adaptive system text (`--split_role_prompts False`) | 79.5% | 95.6% | 87.6% | 1052 |
| `--split_role_prompts`, separate policy and judge servers, history 5, fold 4 | 73.3% | 75.3% | 74.3% | 1884 |
| `--split_role_prompts`, one server for both, history 5, fold 4, final-step note | 76.2% | 75.5% | 75.8% | 1778 |

Rendered example: `docs/prompt_example.txt`.

Data-parallel policy servers keep one prefix cache per replica, and vLLM routes requests by load,
not prefix. So each worker pins to one replica: the policy client sends
`X-data-parallel-rank: (ppid + worker index) % GTA1_POLICY_DP_SIZE`, and the
launcher exports `GTA1_POLICY_DP_SIZE` = replica count (`--policy_gpus`, halved
for the 32B on nvidia with an even GPU count, where each replica is 2 GPUs with tensor parallel 2). The judge (and R-WoM /
WebDreamer scoring) reuses the policy client, so it lands on the same replica.
With `--judge_gpus N` the judge gets its own data-parallel server (tunnelled to
a free local `--judge_port`) and pins the same way with `GTA1_JUDGE_DP_SIZE` (its replica count, same rule).
Batches on every VM host share one Slurm job that serves policy, judge and grounding on GPUs of
their own, so workers of both hosts spread over the same replicas (the ppid offset differs per run). Grounding
gets no header. Unset or 1 sends no header (single-replica servers on node-w-1,
nodex, gpuh).

The VM hosts share one results tree over NFS. site2 exports its `results/`
(`/etc/exports.d/ragpj-results.exports`; `all_squash` maps every write to
site2's joe, since vmhost2's joe has another uid). vmhost1, vmhost2 and vmhost3 mount it over
their `results/` (NFSv4, `hard`, in `/etc/fstab`). Resume guards, `--nums`
claims and the monitor on site2 therefore see every host's runs. If site2 is
down, runs on the VM hosts block on file writes until it returns. A lock taken
through site2's local path does not conflict with the clients' NFS locks, so do
not run batches on site2 against `results/`.

Code goes one way, from site2 to the VM hosts. The `lsyncd-vmhosts` systemd
service on site2 (config in `~/.config/lsyncd/`) mirrors `~/RAGPJ/src` and
`~/vmhost`, `.git` included, to vmhost1, vmhost2 and vmhost3 over ssh, about 1 s after
each save. It skips `results/`, `logs/`, VM images, venvs and other
host-local paths (`exclude.txt`). Its startup sync never deletes files on the
hosts; only deletions made on site2 while it runs propagate. Edit code on
site2 only: a host-side edit is overwritten by the next change to that file
on site2. A running batch picks up new code in workers it starts later.

Since 2026-10-03 the role texts drop rules that `AGENT_CLASS` (in the same
system message) or the judge's own criteria already state. The policy rules no
longer repeat the `agent.type` focus bullet, the fail condition list, the
JSON-requirements max-steps sentence and the "repeat a failed action" clause.
The judge intro is one line, and judge rules (4) and (5), which repeated
criteria 4, 5 and 7, are gone; the remaining rules are renumbered (1)-(8). The
policy role text shrinks from 5578 to 4991 chars and `JUDGE_ROLE_PROMPT` from
5693 to 5141 chars.

Normal, RAG, R-WoM, and GT-Rollout judges use the same trajectory screenshot
window. With the defaults (`max_image_history_length=5`, `history_fold_size=4`),
each judge sees 2-5 previous screenshots plus the current screenshot (up to six
total); the oldest 4 drop together at steps 7, 11, 15, ... Tutorial images and rollout/candidate screenshots are
additional mode-specific evidence, not trajectory history.

### Screenshot history summary

| Component | Builder | Screenshots in history | Text history |
|---|---|---|---|
| Policy (vanilla) | `build_history_content` | Current + `max_image_history_length` recent | All Actions + `num_recent_thoughts` recent Thoughts |
| Policy (k-call) | `build_history_content` | Current + `max_image_history_length` recent | All Actions + `num_recent_thoughts` recent Thoughts |
| Judge | `build_history_content` (`Judge.build_history_content_fn`, same as policy) | Current + `max_image_history_length` recent | All Actions + `num_recent_thoughts` recent Thoughts |
| R-WoM policy | `build_history_content` (inherits) | Current + `max_image_history_length` recent | All Actions + `num_recent_thoughts` recent Thoughts |
| R-WoM rollout | `build_current_screenshot_content_parts` + `build_step_history_parts` | Current only | All Actions + `num_recent_thoughts` recent Thoughts |
| R-WoM judge | `build_history_content` (same as judge) | Current + `max_image_history_length` recent | All Actions + `num_recent_thoughts` recent Thoughts |
| WebDreamer world model | `build_step_history_parts` (same as R-WoM rollout) | Current only | All Actions + `num_recent_thoughts` recent Thoughts |
| WebDreamer value | `build_history_content` (same as judge) | Current + `max_image_history_length` recent | All Actions + `num_recent_thoughts` recent Thoughts |
| GT-Rollout policy | `build_history_content` (same as policy; horizon helper extends history locally for `--rollout_horizon > 1`) | Current + `max_image_history_length` recent | All Actions + `num_recent_thoughts` recent Thoughts |
| GT-Rollout judge | `build_judge_messages` (custom) | Current + `max_image_history_length` recent + candidate rollout screenshots | All Actions + `num_recent_thoughts` recent Thoughts |

## --policy_only (policy only, no judge)

### Policy:

```
<system> POLICY_SYSTEM (intro + full AGENT_CLASS + output format + rules)
         - Thought has 2 sections: Progress, Next action
<user>   # TASK INSTRUCTION
         # HISTORY
           all prior steps: action
           last NUM_RECENT_THOUGHTS (default=5) steps: thought
           last max_image_history_length (default 5) steps: screenshot
           current step: screenshot
           [only if previous action's guest-side python exited non-zero]
           NOTE: The previous action FAILED to execute in the VM: <returncode + stderr tail>
         Step X of Y
```

Execution-error feedback (2026-08-04): `desktop_env/step.py` inspects the
`/execute` (or QGA) result dict; a non-zero `returncode` sets
`info["execution_error"]` (with last 800 chars of stderr). `step_loop.py`
copies it onto the next observation as `obs["last_action_execution_error"]`,
and `message_builder.build_history_content` appends the NOTE text part right
after the current-step screenshot (policy and judge both see it). Before this,
guest-side exceptions (e.g. `set_cell_values` UNO ValueError) returned HTTP
200 and the policy silently assumed success.

## --policy_only --rag_policy (policy only + tutorial in policy)

### Policy:

```
<system> POLICY_SYSTEM_WITH_TUTORIAL (intro + full AGENT_CLASS + output format + rules + tutorial rules)
         - Thought has 3 sections: Progress, Tutorial Reference, Next action
<user>   [tutorial]
         # TASK INSTRUCTION
         # HISTORY
           all prior steps: action
           last NUM_RECENT_THOUGHTS (default=5) steps: thought
           last max_image_history_length (default 5) steps: screenshot
           current step: screenshot
         Step X of Y
```

## --policy_judge (policy + judge)

### Policy: same as --policy_only above

### Judge:

With the single-call-K policy (default), see "Policy/judge prompt layout" above:

```
<system> intro + AGENT_METHODS_LIST (compact action space) + JUDGE_ROLE_PROMPT
<user>   # TUTORIAL [tutorial or None]
         # TASK INSTRUCTION
         # HISTORY
           older steps: action (+ thought inside the thought window)
           last MAX_IMAGE_HISTORY_LENGTH steps: Step N: Screenshot + Thought + Action
           Step X: Screenshot   (current step)
         # YOUR ROLE  (act as the JUDGE)
         # CANDIDATE ACTIONS (INDEX 0, 1, 2...)
         # STEP  (step X of Y)
         # THOUGHT FORMAT / # OUTPUT FORMAT
```

### --preground_candidates (default off; forced off under --gt_rollout)

The judge prompt itself is unchanged, but it only sees candidates that
grounded. Before the judge call, `_preground_candidates` (`step_helpers.py`)
grounds every candidate whose action needs coordinates, all concurrently (one
thread per candidate; vLLM batches them). A candidate whose grounding fails is
dropped, so `# CANDIDATE ACTIONS` is re-indexed over the survivors. A
candidate that grounds but would fail the commit-time coordinate check
(`_validate_grounded_plan_code`) is dropped too. Actions that need no grounding
(hotkey, type without element, wait, done/fail) always survive, except that
the synthetic `--add_fail_done` fail/done options alone do not count as
survivors. With one survivor the judge is skipped.

The winner's coordinates are reused at commit (no second grounding call), the
same way GT-Rollout reuses its rollout's grounded code.

When every candidate fails grounding, no action runs. `predict()` sends the
per-candidate grounding errors (each distinct guidance text once) back to the
policy and regenerates the full
candidate set (shared `MAX_RETRIES_PER_STEP` budget). On exhaustion the step
executes `agent.wait(1.0)` instead of `FAIL`, so a grounding miss never ends
the task.

## --rag_policy / --rag_judge

Tutorial injection:

- --rag_policy: tutorial goes into policy's  message + Thought gets 3 sections (with Tutorial Reference)
- --rag_judge: tutorial goes into judge's  message (before instruction)
- Both can be combined: --rag_policy --rag_judge
- Tutorial source: OSWorld uses `--tutorial_csv url_by_category_all.csv` and
  `--tutorial_osworld_dir OSTutorial/human`. With `--dataset scienceboard`, left at
  those defaults, they become `scienceboard_url_lookup.csv` and
  `tutorial_scienceboard/` (169 tasks: markdown steps plus their step screenshots,
  median 4 per task). The CSV's lower-case app names are matched to the task
  domains (`chimerax` to `ChimeraX`). Before this, ScienceBoard RAG runs found no
  tutorial and ran as plain policy runs.
- Judge tutorial weight (2026-10-10): the ScienceBoard tutorials are
  unverified Gemini output, and some name methods that do not exist in the app
  (KAlgebra B-02 "right-click → Remove"). The RAG judge followed them, chose
  "more tutorial-aligned" candidates over a terminal method that works, and
  kept choosing tutorial methods that did nothing until the step budget ran out.
  `JUDGE_CRITERIA_AND_RULES` criterion 5 is now
  a tie-break only ("never reject a terminal or different method because it
  differs from the tutorial"), and the tutorial guidance line says to stop
  preferring a tutorial method once it shows no visible effect. The text is
  shared, so the GT, R-WoM and plain judges all get it.

## --rwom (R-WoM: rollout + judge replaces normal judge)

### Policy: --policy_only prompt in the R-WoM output format (K=3 candidates)

Same rules, history and inputs as --policy_only. With structured output
(`GTA1_STRUCTURED_POLICY`, single-call K), the output follows R-WoM
(arXiv 2510.11892, A.3): one shared `observation` (state, changes, progress;
no intended actions) and a `thought` inside each action candidate (why this
action, plus its UI State/Evidence and, with tutorials, its Tutorial
Reference). `to_rwom_policy_format` (`prompt_policy_K_actions.py`) rewrites the
POLICY_K_SYSTEM output section; `structured_policy_schema(per_candidate_thought=True)`
drops the top-level `thought` and requires `observation` plus each candidate's
`thought`. Each candidate response carries its own thought, so the history
stores the selected candidate's thought. Harness-added fail/done candidates
get a neutral thought. GTA-1 and the other modes keep the shared thought.

### R-WoM Rollout (per candidate, K calls in parallel):

The rollout length is controlled by `--rollout_horizon`; when omitted, R-WoM
uses `RWOM_ROLLOUT_STEPS` or 3.

```
<system> RWOM_ROLLOUT_PREFIX (full AGENT_CLASS for action generation)
<user>   [tutorial]
         previous steps: thought + action (text only, no screenshots; with
           history_fold_size>0, thoughts for the same steps as the policy's folded screenshot window, e.g. the
           last 2-5 steps with max_image_history_length=5, history_fold_size=4)
         current step: screenshot
         Candidate thought + action + step counter

The candidate thought is that candidate's own policy thought (R-WoM format,
see Policy above). R-WoM conditions the rollout on (o, t, a).
```

### R-WoM Judge (1 call after all rollouts):

```
<system> RWOM_JUDGE_SYSTEM (AGENT_METHODS_LIST compact)
<user>   TASK INSTRUCTION
         [tutorial evidence]
         STEP HISTORY (same as the policy+judge judge, build_history_content):
           older steps: text only
           last max_image_history_length (default 5) steps:
             screenshot + [thought if --thought_in_history=True] + action
         CURRENT SCREENSHOT: [screenshot]
         Per candidate: its policy thought + its rollout trajectory
         Step X of Y

If every candidate carries the same thought (shared-thought policy output,
e.g. structured output off), that thought is shown once above the blocks.
```

## --webdreamer (WebDreamer baseline, no tutorial)

Port of WebDreamer (Gu et al., 2024) on top of the read-only submodule
`benchmarks/WebDreamer_OG` (@ e589411). Overlay: `mm_agents/gta1/webdreamer/`;
agent: `mm_agents/gta1/gta1_agent_webdreamer.py`. Tutorials are forced off.
All calls use the judge client/model (policy client when no separate judge).

### Policy: same as --policy_judge (GTA-1 single-call K=3 candidates)

### Selection (replaces the judge)

Per candidate, 3 independent simulations run in parallel (3 candidates x 3 =
9 chains). Each simulation = upstream `multiple_step_change_prediction`
(inherited unchanged) with `k = H - 1`, H = `--rollout_horizon` (paper's planning
horizon: predicted states per simulation; default 1, the paper's setting), then one value
call. Candidate score = mean over simulations; pick argmax (first on ties).
A failed simulation is dropped (upstream behavior); context overflow raises,
and so does a step where all 9 simulations fail (no silent candidate-0 pick).
A simulation whose connection fails (not a timeout) gets up to 5 attempts
with jittered backoff (on top of the OpenAI client's own 2 per-request
retries): a run's first steps open ~900 simulations through
one ssh tunnel, and its accept queue refuses some for a minute or two.
Upstream's optional self-refinement filter (`controller.select_actions`, an LLM
call that prunes candidates before simulation) is not used: all K=3 candidates
are simulated.

```
All calls: temperature=1.0, top_p=1.0, top_k=-1 (OpenAI defaults made explicit,
so vLLM does not apply Qwen's generation_config top_p 0.8 / top_k 20).

World model, step 0 (state_change_prediction_in_website), max_tokens 2048
(upstream's Claude-path cap; its gpt-4o path sets none):
<system> STATE_CHANGE_SYSTEM_PROMPT (desktop wording)
<user>   [executed-step history, text only: same as the R-WoM rollout history
          (`build_step_history_parts`, no observations), under a header saying
          these steps already ran and are not PREVIOUS ACTIONS; every
          world-model call below starts with it]
         " Please predict the changes after <candidate agent code>."
         current screenshot (policy-encoded)

Then k = H - 1 times:
  action_proposal_in_imagination:
  <system> ACTION_PROPOSAL_SYSTEM_PROMPT (desktop operation types + stop)
  <user>   task, imagined PREVIOUS ACTIONS, imagined state changes, current screenshot
           -> one natural-language action; loop stops if it contains "stop"
  state_change_prediction_in_imagination:
  <system> IMAGINATION_STATE_CHANGE_SYSTEM_PROMPT
  <user>   proposed action + imagined (action, change) pairs, current screenshot

Value (evaluate_simulation_inner), n = --webdreamer_value_samples (default 10,
upstream's n; 3 cuts judge tokens per step from ~39k to ~25k), max_tokens 1024
(upstream 256):
<system> VALUE_SYSTEM_PROMPT (Thoughts / Status / On the right track;
         first action agent.fail() = success only if history + screen prove
         the task impossible, else failure / not on track)
<user>   User Intent: <task>
         Action history: judge history content (same parts as the policy+judge
           judge, split by _split_judge_context_parts: step history with recent
           screenshots)
         Current state of the screen: Step N screenshot
         Simulated steps: <imagination text>
Per sample: success=1, on track=0.5, else 0; averaged.
```

Differences from upstream: web wording -> desktop, web operation list ->
desktop operation list, "Current URL" dropped, gpt-4o -> our vLLM model,
screenshots passed as the policy's encoded data URL. The value call gets the policy+judge
judge's history content (`_build_history_content`; upstream passes the trajectory's snapshots),
so the world-model simulation is the only selection input P+J lacks. Since 2026-10-04 the
world model also gets the R-WoM rollout's text-only step history (past thoughts + actions;
upstream gives it none), so both world-model baselines see the same history. No history
screenshots reach the world model.
Since 2026-10-06 the value prompt has a FAIL rule (upstream has none): a candidate whose
first action is `agent.fail()` (its imagination starts `Proposed New Action: agent.fail()`)
is "success" only with proof the task is impossible (missing setting/option/file/feature,
CAPTCHA, login, credentials), mirroring the P+J judge's terminal-evidence rule. Without
it, value scored FAIL below DONE at the step cap (0.38 vs 0.45 mean), so WebDreamer
picked DONE on 102/145 capped steps where P+J picked FAIL on 100/128, and solved 16/22
infeasible tasks vs P+J's 22. DONE scoring is unchanged.
Monitor roles: `webdreamer_world_model`, `webdreamer_value` (prompts logged for
simulation 0 of each candidate only); per-candidate simulations and scores are
stored in `rwom_rollouts` of traj.jsonl, with each simulation's 10 value-sample
scores and, for simulation 0, the full value responses. `select_decision` reports
`n/9 sims ok`. max_tokens is 1024, not upstream's 256: at 256, ~10-16% of Qwen
value samples were cut before `Status:` and scored 0 (runs before 2026-10-03).

## --gt_rollout (GT-Rollout: real VM rollout + judge)

### Policy: same as --policy_only (generates K=3 candidates)

For `--rollout_horizon > 1`, `gt_rollout.horizon.policy_single_action()` uses the
same vanilla policy format for follow-up actions. It builds local extended
lists from real history plus the in-flight rollout's prior actions, thoughts,
and screenshots, sets the builder step to `current_step + horizon_index`, and
returns one `(action, thought)` without mutating the agent history.

### GT-Rollout Judge (1 call after all K rollouts):

```
<system> GT_JUDGE_SYSTEM (evaluation criteria + rules)
<user>   [TUTORIAL/REFERENCE (auto-enabled for GT rollout)]
         TASK INSTRUCTION
         STEP HISTORY:
           older steps: text only
           last max_image_history_length (default 5) steps:
             screenshot + [thought if --thought_in_history=True] + action
         Current state screenshot: [screenshot]
         (Candidate action + rationale + post-action screenshot) × K
         GT_JUDGE_USER suffix (selection format instruction)
```

Trajectory history contributes up to three screenshots by default: two prior
states plus the current state. Candidate rollout evidence then adds each
post-action screenshot (K more for K one-step candidates, and more for
multi-horizon trajectories). Early task steps naturally have fewer than two
prior states.
The current-state screenshot reuses the policy-encoded image when available;
rollout screenshots are encoded through the same policy screenshot encoder
(`max_image_pixels`, model resize factor, WebP/PNG MIME), not sent as raw VM PNG bytes.
Prior-step (history) screenshots use a separate cap,
`max_image_history_pixels` (default `1e6` for all models and all history steps,
the same as `max_image_pixels`). Set it lower to give history only coarse
"what happened last step" context. With `--adaptive_max_pixels` (off by
default), each history screenshot instead gets a per-step budget based on
whether it changed from the prior step:
`history_screenshot_changed()` (`mm_agents/gta1/utils/image_utils.py`, a
dhash + pixel-diff heuristic reused from the GT-Rollout STATE0/STATE1 drift
checks) picks the full `max_image_history_pixels` budget for a changed step
and `max_image_history_pixels_static` for an unchanged one — a step whose
screen didn't move doesn't need the same resolution as one the model
actually needs to read. `max_image_history_pixels_static` defaults to half
of the resolved `max_image_history_pixels` (so it tracks
`--max_image_history_pixels` instead of a fixed constant) and can be
overridden independently.
First shown history step, and any diff-decode failure, default to the
changed (higher) budget.
The resize factor is model-aware (`get_resize_factor` in
`mm_agents/gta1/utils/image_utils.py`): patch_size × spatial_merge_size of the
serving checkpoint — 32 for Qwen3-VL / Qwen3.5 and UI-Venus-1.5, 28 for
Qwen2/2.5-VL, 14 for Gemma 4. Grounding requests derive their factor from the
grounding model name the same way (`LLMClient._grounding_resize_factor`).
Matching the checkpoint factor avoids a second resize inside vLLM.
Grounding returns normalized coordinates; `OSWorldACI.sync_screen_size` sets the
pixel scale from each step's screenshot (in both `assign_coordinates` and
`compute_coordinates`), so 1260x784 ScienceBoard VMs click where grounded.
Before 2026-10-04 the scale was fixed at 1920x1080, so ScienceBoard clicks landed
~1.52x right and ~1.38x down of the target.
Since 2026-10-09 the grounding request drops a leading click/scroll/hover verb
from the description (`strip_grounding_action_prefix` in
`mm_agents/gta1/components/llm_client.py`). Qwen3.8-27B writes targets such as
"Scroll down on the bright white Sun sphere"; with the verb, UI-Venus-1.5-8B
answered `[-1,-1]` (Element not found) or picked another element on a screen where
the Sun was plainly visible, and without it, the same screenshot grounded on the Sun.
"Click to add Title" placeholders and "Scroll bar" keep their wording.
Grounding screenshots are decoded to RGB (`_normalize_grounding_image`) and
re-encoded via `encode_numpy_image_to_base64`, which converts RGB→BGR before
`cv2.imencode` (fixed 2026-08-04): previously the swap was skipped, so every
grounding request carried a red/blue-swapped PNG and color-referencing
instructions ("the blue 'Save' button") failed with element-not-found while
the policy — which encodes via the PIL-based `encode_screenshot_canonical` —
saw correct colors.
Before action dispatch, both cold and warm parallel candidate paths reuse the
shared adaptive visual-settle loop, then retain its final successful poll as
State 0. By default the first poll is after 1 second, later polls are 0.5 seconds
apart, and three stable frames are required within a 5-second visual budget.
For horizon actions after the first, each candidate prepares this State 0 in a
separate worker while its dependent horizon policy and grounding requests run;
action execution waits only for any unfinished tail and reuses the prepared
frame after one action-time freshness comparison. Drift triggers synchronous
restabilization before execution.
The existing post-action settle and capture are unchanged. Set
`GT_ROLLOUT_STATE0_SETTLE=0` for the legacy single capture. The shared
`GT_ADAPTIVE_SETTLE_*` variables tune both paths from one source of truth.
For multi-horizon (depth>1): each candidate shows a trajectory of multiple action/screenshot pairs.

---

## Full prompt reference

This section shows the actual prompt text for each component. Use this to compare judges side-by-side.

### Policy system prompt (no tutorial)

Source: `prompts.py` → `POLICY_SYSTEM_PROMPT`

```
<system>
You are a desktop computer agent on Ubuntu (1920x1080) with internet access. Each step you receive: (1) history of past steps (Thought and Action); (2) the current screenshot.

Action space:
class Agent:
    def click(self, instruction: str, num_clicks: int = 1, button_type: str = 'left', hold_keys: List = []): ...
    def done(self, return_value = None): ...
    def drag_and_drop(self, starting_description: str, ending_description: str, hold_keys: List = []): ...
    def fail(self): ...
    def highlight_text_span(self, starting_phrase: str, ending_phrase: str): ...
    def hover(self, instruction: str): ...
    def hold_and_press(self, hold_keys: List, press_keys: List): ...
    def hotkey(self, keys: List): ...
    def open(self, app_or_filename: str): ...
    def scroll(self, instruction: str, clicks: int, shift: bool = False): ...
    def set_cell_values(self, cell_values: Dict[str, Any], app_name: str, sheet_name: str): ...
        # Codegen (parsing_utils.SET_CELL_VALUES_CMD): if sheet_name is not
        # found and the document has exactly one sheet, falls back to that
        # sheet (locale-named files, e.g. zh "工作表1", never match the
        # default "Sheet1"); multi-sheet mismatch raises with the actual
        # sheet names listed (2026-08-04).
        # Codegen keeps only the first MAX_SET_CELL_VALUES=30 cells
        # (action_schema.cap_cell_values, in OSWorldACI and DummyAgent), so
        # every path is capped without a retry. When cells are dropped, the
        # action recorded in history gets "# only the first 30 of N cells
        # were written; <cell> onward were NOT set" (step_helpers.
        # _note_cell_values_truncation). Policy prompts say "at most 30 cells
        # per call (continue a larger range next step)" (2026-10-03).
    def switch_applications(self, app_code): ...
    def type(self, element_description: str, text: str = '', overwrite: bool = False, enter: bool = False): ...
    def wait(self, time: float): ...

Output in this order:

Thought: Must have following sections:
(1) Step by Step Progress Assessment
(2) Next Action(s) Analysis

Action: Exactly ONE agent.*(...) call using ONLY the agent methods above.

RULES:
- Don't repeat failed actions; try fundamentally different approach after 2-3 failures.
- Act only on visible elements.
- One method call per Action.
- Prefer terminal over GUI. Prefer agent.hotkey().
- For dropdown/autocomplete suggestion lists, prefer arrow keys + Enter over clicking the row; verify the committed text/selection in the next screenshot before proceeding.
- Save (Ctrl+S) before agent.done().
- CAPTCHA, sign-in, missing credentials, or inaccessible required sites → agent.fail().
- Dismiss unexpected dialogs by clicking OK/Yes/Save.
- Strictly follow the instruction.
- Google Chrome is the ONLY browser. Never open Firefox — if a tutorial mentions Firefox, substitute Google Chrome.
- Before agent.done(), visually verify task is fully complete.
- Do NOT call agent.fail() unless 3+ fundamentally different approaches tried.
- NEVER kill or restart desktop environment.
- If last step, must call agent.done() or agent.fail().
- Password: '{CLIENT_PASSWORD}' for sudo.

Action: Exactly ONE `agent.*(...)` call on ONE line.
THE FORMAT OF YOUR OUTPUT IS (exact order):
Thought: [Progress assessment; then next-action analysis and chosen action.]
Action: ```<ONE agent.*(...) line>```
```

> For ScienceBoard runs (`--dataset scienceboard` → `allow_answer=True`), an
> extra `def answer(self, answer_text: str)` method is overlaid into this action
> space. See [ScienceBoard `answer` action](#scienceboard-answer-action-allow_answer).

### Policy system prompt (--rag_policy, with tutorial)

Source: `prompts.py` → `POLICY_SYSTEM_PROMPT_WITH_TUTORIAL`

Same as above except:
- Thought has **3 sections**: (1) Progress Assessment, (2) **Tutorial Reference** (QUOTE the exact relevant sentence(s)), (3) Next Action(s) Analysis
- Appends TUTORIAL RULES:
  - Treat tutorial as a HINT, not strict procedure.
  - Ignore irrelevant parts.
  - If tutorial starts with 'Infeasible', the first candidate MUST be fail; ignore any workarounds or alternative tools mentioned after (2026-08-04: strengthened after gimp/2e6f678f — policy followed tutorial's ImageMagick workaround instead of failing).
  - When current method fails 2-3 times, switch to DIFFERENT method from tutorial.
  - Prefer fewest steps (shortcut > navigating menus).
  - Never trust GUI preview values; verify via terminal.
  - Visually verify results independently before agent.done().

### Judge system prompt (--policy_judge / --rag_judge)

Source: `prompts.py` → `JUDGE_SYSTEM_PROMPT`

```
<system>
You are a desktop computer agent on Ubuntu (1920x1080) with internet access. Each step you receive: (1) history of past steps (Thought and Action); (2) the current screenshot.

Action space:
Allowed agent methods (compact signatures):
- agent.click(instruction, num_clicks=1, button_type='left', hold_keys=[])
- agent.done(return_value=None)
- agent.drag_and_drop(starting_description, ending_description, hold_keys=[])
- agent.fail()
- agent.highlight_text_span(starting_phrase, ending_phrase)
- agent.hover(instruction)
- agent.hold_and_press(hold_keys, press_keys)
- agent.hotkey(keys)
- agent.open(app_or_filename)
- agent.scroll(instruction, clicks, shift=False)
- agent.set_cell_values(cell_values, app_name, sheet_name)
- agent.switch_applications(app_code)
- agent.type(element_description, text='', overwrite=False, enter=False)  # enter=True only for submit-on-Enter bars, not live-filter/settings search boxes (Enter may hit the dialog's default button and close it); overwrite=True for single-line GUI inputs still showing old text (calculator/command line after Enter, rename field; not terminals), in a code editor (window title ending in "Visual Studio Code" or "TeXstudio") overwrite=True replaces only the one word under the click (the ACI skips Ctrl+A there and pastes multi-line or non-ASCII text as one xclip block (the clipboard is read back and rewritten until xclip owns it, since VS Code can claim PRIMARY for the double-clicked word after xclip), Shift+Insert in VS Code and Ctrl+V in TeXstudio, first line at the caret; single-line ASCII is still typed with xdotool so the VS Code terminal and Lean abbreviations keep working; select a longer span with highlight_text_span and type over it instead; the ungrounded overwrite path sends Ctrl+A without Backspace, so a grid app does not get a whole-sheet delete), omit element_description when the old text is already selected; no nested single quotes in console commands
- agent.wait(time)

You are an expert at evaluating computer-use agent planning on Ubuntu.
Select the single most effective action that best advances toward the goal.

Evaluation criteria (in priority order):
1. Feasibility — Can this action actually be performed on the CURRENT screenshot? If the target element is not visible, reject it.
2. Correctness — Does this action target the right element for the goal?
3. Matchness — Does the action correspond exactly to names/nouns in the user task? Avoid generalization or conflation.
4. Exactness — Does the action relate to the user task? No extra or unnecessary steps are performed.
5. Effectiveness — Does this make meaningful progress?
6. Completeness — If the candidate calls agent.done(), does it actually complete the user task fully?
7. Completion — Is the task already done? If yes, prefer agent.done().
8. Tutorial alignment — Does this match the tutorial? (Tiebreaker only. Tutorial is a HINT. Trust the screen.)

RULES:
(1) OVERRIDE — Infeasible tutorial: If tutorial starts with 'Infeasible', MUST choose agent.fail() IMMEDIATELY. Takes absolute precedence over rule (7).
(2) Prefer terminal over GUI; prefer shorter/more efficient (hotkey > several clicks).
(3) ANTI-LOOP: Compare current screenshot to most recent in HISTORY. If they look substantially the same AND a candidate matches (method+target) any action used in the last 3 history steps, MUST reject that candidate. If only "feasible" candidates duplicate recent failed attempts, prefer the most structurally different candidate (different agent.* method family) even if less direct. State the rejection in the thought.
(4) If tutorial provided and does NOT start with 'Infeasible', follow it.
(5) Judge if instruction can be EXACTLY fulfilled (agent.done()) or is IMPOSSIBLE (agent.fail()).
(6) When tutorial says "click" without further detail, assume single LEFT click.
(7) On the last step, choose agent.done() or agent.fail().
(8) **Browser override**: Google Chrome is the ONLY browser. Reject candidates that open Firefox — always prefer Google Chrome, even if the tutorial mentions Firefox.

Respond only with valid JSON (same ranking contract as the R-WoM judge; ranking[0] is executed):
{
  "thought": "TASK_CHECK ...; LAST_EFFECT ...; CANDIDATE_CHECKS ...",
  "ranking": [x, x, x]
}
```

```
<user>
[TUTORIAL/REFERENCE (if --rag_judge)]
TASK INSTRUCTION
STEP HISTORY (older steps text-only; latest two include screenshots):
  Step 1:
    Thought: ...
    Screenshot: [screenshot]
    Action: agent.click(...)
  Step 2:
    Thought: ...
    Screenshot: [screenshot]
    Action: agent.type(...)
Current step screenshot: [screenshot]
Candidate plans (Index 0, 1, 2...)
Step X of Y
```

> `agent.type(..., enter=True)` docstring strengthened (2026-08-04, `prompt_action_space.py`)
> after vlc/9195653c: policy typed a filter query into VLC's Advanced Preferences
> search box then set `enter=True`, expecting Enter to confirm the search like a
> browser bar. That box is a live-filter field with no Enter binding, so the
> keystroke fell through to the dialog's default button (Save) and closed the
> whole dialog every attempt — 50-step loop, never selects the filtered item.
> The action-space prompt now tells policy/judge to only set `enter=True` for
> submit-on-Enter bars, and to click the filtered result instead for live-filter
> boxes.

### R-WoM Rollout (per candidate)

Source: `prompts_rwom.py` → `RWOM_ROLLOUT_PREFIX`

```
<system>
You are a world-model assistant with extensive knowledge of desktop and web UIs. Given the task objective, and a candidate action and the observation before the action candidate, you must "simulate the future" and describe the plausible future states.

# Available actions
[full AGENT_CLASS with docstrings/examples]

# Tutorial usage guideline
1. Use tutorials to identify efficient workflow patterns that should be predicted as likely outcomes.
2. Provide a reference to the tutorial if the current situation matches. Otherwise rely on internal world knowledge.

# Environment awareness checklist
- Visible UI elements: text, icons, menus, modals, tooltips
- Element states: enabled/disabled, focused/hovered, loading progress
- Hidden or off-screen affordances revealed by scrolling or clicking
- Cursor position, caret position, selection highlights
- Global context: file system changes, network requests, OS dialogs

# Output Format
Produce an ordered chain from ACTION 0 up to STATE {k_steps}.
Strict rules:
- Do NOT describe the current state. Never output a STATE 0 line (the reader already
  has the current screenshot; restating it wastes tokens and risks contradicting the pixels).
- Start with ACTION 0: followed by the candidate action exactly as provided.
- Highest allowed STATE index is {k_steps}. Never output beyond.
- Between every two consecutive states, output an ACTION line.
- Describe only what the action would CHANGE, relative to the current screenshot.
- Keyboard shortcuts: predict the shortcut's real default binding in this app, not
  the effect the candidate intends; if unsure, write "effect uncertain".
- Repeated actions: if HISTORY shows the same method+target already ran and the
  current screenshot lacks its effect, predict no visible change again (unless the
  screen now removes the reason it failed: dialog closed, focus/selection present).
- STOP IMMEDIATELY after STATE {k_steps}.
```

**Changed 2026-10-09:** removed the 2026-10-04 rule that banned the rollout from
saying the task or a requirement is satisfied; predicting task completion is part of
the R-WoM rollout's job. The shortcut rule stays.

**Changed 2026-10-06:** repeated-actions rule added. In no-tutorial run
`2026_10_05@232330_t7_rwom_b16873`, rollouts predicted success for actions that had
already failed on screen (Calc `ctrl+-` "zoom decreases from 260% to 200%" seven times
while zoom stayed 260%; GIMP `ctrl+,` eight times), and the judge ranked them first as
"proven in rollout", even after writing LAST_EFFECT: NOT-SEEN. R-WoM repeated one of
its last 2 actions on 14.3% of steps vs 8.1-8.8% for policy+judge, and looped
(>= 3 repeats) on 64 tasks vs 40-45 (loop tasks score ~0.17 vs ~0.48). Prompt-only;
the rollout still sees text history only.

**Changed 2026-10-04:** two rules added (rule (1) removed 2026-10-09) after rollouts in failed runs (1) claimed
success the judge then copied ("D5 and D6 now contain ... matching the requested
timetable update" with wrong values; "Err:508 errors are replaced" while Err:508
stayed) and (2) predicted the intended effect of wrong shortcuts (Calc
`ctrl+shift+n` "A new sheet named 'Sheet2' is inserted" while it opens Templates;
Thunderbird `ctrl+a` + one star "both emails starred"). Both rules are prompt-only:
no harness signal reaches the rollout.

**Changed 2026-09-13:** rollouts used to open with `STATE 0 (current): <description of
the current screen>`. That line was redundant for both readers (the rollout prompt and
the judge prompt each carry the current screenshot) and was the vector for false
present-tense premises — e.g. *"the file appears to be selected (highlighted)"* when the
screenshot showed it unselected, which the judge then repeated as fact. Rollouts now
start at `ACTION 0`. Failure placeholders changed from `"STATE 0: (current). ..."` to
`"ROLLOUT UNAVAILABLE. ..."`.

**Changed 2026-10-09:** an endpoint error (429 rate limit, 502, dropped connection) no
longer becomes a fallback. The rollout and the listwise R-WoM judge retry it like the
policy call (`call_with_unavailable_retry` in `components/llm_client.py`, up to
`VLLM_UNAVAILABLE_TIMEOUT`), then raise `VLLMUnavailableError` and the task ends as
ERROR. Before, the rollout returned `"ROLLOUT UNAVAILABLE. Rollout failed: ..."` and the
judge picked candidate 0 (`"Fallback: R-WoM judge call failed."`), so an overloaded
endpoint silently turned R-WoM into policy-only. Context-length errors still raise at once.

The rollout prompt renders the example from the requested `k_steps` value, so
`--rollout_horizon 2` shows an example ending at `STATE 2` rather than a generic
horizon-3 chain. Returned rollout text is normalized before it is stored or
judged so it always ends on a `STATE <x>` line, never an `ACTION <x>` line
(`world_model._normalize_rollout_text`): (1) anything past the horizon is cut
(`ACTION i` with `i >= k`, `STATE i` with `i > k`), and (2) a dangling trailing
`ACTION` with no resulting STATE — e.g. a rollout truncated mid-step that stops
after `ACTION k-1` before emitting `STATE k` — is dropped.

```
<user>
[tutorial]
previous steps: thought + action (text only; with history_fold_size>0, thoughts
                for the same steps as the policy's folded screenshot window, older
                steps action-only)
current step: screenshot
Candidate action + step counter
```

### R-WoM Judge (1 call after all rollouts)

Source: `mm_agents/gta1/rwom/prompt_rwom_judge.py` → `RWOM_JUDGE_SYSTEM`,
`RWOM_JUDGE_USER_TEMPLATE`. R-WoM keeps its own prompt format (role line,
section headers, rollout block, ranking-only JSON) but contains every
policy+judge judge instruction line (pinned by
`test_rwom_judge_prompt_has_every_policy_judge_instruction`).

```
<system>
You are an agent that evaluates actions by considering the observation before the action candidates and the potential outcomes of these actions.   (R-WoM original)
Ubuntu desktop computer-use agent (1920x1080; internet available).          (P+J, DESKTOP_ENVIRONMENT)
Evaluate the candidate actions and rank them by how well each advances the overall goal.   (P+J, JUDGE_SYSTEM_INTRO)

[compact AGENT_METHODS_LIST]

JUDGE_CRITERIA_AND_RULES (P+J), whose tutorial line is
  "Use the tutorial for task milestones, not as the required method. Once a tutorial method shows no visible effect, stop preferring it." followed by
  R-WoM's "Priorize action sequences that follow the standard operations ..."
EVIDENCE_FIRST_VERIFICATION_RULES (P+J)

# THOUGHT FORMAT
TASK_CHECK / LAST_EFFECT (evidence from the CURRENT SCREENSHOT)
CANDIDATE_CHECKS:
0 = FEASIBLE (Feasibility: target visible; Effectiveness: expected effect advances a condition)
1 = REJECTED (Feasibility: target/prerequisite missing; Effectiveness: no task progress)
2 = ...
LAST_EFFECT rules (R-WoM: a rollout never makes LAST_EFFECT SEEN), DONE_CHECK order (P+J)

# OUTPUT FORMAT
{"thought": "...", "ranking": [x, x, x]}
```

Not carried over from the P+J system prompt: the role-routing sentence ("The
user message ... names your role") and the `# ROLE: JUDGE` header, because the
R-WoM judge has no shared policy/judge system prompt.


**Changed 2026-09-13 — prompt parity with the policy+judge judge.** The R-WoM judge
now receives the same information, laid out the same way, so that the only difference
between the two arms is the simulated rollout block:

- `RWOM_JUDGE_OUTPUT_FORMAT` gained a `# THOUGHT FORMAT` block requiring
  `TASK_CHECK` and `LAST_EFFECT: SEEN | NOT-SEEN | UNKNOWN` before `CANDIDATE_CHECKS`,
  mirroring `prompt_gta1_judge.py:46-57`. `LAST_EFFECT` reports whether the previous
  *executed* action visibly changed the screen; a rollout can never make it `SEEN`, and a
  `NOT-SEEN` verdict requires rejecting candidates that repeat that action. Without this
  field the R-WoM judge had no way to notice it was re-endorsing a no-op.
- The `CANDIDATE_CHECKS` example now grades feasibility against the screenshot
  (`target visible in the screenshot`) instead of against the simulation.
- A `DONE_CHECK:`-first requirement was added, which activates the existing shared
  code gate in `gta1_agent.py:862-886` / `step_helpers.parse_done_check_failure`. That
  gate was already inherited by `GTA1AgentRWoM` but sat inert, because the R-WoM prompt
  never required the `DONE_CHECK` line the gate looks for.
- `_build_rwom_judge_user_content` now calls the same
  `judge_messages._split_judge_context_parts` helper the policy+judge judge uses. This
  removes the duplicated `# TASK INSTRUCTION` and the nested `# HISTORY` that
  the history builder injected into `# STEP HISTORY`, and promotes the current
  screenshot into its own `# CURRENT SCREENSHOT` section.


**Changed 2026-10-04: DONE_CHECK labels are now `MET | NOT-MET`.** The shared
evidence rule (`prompt_evidence_verification.py`, used by the P+J, R-WoM and
GT-rollout judges) asked for `DONE_CHECK: <condition> = VISIBLE | NOT-VISIBLE`. For
removal goals the judge wrote the observed state, e.g. "Vim icon in dock =
NOT-VISIBLE" for a finished "remove Vim from favorites" task, and the code gate
(`step_helpers.parse_done_check_failure`) rejected that `agent.done()` until the
step ended in FAIL (7-11 tasks per 360-task R-WoM run on 2026-10-04). `MET` asks
whether the requested end state holds, and the prompt says a removal/hide goal is
`MET` when the item is gone. The gate now rejects `= NOT-MET` / `= NOT MET`.
Pinned by `test_done_check_gate_accepts_met_absence_goal`.

Remaining known gap: the policy+judge judge renders a `# CANDIDATE ACTIONS` section with
verbatim `### INDEX i:` action code; the R-WoM judge still sees candidate actions only as
the `ACTION 0:` line inside each rollout block.

```
<user>
[tutorial]
TASK INSTRUCTION
STEP HISTORY (older steps text-only; latest two include screenshots):
  Step 1:
    Screenshot: [screenshot]
    Thought: ...
    Action: agent.click(...)
  Step 2:
    Screenshot: [screenshot]
    Thought: ...
    Action: agent.type(...)
CURRENT SCREENSHOT
Current step screenshot: [screenshot]
Rollout trajectories for each candidate
Step X of Y
```

### GT-Rollout Judge (1 call after all K rollouts)

Source: `prompt_GT_judge.py` → `GT_JUDGE_SYSTEM` + `GT_JUDGE_USER`

```
<system>
You are a desktop computer agent on Ubuntu (1920x1080) with internet access that evaluates actions by comparing ACTUAL next-state screenshots from VM rollouts.
Select the single most effective action that best advances toward the goal.

# Evaluation criteria
Compare each candidate's before/after screenshots and evaluate:
1. Feasibility — Was the action actually performed? Does the after-screenshot show a real state change? If the target element is not visible, reject it.
2. Correctness — Does the action target the right UI elements for the goal?
3. Matchness — Does the action correspond exactly to names/nouns in the user task? Avoid generalization or conflation.
4. Exactness — Does the action relate to the user task? No extra or unnecessary steps are performed.
5. Effectiveness — Does the after-screenshot show meaningful progress toward the task?
6. Completeness — If the candidate calls agent.done(), does it actually complete the user task fully?
7. Completion — Is the task already done? If yes, prefer agent.done().
8. Tutorial alignment — Does this match the tutorial? (Tiebreaker only. Tutorial is a HINT. Trust the screen.)
9. No regression — Did the action break anything or navigate away from the goal? Trust the ACTUAL screenshots over any rationale — screenshots are ground truth.

# Rules
(1) OVERRIDE — Infeasible tutorial: If tutorial starts with 'Infeasible', MUST choose agent.fail() IMMEDIATELY. Takes absolute precedence over rule (4).
(2) Prefer terminal over GUI; prefer shorter/more efficient (hotkey > several clicks).
(3) Do NOT prefer an action tried 2-3 times without progress. Repeating a failing action 3rd+ time is FORBIDDEN.
(4) If tutorial provided and does NOT start with 'Infeasible', follow it.
(5) Judge if instruction can be EXACTLY fulfilled (agent.done()) or is IMPOSSIBLE (agent.fail()).
(6) When tutorial says 'click' without further detail, assume single LEFT click.
(7) On the LAST step, only agent.done() or agent.fail() can succeed.
(8) **Browser override**: Google Chrome is the ONLY browser. Reject candidates that open Firefox — always prefer Google Chrome, even if the tutorial mentions Firefox.
```

```
<user>
[TUTORIAL/REFERENCE (auto-enabled for GT rollout)]
Task: {instruction}
Current step: {current_step} of {max_steps}

# Step history
Step 1:
  Thought: ...
  Screenshot: [screenshot]
  Action: agent.click(...)
Step 2:
  Thought: ...
  Screenshot: [screenshot]
  Action: agent.type(...)

# Candidates
--- Current state (before any action) ---
[screenshot]
Candidate 0:
  Action: agent.click(...)
  Rationale: ...
--- Screenshot after executing Candidate 0 ---
[screenshot]
Candidate 1:
  Action: agent.type(...)
  Rationale: ...
--- Screenshot after executing Candidate 1 ---
[screenshot]
...

# SELECTION
```json
{
  "thought": "TASK_CHECK ...; LAST_EFFECT ...; CANDIDATE_CHECKS ...",
  "ranking": [x, x, x]
}
```
```

### Judge comparison table

| Aspect | Normal Judge | R-WoM Judge | GT-Rollout Judge |
|---|---|---|---|
| Source | `prompts.py` | `prompts_rwom.py` | `prompt_GT_judge.py` |
| System message | Yes | Yes | Yes |
| Action space | AGENT_METHODS_LIST (compact) | AGENT_METHODS_LIST (compact) | None |
| Intro | "evaluating computer-use agent planning" | "evaluates actions by considering observations and potential outcomes" | "evaluates actions by comparing ACTUAL next-state screenshots" |
| Evaluation criteria | 8 (same) | 8 (same) | 8 (same) + #9 No regression |
| Rules | 7 (same) | 7 (same) | 7 (same) |
| Tutorial | In user msg if --rag_judge | In user msg (always for R-WoM) | In user msg (auto-enabled) |
| Tutorial guidance | Criterion #8 only | Criterion #8 + dedicated "Tutorial Grounding Guidance" section | Criterion #8 only |
| Step history | Older text-only; latest two include screenshot + Thought + Action | Older text-only; latest two include screenshot + Thought + Action | Older text-only; latest two include screenshot + Thought + Action |
| Trajectory screenshots | Two prior + current (up to 3) | Two prior + current (up to 3) | Two prior + current (up to 3), policy-preprocessed |
| Additional visual evidence | Tutorial images only when supplied | Tutorial images only when supplied | Actual candidate post-action screenshots |
| Evidence basis | Recent trajectory states | Recent trajectory states + imagined rollout text | Recent trajectory states + actual post-action screenshots |
| Output format | JSON: `{thought, ranking}` | JSON: `{thought, ranking}` | JSON: `{thought, ranking}` |
| Selection type | Rank all; first index selected | Rank all; first index selected | Rank all; first index selected |

---

## Prefix caching analysis


| Call pair                       | Shared prefix                                    | Cache efficiency                             |
| ------------------------------- | ------------------------------------------------ | -------------------------------------------- |
| 3 rollouts (same step)          | system + tutorial + history + screenshot         | Excellent — only candidate action differs    |
| Rollout → Judge                | None (different system prompts)                  | No cache hit                                 |
| Judge step t-1 → Judge step t   | system + tutorial + instruction + older action-only prefix | Good — latest-two screenshot window shifts; older prefix stays stable |
| Policy step t-1 → Policy step t | system + tutorial + instruction + history prefix | Good — observation/screenshot history shifts |


## ScienceBoard `answer` action (`allow_answer`)

ScienceBoard tasks can require a final textual/numeric answer rather than a
GUI-only completion. When the agent is built for ScienceBoard
(`allow_answer=is_scienceboard(args)`; `is_scienceboard` lives in
`scripts/python/gta1/sb_dataset.py` and is driven by `--dataset scienceboard`),
an `agent.answer(answer_text=...)` action is overlaid onto the prompts, the
response parser, and the structured-output schema.

| Surface           | Behavior when `allow_answer=True`                                                                                                                                                                                       |
| ----------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Prompts           | `prompt_with_answer.filter_answer_prompt()` injects an `answer` method into the agent class + methods list and adds a ScienceBoard policy rule. Applied to policy (vanilla + K), retry prompts, judge, R-WoM rollout/judge, and GT-rollout horizon/judge. |
| Response parser   | `answer` is added to the allowed agent methods (`ResponseParser(allow_answer=...)`); it is rejected as an invalid method when `allow_answer=False`.                                                                       |
| Structured output | `structured_policy_schema/instruction/extra_body(allow_answer=...)` add `answer`/`answer_text` to the JSON enum plus a usage instruction.                                                                                |
| Terminal handling | `agent.answer(` is terminal like `agent.done(`/`agent.fail(` — it is skipped (not executed) during GT-rollout and R-WoM candidate execution since it has no meaningful next state.                                        |

Default OSWorld runs keep `allow_answer=False`, so the action space and prompts
are unchanged (no `answer` method is exposed).

## Key flags


| Flag                 | Default | Effect                                                                                      |
| -------------------- | ------- | ------------------------------------------------------------------------------------------- |
| --policy_only        | -       | Policy only, no judge                                                                |
| --policy_judge       | -       | Policy + judge selection                                                                    |
| --rag_policy         | -       | Tutorial in policy prompt                                                                   |
| --rag_judge          | -       | Tutorial in judge prompt                                                             |
| --rwom               | -       | R-WoM rollouts + listwise R-WoM judge (replaces normal judge)                               |
| --thought_in_history | True    | Include Thought text in history for prior steps                                             |
| --num_recent_thoughts | 5       | Keep Thought text from N recent steps; `-1` keeps all and `0` keeps none |
| --include_old_thought | False   | Legacy alias: True maps to `--num_recent_thoughts -1` when numeric flag is absent |
| --judge_full_history | False   | Ignored; judge, R-WoM judge and WebDreamer value always get the policy history |
| --sampling_profile   | auto    | Sampling hyperparameters profile (auto-detects from model)                                  |
| --zoom_in            | False   | 2-pass ReGround for all tasks                                                               |
| --zoom_in_category   | []      | 2-pass ReGround for specific domains (e.g. libreoffice_calc)                                |
| --num_actions | 3       | Number of candidate actions per step (K)                                                    |
| --dataset            | osworld | Benchmark dataset: `osworld` (evaluation_examples) or `scienceboard` (ScienceBoard/tasks/VM). `scienceboard` sets `allow_answer=True`, exposing `agent.answer(answer_text=...)`. |

### Per-run result directory

DesktopEnv splits evaluator artifact storage into two directories:

| Attribute         | Path                              | Purpose                                              | Shareable across runs? |
|-------------------|-----------------------------------|------------------------------------------------------|------------------------|
| `env.cache_dir`   | `cache/<namespace>/<task_id>/`    | Setup downloads + GT/cloud_file (content-addressed)  | Yes                    |
| `env.result_dir`  | `tmp/<run_id>/<task_id>/`         | VM-fetched result files (per-run agent artifacts)    | No — concurrent runs would collide |

`run_id` is read from the `OSWORLD_RUN_ID` env var (exported by the runner
from its resolved `run_name`). When unset, DesktopEnv auto-generates one
under `tmp/sessions/run_<time>_<pid>_<uuid>/`.

`get_cloud_file` stays on `cache_dir` so GT downloads remain shareable.
`get_vm_file` + all other getters that pull content out of the VM
(gimp/vscode/vlc/info/chrome cookies/history/downloads) write to
`result_dir`. `get_cache_file` checks `result_dir` first, then `cache_dir`,
so either source works for evaluator chains.

---

# LLM Sampling Hyperparameters

Central config: `mm_agents/gta1/sampling_params.py`

## Design Decisions (2026-03-30)

**Policy + R-WoM rollout → vendor-recommended defaults.**
Rationale: The model was tuned/validated at these settings. Policy benefits from
exploration (avoids action loops). R-WoM rollout is also generative — it imagines
future trajectories, so it needs sampling diversity.

**Judge + R-WoM judge → greedy (temperature=0).**
Rationale: Binary pass/fail or ranking is a strong, clear-cut signal. Literature
supports low/zero temperature for deterministic evaluation:

- MT-Bench (2023): GPT-4 judge at temp=0
- AlpacaEval 1.0 (2023): temp=0
- LiveBench (2024): temp=0
- "Demystifying LLM-as-a-Judge" (2025): stronger rewards → lower optimal temp
- "Can You Trust LLM Judgments?" (2025): temp=0 most self-consistent

Note: MLLM-as-a-Judge (2024) used temp 0.6–0.7 for VLM judges, but those were
open-ended scoring tasks, not binary/ranking. If we see degenerate judge outputs,
bump to 0.3 then 0.7.

## Per-Component Settings

### Qwen3-VL / Qwen3.5-VL (model card: temp=0.7, top_p=0.8, top_k=20, presence_penalty=1.5)

Qwen3.8 (`Qwen/Qwen3.8-27B-FP8`) is the Qwen3.5 architecture, so
`_detect_model_family` gives it the `qwen3.5-vl` profile.

### Note: Qwen3-VL-*-Instruct does NOT have thinking mode. Separate Thinking weights exist.

### Qwen3.8-27B (added 2026-09-10; family `qwen3.8` in `configs/hyperparams_decoding_profiles.yaml`)

Qwen3.8 has no `-VL` suffix and no 8B/32B sizes: the only dense checkpoint is
`Qwen/Qwen3.8-27B` (+ `-FP8`), natively multimodal, `model_type: qwen3_5`
(same hybrid Gated-DeltaNet architecture as Qwen3.5-27B, so vLLM >= 0.17 serves
it). Its model card's *instruct (non-thinking)* params are identical to the
Qwen3-VL row above, so the `qwen3.8` family reuses those anchors and only adds
`enable_thinking: false`. **Thinking is ON by default for Qwen3.5+/3.8**, and vLLM
ignores a top-level `enable_thinking` request field; the switch must travel as
`extra_body.chat_template_kwargs.enable_thinking=false`. `apply_enable_thinking`
in `mm_agents/gta1/sampling_params.py` does that for every call site (policy via
`LLMClient`, judge, R-WoM ranker, R-WoM world model, GT-rollout horizon policy
and GT judge). `None` (Qwen3-VL-Instruct) sends nothing, so those runs are
byte-identical to before. The Qwen3.8 policy server additionally serves with
`--default-chat-template-kwargs '{"enable_thinking": false}'` (server-wide
default, so bare requests such as run_gta.sh's readiness probes also get
instruct mode) and `--reasoning-parser qwen3` as a safety net; run_gta.sh's
probe sends `chat_template_kwargs.enable_thinking=false` too. Model-name detection: any policy
name containing `qwen3.8`/`qwen38` -> family `qwen3.8`; `run_gta.sh --model`
containing `3.8` -> `Qwen/Qwen3.8-27B-FP8` (`bf16` in the name -> BF16 repo).
History budget: `qwen3.8-27b` -> `max_image_history_pixels: 500000`
(`configs/hyperparams_mode_defaults.yaml`), the 32B-class budget, since the
27B shares one 80G GPU with the grounding server.


| Component        | Temperature | top_p | top_k | repetition_penalty | presence_penalty | max_tokens | Rationale                               |
| ---------------- | ----------- | ----- | ----- | ------------------ | ---------------- | ---------- | --------------------------------------- |
| Policy (planner) | 0.7         | 0.8   | 20    | 1.0                | 1.5              | 4096       | Vendor default; exploration for actions |
| R-WoM rollout    | 0.7         | 0.8   | 20    | 1.0                | 1.5              | 4096       | Generative rollout, same as policy      |
| Judge            | 0.0         | 1.0   | —     | 1.0                | 0.0              | 1024       | Greedy for reproducible evaluation      |
| R-WoM judge      | 0.0         | 1.0   | —     | 1.0                | 0.0              | 1024       | Greedy for deterministic ranking        |
| GT-Rollout judge | 0.0         | 1.0   | —     | 1.0                | 0.0              | 512        | Greedy; hardcoded in gt_rollout/judge.py, ignores --sampling_profile |
| Grounding        | 0.0         | 1.0   | —     | 1.0                | 0.0              | 4096       | Always greedy for coordinate extraction |


### Qwen2.5-VL-72B (model card: temp=0.7, top_p=0.8, top_k=20, repetition_penalty=1.05; no presence_penalty)


| Component        | Temperature | top_p | top_k | repetition_penalty | presence_penalty | max_tokens | Rationale                          |
| ---------------- | ----------- | ----- | ----- | ------------------ | ---------------- | ---------- | ---------------------------------- |
| Policy (planner) | 0.7         | 0.8   | 20    | 1.05               | 0.0              | 16384      | Vendor default                     |
| R-WoM rollout    | 0.7         | 0.8   | 20    | 1.05               | 0.0              | 16384      | Generative rollout, same as policy |
| Judge            | 0.0         | 1.0   | —     | 1.0                | 0.0              | 1024       | Greedy                             |
| R-WoM judge      | 0.0         | 1.0   | —     | 1.0                | 0.0              | 1024       | Greedy                             |
| GT-Rollout judge | 0.0         | 1.0   | —     | 1.0                | 0.0              | 512        | Greedy; hardcoded in gt_rollout/judge.py, ignores --sampling_profile |
| Grounding        | 0.0         | 1.0   | —     | 1.0                | 0.0              | 4096       | Always greedy                      |


Note: GTA1 upstream (Salesforce/GTA1-7B-2507) uses do_sample=False (greedy) for the grounding model. The planner/judge code is not open-sourced by the upstream repo (Yan98/GTA1 only contains the grounding model).

---

# Retry Prompts

## Overview

All prompt-level retries (policy parse + grounding) share a **single budget per step**:

```
MAX_RETRIES_PER_STEP = 5               # gta1_agent.py
remaining = MAX_RETRIES_PER_STEP - step_attempt
policy.generate_responses*(max_retries=remaining)
step_attempt += policy_retries_used     # consume from budget
# ... if grounding then fails, step_attempt++ again
```

So if policy burns 3 retries parsing, only 2 remain for grounding on that step.

Retries fall into two categories:
1. **Prompt-level retries** — append an error message to the conversation and re-query the LLM (policy, grounding). Shared budget = 5 per step.
2. **Transport-level retries** — silently retry the same HTTP request with exponential backoff (vLLM calls, judge API). Independent.

## Per-component retry diagram

```
┌─────────────────────────────────────────────────────────────────────────┐
│  POLICY (vanilla)  — policy.py generate_responses()                     │
│                                                                         │
│  [system] + [user history + screenshot]                                 │
│         │                                                               │
│         ▼                                                               │
│  LLM call (n responses) ──► validate each with ResponseParser.isvalid() │
│         │                                                               │
│    valid?─── yes ──► done                                               │
│         │                                                               │
│        no (retry < remaining budget, starts at MAX_RETRIES_PER_STEP=5)                                                   │
│         │                                                               │
│         ▼                                                               │
│  Append to messages:                                                    │
│  ┌─────────────────────────────────────────────────────────────┐        │
│  │ GTA1_RETRY_PROMPT:                                          │        │
│  │ "You didn't generate a valid format. Your response MUST     │        │
│  │  follow this exact order: {format instructions}             │        │
│  │  {AGENT_METHODS_LIST}                                       │        │
│  │  Error messages: {≤6 unique errors, ≤1200 chars total}"     │        │
│  │                                                             │        │
│  │ + "Do NOT repeat these invalid actions: {forbidden_actions}" │        │
│  └─────────────────────────────────────────────────────────────┘        │
│         │                                                               │
│         ▼                                                               │
│  Re-call LLM with extended messages ──► validate again                  │
│         │                                                               │
│  Exhausted (budget spent) ──► raises ValueError (step fails)               │
└─────────────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────────────┐
│  POLICY (single-call-K)  — policy.py generate_responses_single_call_k() │
│                                                                         │
│  [system] + [user history + screenshot]                                 │
│         │                                                               │
│         ▼                                                               │
│  LLM call (n=1) ──► parse_single_call_k_output() for K candidates      │
│         │                                                               │
│   parse OK? ─── yes ──► done                                            │
│         │                                                               │
│        no (retry < remaining budget, starts at MAX_RETRIES_PER_STEP=5)                                                   │
│         │                                                               │
│         ▼                                                               │
│  Append to messages:                                                    │
│  ┌─────────────────────────────────────────────────────────────┐        │
│  │ GTA1_SINGLE_CALL_K_RETRY_PROMPT:                            │        │
│  │ "You didn't generate a valid format for SINGLE-CALL K       │        │
│  │  PROPOSALS MODE. Your response MUST follow:                 │        │
│  │  Thought: ... / Action: ```code``` / Rationale: ...         │        │
│  │  {DELIMITER} between candidates                             │        │
│  │  {AGENT_METHODS_LIST}                                       │        │
│  │  Error messages: {parse errors}"                            │        │
│  └─────────────────────────────────────────────────────────────┘        │
│  Error messages are prefixed with (first listed = first in prompt):     │
│   - finish_reason=length → "Output hit the {max_tokens}-token limit     │
│     and was cut off. Keep the thought brief and each candidate short    │
│     (short formulas, no repeated literal text); still return the        │
│     required candidates."                                               │
│   - runaway repetition cut → "Output contained repetitive text …"       │
│         │                                                               │
│         ▼                                                               │
│  Re-call LLM ──► parse again                                            │
│         │                                                               │
│  Exhausted ──► return best partial actions (graceful degradation)        │
│             or raise ValueError if zero valid actions                    │
└─────────────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────────────┐
│  GROUNDING  — gta1_agent.py (shared retry budget with policy)           │
│                                                                         │
│  Policy output ──► assign_coordinates(obs, action)                      │
│         │                                                               │
│    success? ─── yes ──► execute action                                  │
│         │                                                               │
│        no (step_attempt < MAX_RETRIES_PER_STEP=5)                       │
│         │                                                               │
│         ▼  Classify error and build tailored feedback:                   │
│                                                                         │
│  ┌─── Missing description arg ──────────────────────────────────┐       │
│  │ "GROUNDING ERROR: Your action is missing the description     │       │
│  │  argument … agent.type() must include element_description,   │       │
│  │  agent.click() must include instruction …"                   │       │
│  └──────────────────────────────────────────────────────────────┘       │
│                                                                         │
│  ┌─── Element not found (attempt < 3) ──────────────────────────┐       │
│  │ "GROUNDING ERROR — ELEMENT NOT FOUND: {err}                  │       │
│  │  Do NOT retry the same action. Re-examine the screenshot     │       │
│  │  and choose a COMPLETELY DIFFERENT action."                   │       │
│  └──────────────────────────────────────────────────────────────┘       │
│                                                                         │
│  ┌─── Element not found (attempt ≥ 3, ESCALATION) ──────────────┐       │
│  │ "GROUNDING IMPOSSIBLE — cannot locate after {n} attempts.    │       │
│  │  You MUST use a COMPLETELY DIFFERENT approach:                │       │
│  │  agent.hotkey(), agent.type() into terminal,                 │       │
│  │  agent.hold_and_press(), or agent.open().                    │       │
│  │  Do NOT retry clicking the same element."                    │       │
│  └──────────────────────────────────────────────────────────────┘       │
│         │                                                               │
│         ▼                                                               │
│  Error appended to policy history ──► re-call policy ──► re-ground      │
│         │                                                               │
│  Exhausted (5 attempts) ──► return FAIL (step skipped)                  │
│                                                                         │
│  --preground_candidates: grounding runs on every candidate BEFORE the   │
│  judge; failures are dropped. All fail ──► regenerate with feedback;    │
│  exhausted ──► agent.wait(1.0), never FAIL.                             │
└─────────────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────────────┐
│  JUDGE / RANKER  — judge.py (transport-level only)                      │
│                                                                         │
│  [messages] ──► API call                                                │
│         │                                                               │
│    success? ─── yes ──► parse response ──► return selection              │
│         │                                                               │
│        no (retry ≤ 5, exponential backoff ×2, cap 32s)                  │
│         │                                                               │
│         ▼                                                               │
│  Silent retry: same messages, no prompt modification                    │
│         │                                                               │
│  Exhausted ──► return response[0] (first candidate as fallback)         │
└─────────────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────────────┐
│  vLLM TRANSPORT  — llm_client.py (policy + grounding calls)             │
│                                                                         │
│  API request ──► success? ──► return                                    │
│         │                                                               │
│        no (exponential backoff ×1.5, cap 60s, total VLLM_UNAVAILABLE_   │
│            TIMEOUT=600s)                                                │
│         │                                                               │
│         ▼                                                               │
│  Reconnect vLLM client ──► silent retry                                 │
│         │                                                               │
│  Exhausted (10 min) ──► policy: return [""] / grounding: raise          │
│                                                                         │
│  Special: 400 "maximum context length" ──► ERROR immediately (no retry) │
└─────────────────────────────────────────────────────────────────────────┘
```

## Summary table

| Component | Type | Max retries | Backoff | Retry prompt | On exhaustion |
|---|---|---|---|---|---|
| Policy (vanilla) | Prompt | shared 5/step | None | RETRY_PROMPT + errors + forbidden actions | ValueError |
| Policy (single-call-K) | Prompt | shared 5/step | None | SINGLE_CALL_K_RETRY_PROMPT + parse errors | Degrade to partial or ValueError |
| Grounding | Prompt (to policy) | shared 5/step | None | Tailored error → policy re-query (escalates at attempt 3) | FAIL (step skipped) |
| Judge / Judge | Transport | 5 | ×2, cap 32s | None (silent) | Return first candidate |
| vLLM transport | Transport | ~10 min timeout | ×1.5, cap 60s | None (silent) | [""] or raise |

## Key files

- `prompts.py`: GTA1_RETRY_PROMPT, GTA1_SINGLE_CALL_K_RETRY_PROMPT
- `policy.py`: generate_responses(), generate_responses_single_call_k()
- `gta1_agent.py`: grounding retry loop, GROUNDING_ESCALATION_THRESHOLD
- `llm_client.py`: call_llm(), _single_grounding_call() transport retries
- `judge.py`: _select_openai(), _select_vllm() transport retries

---

# Literature

- WebJudge (temperature=0)
- MLLM-as-a-Judge (temperature=0.4, top_p=0.2) — available as --sampling_profile qwen3-vl-mllm-judge
