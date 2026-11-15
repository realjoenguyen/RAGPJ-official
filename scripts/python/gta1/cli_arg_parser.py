"""Argument parser construction for run_multienv_gta1."""

from __future__ import annotations

import argparse

from eval_harness.benchmarks import normalize_benchmark_name


def _bool_arg(v: str) -> bool:
    """Accept True/False/1/0/yes/no (case-insensitive) for --flag BOOL args."""
    return v.lower() not in ("false", "0", "no")


def _int_or_float(s):
    return int(float(s))


def _positive_int(s: str) -> int:
    n = int(s)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {s}")
    return n


def _add_basic_args(parser: argparse.ArgumentParser) -> None:
    # environment config
    parser.add_argument("--path_to_vm", type=str, default=None)
    parser.add_argument(
        "--qga_bake",
        nargs="?",
        const="",
        default=argparse.SUPPRESS,
        metavar="QCOW2",
        help=(
            "Opt in to a separately baked qemu-guest-agent VM candidate. "
            "Pass its absolute qcow2 path, or set OSWORLD_QGA_BAKED_VM_PATH "
            "and pass the flag without a value. Without this flag, VM image "
            "selection and QEMU startup remain unchanged."
        ),
    )
    parser.add_argument(
        "--headless", action="store_true", help="Run in headless machine"
    )
    parser.add_argument(
        "--action_space", type=str, default="pyautogui", help="Action type"
    )
    parser.add_argument(
        "--observation_type",
        choices=["screenshot", "a11y_tree", "screenshot_a11y_tree", "som"],
        default="screenshot",
        help="Observation type",
    )
    parser.add_argument("--sleep_after_execution", type=float, default=5)
    parser.add_argument("--max_steps", type=int, default=argparse.SUPPRESS)
    parser.add_argument(
        "--dataset",
        type=normalize_benchmark_name,
        choices=["osworld", "scienceboard"],
        default="osworld",
        help=(
            "Benchmark: 'osworld' (default) loads evaluation_examples; "
            "'scienceboard' loads ScienceBoard/tasks/VM/<App>/*.json and runs "
            "tasks through ScienceBoardDesktopEnv."
        ),
    )
    parser.add_argument(
        "--sb_flat_max_steps",
        action="store_true",
        help=(
            "ScienceBoard: give every task --max_steps instead of its own "
            "\"steps\" budget from the task JSON (step-budget ablation)."
        ),
    )
    parser.add_argument(
        "--setup_only",
        action="store_true",
        help="Only run task setup (env.reset), capture post_setup.png, then tear down. Skips agent loop.",
    )

    # agent config
    parser.add_argument(
        "--test_config_base_dir", type=str, default="evaluation_examples"
    )

    # GTA1 planner proposal strategy
    parser.add_argument(
        "--num_actions",
        dest="n_proposed_actions",
        type=int,
        default=argparse.SUPPRESS,
        help="Number of proposed actions (K) to generate before selection (GTA1).",
    )
    parser.add_argument(
        "--planner_single_call_k",
        type=_bool_arg,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help="Generate K proposed actions in a single planner response (faster than "
        "sampling K responses). Default: True. Use --planner_single_call_k False to sample individually.",
    )
    parser.add_argument(
        "--adaptive_policy",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help="Allow the planner to return 1..K proposed actions when the next step is clear. "
        "Default: False, which requires exactly K proposed actions. "
        "Pass --adaptive_policy or --adaptive_policy True to enable.",
    )
    parser.add_argument(
        "--structured_output",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=None,
        metavar="BOOL",
        help="Use vLLM structured JSON decoding for GTA1 policy actions. "
        "Default: enabled unless GTA1_STRUCTURED_POLICY is set false. "
        "Pass --structured_output False to disable.",
    )
    parser.add_argument(
        "--planner_jitter_seconds",
        type=float,
        default=argparse.SUPPRESS,
        help="Optional delay (seconds) before each planner call; 0 = no delay. Used with num_envs>1 to stagger planner load.",
    )
    parser.add_argument(
        "--thought_in_history",
        type=_bool_arg,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help="Include Thought in history for past steps. Default: True. "
        "Use --thought_in_history False to omit.",
    )
    parser.add_argument(
        "--include_old_thought",
        type=_bool_arg,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help=(
            "Legacy compatibility alias. True maps to --num_recent_thoughts -1 "
            "when the numeric flag is absent; False maps to the default recent "
            "window."
        ),
    )
    parser.add_argument(
        "--num_recent_thoughts",
        type=int,
        default=argparse.SUPPRESS,
        help=(
            "Number of recent prior steps whose Thought text stays in history. "
            "Default: 5; -1 keeps all thoughts; 0 omits all prior thoughts. "
            "Actions remain for every prior step."
        ),
    )
    parser.add_argument(
        "--judge_full_history",
        type=_bool_arg,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help=(
            "Ignored: the judge, R-WoM judge, and WebDreamer value function "
            "always get the policy history. Kept so old args.json files parse."
        ),
    )
    parser.add_argument(
        "--max_image_history_length",
        type=int,
        default=argparse.SUPPRESS,
        help="Number of prior steps whose screenshots stay in policy/judge history (default: 5, from configs/hyperparams_mode_defaults.yaml).",
    )
    parser.add_argument(
        "--history_fold_size",
        type=int,
        default=argparse.SUPPRESS,
        help=(
            "Drop old history screenshots and thoughts this many steps at a time "
            "instead of one per step, so vLLM prefix caching reuses the previous "
            "step's prompt between folds (default: 4, from configs/hyperparams_mode_defaults.yaml; 0 = slide every step)."
        ),
    )
    parser.add_argument(
        "--split_role_prompts",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=True,
        metavar="BOOL",
        help=(
            "Ignored; kept so old scripts still parse. The policy and the judge "
            "always get system messages with only their own role text."
        ),
    )
    parser.add_argument(
        "--dedup_screenshots",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help=(
            "Replace duplicate screenshots inside each LLM prompt with a text "
            "reference to the first exact-match screenshot already shown in "
            "that same prompt. Default: True for all modes."
        ),
    )
    parser.add_argument(
        "--obs_caption",
        type=_bool_arg,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help="Parse observation captions from policy responses. Default: False (no captions).",
    )
    parser.add_argument(
        "--add_fail_done",
        "--add_done_fail",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Always add agent.fail() and agent.done() to proposed actions (when prompts no longer require them).",
    )
    parser.add_argument(
        "--preground_candidates",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help=(
            "Policy+judge modes: ground every candidate before the judge, drop "
            "candidates that fail grounding, and reuse the selected candidate's "
            "coordinates at commit. If all fail, regenerate candidates with the "
            "grounding errors; after the retry budget, wait instead of failing. "
            "Ignored by GT-rollout, which grounds candidates in its rollouts. "
            "Default: False."
        ),
    )


def _add_planner_args(parser: argparse.ArgumentParser) -> None:
    # Planner configuration
    parser.add_argument(
        "--planner_model",
        type=str,
        default="o3",
        help="Planner model identifier (e.g., 'o3', 'qwen', 'opencua') or full model name for vLLM (e.g., 'Qwen/Qwen2.5-VL-7B-Instruct', 'Qwen/Qwen3-VL-8B-Thinking' or 'xlangai/OpenCUA-7B')",
    )
    parser.add_argument(
        "--use_vllm_planner",
        action="store_true",
        help="Use vLLM for planner model instead of OpenAI API (for Qwen, OpenCUA, or any vLLM-served model)",
    )
    parser.add_argument(
        "--deepinfra",
        action="store_true",
        help="Use DeepInfra's OpenAI-compatible API for the planner. "
        "Sets --use_vllm_planner, defaults the base URL to "
        "https://api.deepinfra.com/v1/openai, and reads the API key from "
        "DEEPINFRA_API_KEY unless --vllm_planner_api_key is provided.",
    )
    parser.add_argument(
        "--vllm_auto_scale_down",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=False,
        metavar="BOOL",
        help="Enable vLLM queue-depth based scale-down of active workers. "
        "Default: disabled. Pass --vllm_auto_scale_down to enable.",
    )
    parser.add_argument(
        "--vllm_planner_base_url",
        type=str,
        default=None,
        help="vLLM server base URL for planner (e.g., http://localhost:8000/v1). Can also be set via VLLM_PLANNER_BASE_URL env var.",
    )
    parser.add_argument(
        "--vllm_planner_api_key",
        type=str,
        default=None,
        help="vLLM API key for planner (usually 'EMPTY' for local servers). Can also be set via VLLM_PLANNER_API_KEY env var.",
    )
    parser.add_argument(
        "--judge_seperate_vllm",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Use a separate vLLM server for the judge (selection) LLM; default port 8003. Set VLLM_JUDGE_BASE_URL or pass --vllm_judge_base_url to override.",
    )
    parser.add_argument(
        "--vllm_judge_base_url",
        type=str,
        default=None,
        help="vLLM server base URL for judge/selection (e.g., http://localhost:8003/v1). Defaults to http://localhost:8003/v1 when --judge_seperate_vllm is set.",
    )
    parser.add_argument(
        "--vllm_judge_api_key",
        type=str,
        default=None,
        help="vLLM API key for judge (usually 'EMPTY' for local servers). Can also be set via VLLM_JUDGE_API_KEY env var.",
    )
    parser.add_argument(
        "--judge_model",
        type=str,
        default=None,
        help="Model name for judge vLLM (defaults to planner model). Can also be set via GTA1_JUDGE_MODEL_NAME env var.",
    )


def _add_task_mode_args(parser: argparse.ArgumentParser) -> None:
    # example config
    parser.add_argument("--domain", type=str, default="all")
    parser.add_argument(
        "--task_id",
        type=str,
        default=None,
        help="Run only this task. Format: domain/task_id (e.g. chrome/9656a811-9b5b-4ddf-99c7-5117bcef0626). Overrides --domain for that single task.",
    )
    parser.add_argument(
        "--task_ids",
        nargs="+",
        default=None,
        help="Task-id selection list. Accepts one or more text files (one bare task id or domain/task_id per line) and/or comma-separated inline ids. Duplicate ids across all inputs are deduplicated. Normally runs only these tasks; with --resume, this becomes a force-rerun set and unfinished tasks from the resumed run are still included.",
    )
    parser.add_argument(
        "--force_rerun_task",
        action="store_true",
        help="With --task_id or --task_ids (and optionally --resume): remove existing result artifacts for the selected task(s) so they are rerun. Without this, resume only runs tasks that are still unfinished. On resume, each task selection is force-rerun at most once per run (tracked in <run_dir>/force_rerun_done.json; delete that file to force the same selection again).",
    )
    parser.add_argument(
        "--resume_fail",
        action="store_true",
        help="With --resume: also rerun tasks that failed (result=0.0) or errored, not just unfinished tasks.",
    )
    parser.add_argument(
        "--test_all_meta_path", type=str, default="evaluation_examples/test_all.json"
    )
    parser.add_argument(
        "--rag_policy",
        action="store_true",
        help="Put task tutorial into policy (use with --policy_only or --policy_judge).",
    )
    parser.add_argument(
        "--rag_judge",
        action="store_true",
        help="Put task tutorial into judge/ranker (implies --policy_judge except in --rwom).",
    )
    parser.add_argument(
        "--tutorial_model",
        type=str,
        # "" not None: a None default makes the batch expander coerce a
        # numeric-looking label to int, which then never matches args.json.
        default="",
        help=(
            "Label for the tutorial set in use, named after the model that "
            "wrote most of it (e.g. gemini_3.8_flash: tutorial_scienceboard/ "
            "from deb1df7c, 137 Gemini tutorials plus 32 older ones kept; "
            "gemini_3.8_flash_v3: all from gemini-3.8-flash, celestia/C-03 "
            "since 1316ac1d; no human tutorials). It "
            "does not change which tutorials load; it is recorded in args.json "
            "so --nums and resume only match runs on the same tutorial set."
        ),
    )
    parser.add_argument(
        "--policy_judge",
        action="store_true",
        help="Vanilla policy + judge (no tutorial by default). Use with --rag_judge and/or --rag_policy.",
    )
    parser.add_argument(
        "--vanilla_policy_judge",
        action="store_true",
        help="With --gt_rollout or --rwom, keep rollout mode and policy-judge selection but disable tutorial/RAG prompts.",
    )
    parser.add_argument(
        "--policy_only",
        "--vannila",
        "--vanilla",
        dest="policy_only",
        action="store_true",
        help="Planner-only mode: no judge/ranker. Alias: --vannila, --vanilla.",
    )
    parser.add_argument(
        "--rwom",
        action="store_true",
        help="Use R-WoM agent (policy proposals + world-model rollouts + listwise ranking). "
        "Automatically enables judge-side tutorial evidence.",
    )
    parser.add_argument(
        "--webdreamer",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=False,
        metavar="BOOL",
        help="WebDreamer baseline (no tutorial): policy candidates scored by "
        "world-model imagination + sampled value function, argmax selection. "
        "--rollout_horizon sets the planning horizon H (default 1).",
    )
    parser.add_argument(
        "--webdreamer_value_samples",
        type=_positive_int,
        default=10,
        help="WebDreamer value-function samples per simulation (default 10, "
        "upstream's n). 3 simulations x 10 samples cost ~39k judge tokens "
        "per step; 3 cuts that to ~25k.",
    )
    parser.add_argument(
        "--sampling_profile",
        type=str,
        default=argparse.SUPPRESS,
        help="Sampling hyperparameter profile from sampling_params.py. "
        "'auto' detects from --planner_model. "
        "Explicit: qwen3-vl, qwen2.5-vl, qwen3-vl-mllm-judge, etc. "
        "When set, overrides temperature/top_p/etc for all components. "
        "Runs without this flag use legacy hardcoded defaults.",
    )
    parser.add_argument(
        "--gt_rollout",
        action="store_true",
        help="Use ground-truth rollout agent: executes each candidate action on the real VM via QEMU savevm/loadvm, "
        "captures actual next-state screenshots, and feeds them to a judge. "
        "Requires singularity provider. Sets ENABLE_SNAPSHOTS=1, "
        "RAM_SIZE=GT_ROLLOUT_RAM_SIZE, and CPU_CORES=2 when unset.",
    )
    parser.add_argument(
        "--parallel_rollout",
        action="store_true",
        default=argparse.SUPPRESS,
        help="With --gt_rollout, execute candidate rollouts on parallel cloned VMs. "
        "Uses warm VM pooling with /dev/shm-backed rollout snapshots; the K VMs "
        "load isolated per-candidate vmstate copies concurrently. run_gta.sh's "
        "memory preflight charges those copies and fails the launch when the "
        "/dev/shm config doesn't fit — reduce the local env count. Defaults "
        "live in configs/hyperparams_mode_defaults.yaml. Pass "
        "--gt_rollout_warm_pool False to force cold parallel rollouts. Without "
        "this flag, GT rollout uses the serial savevm/loadvm path.",
    )
    parser.add_argument(
        "--parallel_rollout_max_ram",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Deprecated alias for --parallel_rollout (the /dev/shm rollout "
        "snapshot config it used to opt into is now always required).",
    )
    parser.add_argument(
        "--gt_rollout_save_init_state",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=None,
        metavar="BOOL",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_qmp_snapshots",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=None,
        metavar="BOOL",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_auto_stagger_seconds",
        type=float,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_warm_pool",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=None,
        metavar="BOOL",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_vmstate_load_stagger_s",
        type=float,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_serial_vmstate_load",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=None,
        metavar="BOOL",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_concurrent_vmstate_load",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=None,
        metavar="BOOL",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_vmstate_copies",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_vmstate_copy_base",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_qmp_vmstate_shm",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=None,
        metavar="BOOL",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_qmp_vmstate_size",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--gt_rollout_qmp_snapshot_vmstate_device",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--singularity_local_overlay_base",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--rollout_horizon",
        type=int,
        help="Rollout horizon per candidate. For --gt_rollout, omitted means 1 "
        "(execute action, screenshot, judge); H>1 repeats policy/action/screenshot "
        "in serial mode unless --parallel_rollout is set. For --rwom, omitted "
        "means env RWOM_ROLLOUT_STEPS or 3. For --webdreamer, the planning "
        "horizon H = predicted states per simulation (default 1).",
    )
    parser.add_argument(
        "--fast_screenshot",
        type=lambda x: x.lower() not in ("false", "0", "no"),
        nargs="?",
        const=True,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help="Use fast JPEG screenshot path for GT-Rollout (mss + JPEG q=70, ~60ms vs ~700ms). "
        "On by default. Pass --fast_screenshot False to use legacy PNG path. "
        "Also overridable via GT_FAST_SCREENSHOT=0.",
    )
    parser.add_argument(
        "--adaptive_settle_per_step",
        type=_bool_arg,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help="Use adaptive settle (dhash pixel-stability poll) instead of a fixed "
        "time.sleep after each action. Applies to env.step (main VM) and, under "
        "--gt_rollout, to each candidate's post-action settle — keeps live and "
        "rollout captures symmetric so STATE1 hash comparisons don't fire spuriously "
        "on lazy-rendered GTK dialogs (e.g. GIMP Export Image). "
        "Default: True. Use --adaptive_settle_per_step False to fall back to fixed sleeps.",
    )
    parser.add_argument(
        "--adaptive_settle_setup",
        type=_bool_arg,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help="Use adaptive settle (dhash poll) after the initial task setup completes, "
        "replacing the flat post-setup sleep. Default: True.",
    )
    parser.add_argument(
        "--adaptive_settle_post_task",
        type=_bool_arg,
        default=argparse.SUPPRESS,
        metavar="BOOL",
        help="Use adaptive settle (dhash poll) after the task ends before "
        "evaluation, replacing the runner-level flat sleep. Default: True.",
    )
    parser.add_argument(
        "--reuse_actions_from",
        type=str,
        default=None,
        help="Reuse proposed actions and grounded actions from a previous run_id. "
        "By default this is strict replay: when cached reuse data runs out, the task errors instead of calling live planner/grounding. "
        "Use with --task_ids to select which tasks to replay. "
        "Example: --reuse_actions_from 2026_04_09@224233_gpu-node10",
    )
    parser.add_argument(
        "--reuse_actions_allow_live_fallback",
        action="store_true",
        help="Allow --reuse_actions_from to fall back to live planner/grounding when cached replay data is missing or exhausted. "
        "Default is strict reuse with no live fallback.",
    )
    parser.add_argument(
        "--fix_parse_error_rwom",
        action="store_true",
        help="When used with --rwom and --resume, re-run tutorial tasks that either (a) are unfinished or (b) have R-WoM ranking parse errors in any step for the given run_id.",
    )
    parser.add_argument(
        "--tutorial_csv",
        type=str,
        default="url_by_category_all.csv",
        help="CSV with category,task_id,task_instruction,url for --rag_policy/--rag_judge tutorial lookup (default: url_by_category_all.csv).",
    )
    parser.add_argument(
        "--tutorial_osworld_dir",
        "--tutorial_firecrawl_dir",
        dest="tutorial_osworld_dir",
        type=str,
        default="OSTutorial/human",
        help="Root dir of OSWorld tutorials (default: OSTutorial/human; the old tutorial_osworld name is still accepted). The old --tutorial_firecrawl_dir flag is accepted as an alias.",
    )
    parser.add_argument(
        "--ai_tutorials",
        "--ai-tutorials",
        dest="ai_tutorials",
        action="store_true",
        help="Use AI-generated OSWorld tutorials. When the tutorial root is left at the default, this switches --tutorial_osworld_dir to OSTutorial/gemini.",
    )
    parser.add_argument(
        "--ai_tutorials_for_human_tutorial_tasks",
        "--ai-tutorials-for-human-tutorial-tasks",
        dest="ai_tutorials_for_human_tutorial_tasks",
        action="store_true",
        help="Shortcut for --ai_tutorials --task_ids OSTutorial/task_lists/tasks_with_human_tutorials.txt.",
    )
    parser.add_argument(
        "--retrieved_context_jsonl",
        type=str,
        default="",
        help="JSONL of retrieved tutorial context, one row per task. "
        "When set, --rag_policy/--rag_judge use retrieved context before falling "
        "back to the static tutorial CSV lookup.",
    )
    parser.add_argument(
        "--retrieved_context_max_images",
        type=int,
        default=argparse.SUPPRESS,
        help="Max image paths loaded per task from --retrieved_context_jsonl. "
        "Use -1 for no limit.",
    )


def _add_runtime_args(parser: argparse.ArgumentParser) -> None:
    # logging related
    parser.add_argument("--result_dir", type=str, default="./results/OSWorld")
    parser.add_argument(
        "--num_envs",
        type=int,
        default=1,
        help="Number of environments to run in parallel",
    )
    parser.add_argument(
        "--stagger_start_seconds",
        type=float,
        default=0,
        help="Delay in seconds between starting each worker (e.g. 5). Use with num_envs>1 to phase workers so planner/judge/grounding GPUs stay busy concurrently instead of all workers hitting the same stage at once.",
    )
    parser.add_argument(
        "--log_level",
        type=str,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="INFO",
        help="Set the logging level",
    )
    # aws config
    parser.add_argument(
        "--region", type=str, default="us-west-2", help="AWS region for the VM"
    )
    parser.add_argument(
        "--provider_name",
        type=str,
        default="aws",
        choices=["aws", "virtualbox", "vmware", "docker", "azure", "singularity"],
        help="Provider name",
    )
    parser.add_argument(
        "--providers",
        nargs="+",
        default=None,
        help="Mixed provider spec. Format: provider1:count1 provider2:count2. "
        "E.g. --providers singularity:30 docker:10. "
        "Overrides --provider_name and --num_envs.",
    )
    parser.add_argument(
        "--singularity_hosts",
        nargs="+",
        default=None,
        help="Per-host singularity worker specs. Format: host1:count1 host2:count2. "
        "E.g. --singularity_hosts local:10 vmhost1:10. "
        "Each host gets its own port range and env vars. "
        "Used with --providers when host shorthand (local:10) maps to singularity.",
    )
    parser.add_argument(
        "--client_password",
        type=str,
        default="osworld-public-evaluation",
        help="Client password",
    )
    parser.add_argument("--screen_width", type=int, default=1920, help="Screen width")
    parser.add_argument("--screen_height", type=int, default=1080, help="Screen height")
    parser.add_argument(
        "--max_runtime_hours",
        type=float,
        default=12,
        help="Maximum runtime in hours. The script will gracefully terminate after this time limit. If not set, the default is 12 hours.",
    )
    parser.add_argument(
        "--resume",
        type=str,
        default=None,
        help="Resume an existing run: use this run_id (e.g. 2026_01_30@123456) and run only tasks that do not yet have a successful non-ERROR result.txt. ERROR tasks rerun automatically. Use same action_space, observation_type, result_dir, and model as the original run.",
    )
    parser.add_argument(
        "--policy_overwrite",
        action="store_true",
        default=False,
        help="With --resume, allow the live policy/planner model name to differ from the original run by symlinking completed tasks from the original run into the new policy result directory.",
    )
    parser.add_argument(
        "--webp",
        action="store_true",
        default=True,
        help=(
            "Use WebP for model-bound screenshots (quality=98) and persisted "
            "GT-rollout screenshots (quality=95 by default). Smaller payload "
            "with no visible quality loss."
        ),
    )

    parser.add_argument(
        "--max_image_pixels",
        type=_int_or_float,
        default=1e6,
        help=(
            "Cap current screenshots for policy/judge/R-WoM/GT-rollout prompts "
            "(default: 1e6). Also caps RAG tutorial images and saved step/final "
            "screenshots; persisted GT-rollout artifacts stay full resolution. "
            "Historical screenshots use --max_image_history_pixels. Grounding "
            "stays full resolution unless --max_image_pixels_grounding is set."
        ),
    )
    parser.add_argument(
        "--max_image_history_pixels",
        type=_int_or_float,
        default=1e6,
        help=(
            "Cap prior-step screenshots in policy, judge, RAG, R-WoM judge, "
            "and GT-rollout history (default: 1e6). Current and candidate-result "
            "screenshots keep --max_image_pixels. With --adaptive_max_pixels, "
            "this is the cap used for steps judged 'changed' from the prior step; "
            "--max_image_history_pixels_static caps 'unchanged' steps instead."
        ),
    )
    parser.add_argument(
        "--adaptive_max_pixels",
        dest="adaptive_history_pixels",
        type=_bool_arg,
        nargs="?",
        const=True,
        default=False,
        metavar="BOOL",
        help=(
            "Pick each history screenshot's pixel cap by comparing it to the "
            "prior step's screenshot: unchanged screens use "
            "--max_image_history_pixels_static, changed screens use "
            "--max_image_history_pixels. Default: False (flat "
            "--max_image_history_pixels for all history steps). Pass "
            "--adaptive_max_pixels to enable."
        ),
    )
    parser.add_argument(
        "--max_image_history_pixels_static",
        type=_int_or_float,
        default=None,
        help=(
            "Pixel cap for history screenshots judged unchanged from the prior "
            "step; only used when --adaptive_max_pixels is enabled. Default: "
            "half of --max_image_history_pixels, so an unchanged step never "
            "gets more pixels than a changed one."
        ),
    )
    parser.add_argument(
        "--max_image_pixels_grounding",
        type=_int_or_float,
        default=None,
        help="Cap screenshot pixels for grounding model. Default: no cap (full res). Set to match --max_image_pixels to save tokens on grounding too.",
    )
    parser.add_argument(
        "--zoom_in",
        action="store_true",
        default=False,
        help="Enable zoom-in (ReGround) for ALL tasks: 2-pass grounding strategy.",
    )
    parser.add_argument(
        "--debug_no_images",
        action="store_true",
        help="Do not send images to planner/judge (text placeholders only). For debugging vLLM response. Or set GTA1_DEBUG_IMAGES=0.",
    )
    parser.add_argument(
        "--print_prompts",
        action="store_true",
        help="Log planner/judge/grounding prompts (unfolded) to logs/normal-<datetime>_prompts.log. Independent of debug mode.",
    )
    parser.add_argument(
        "--overlap_post_task",
        action="store_true",
        default=False,
        help="When a task is done, start the next task immediately on a new instance; evaluation and recording run in background.",
    )
    parser.add_argument(
        "--ignore_googledrive",
        type=_bool_arg,
        default=True,
        metavar="BOOL",
        help="Skip Google Drive tasks (default: True). Use --ignore_googledrive False to include them.",
    )
    parser.add_argument(
        "--skip_proxy_tasks",
        action="store_true",
        default=False,
        help='Skip tasks with "proxy": true in their example JSON. Useful for runs where '
        "the DataImpulse proxy pipeline is unavailable or you want to avoid tinyproxy setup "
        "overhead on bot-protected sites.",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run end-to-end evaluation on the benchmark"
    )

    _add_basic_args(parser)

    _add_planner_args(parser)

    _add_task_mode_args(parser)

    _add_runtime_args(parser)

    return parser
