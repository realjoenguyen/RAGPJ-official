"""
The code is mainly based on:
- Jedi https://github.com/xlang-ai/OSWorld/blob/main/mm_agents/jedi_7b_agent.py
- AgentS2 https://github.com/simular-ai/Agent-S
"""

import json
import logging
import os
import random
import time

# from mm_agents.prompts import (
#     GTA1_PLANNER_SYSTEM_PROMPT,
#     GTA1_GROUNDING_SYSTEM_PROMPT,
#     GTA1_JUDGE_SYSTEM_PROMPT,
# )
from mm_agents.gta1.OSWorldACI import OSWorldACI
from mm_agents.gta1.components.message_builder import (
    MessageBuilder,
    resolve_num_recent_thoughts,
)
from mm_agents.gta1.components.response_parser import (
    ResponseParser,
    extract_answer_from_response,
)
from mm_agents.gta1.components.llm_client import LLMClient, resolve_model_from_vllm
from mm_agents.gta1.components.policy import Policy
from mm_agents.gta1.components.judge import Judge
from mm_agents.gta1.agent_helpers import (
    DEFAULT_TASK_PROMPT_MAX_STEPS,
    build_history_content as _build_history_content_impl,
    build_policy_messages as _build_policy_messages_impl,
    build_policy_tutorial_parts as _build_policy_tutorial_parts_impl,
    ensure_fail_done_among_proposals as _ensure_fail_done_among_proposals_impl,
    log_prompts_if_debug as _log_prompts_if_debug_impl,
    select_candidate as _select_candidate_impl,
)
from mm_agents.gta1 import step_helpers as _step_helpers
from mm_agents.gta1.step_helpers import (
    GTA1_MODEL_NAME,
    GTA1_SERVICE_URL,
    MAX_GROUNDING_DESCRIPTION_REGENS,
    MAX_RETRIES_PER_STEP,
    _StepRetryError,
    _append_retry_message as _append_retry_message_impl,
    _apply_client_password as _apply_client_password_impl,
    _build_judge_history_entries as _build_judge_history_entries_impl,
    _build_proposed_actions as _build_proposed_actions_impl,
    _build_step_failure_output as _build_step_failure_output_impl,
    _build_step_success_output as _build_step_success_output_impl,
    _extract_attempt_action as _extract_attempt_action_impl,
    _finalize_step_state as _finalize_step_state_impl,
    _ground_validate_execute as _ground_validate_execute_impl,
    _handle_retry_exhaustion as _handle_retry_exhaustion_impl,
    _init_step_token_refs as _init_step_token_refs_impl,
    _invoke_policy as _invoke_policy_impl,
    _run_candidate_selection as _run_candidate_selection_impl,
    grounding_retry_action_error,
    is_done_action,
    parse_done_check_failure,
    repeated_step_retry_action_error,
    _run_grounding as _run_grounding_impl,
    _sync_token_refs as _sync_token_refs_impl,
    _validate_grounded_plan_code as _validate_grounded_plan_code_impl,
)
from mm_agents.gta1.utils.parsing_utils import (
    extract_first_agent_function,
    fix_quotes_in_function_string,
)
from mm_agents.gta1.prompt_grounding import (
    GROUNDING_MISSING_DESCRIPTION_ERROR,
    GROUNDING_ELEMENT_NOT_FOUND_ERROR,
    GROUNDING_NO_COORDS_ERROR,
)
from mm_agents.gta1.utils.image_utils import (
    encode_screenshot_canonical,
    get_resize_factor,
)
from mm_agents.gta1.utils.prompt_screenshot_dedupe import (
    prompt_screenshot_dedupe_enabled,
    set_prompt_screenshot_dedupe_enabled,
)
from mm_agents.gta1.sampling_params import (
    DEFAULT_POLICY_TEMPERATURE,
    DEFAULT_POLICY_TOP_P,
    DEFAULT_POLICY_MAX_TOKENS,
    DEFAULT_JUDGE_TEMPERATURE,
)

from typing import Dict, List, Optional

logger = logging.getLogger("desktopenv.agent")
# agent = None  # Global agent instance (initialized after OSWorldACI is defined; used by eval(plan_code))

# Configuration Constants
MAX_IMAGE_HISTORY_LENGTH = 2
NUM_PROPOSED_ACTIONS = 3
MAX_RETRY_TIMES = 20
DEFAULT_BATCH_SIZE = 8
# Total retry budget per step, shared across policy extraction and grounding failures.
# MAX_RETRIES_PER_STEP, GROUNDING_ESCALATION_THRESHOLD, and GTA1 service env
# defaults are provided by step_helpers so predict() and its bound helpers share them.
DEFAULT_MAX_PIXELS = 1000000000000
OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_SELECTION_MODEL = "o3"
# Removed: TEMPERATURE_FOR_POLICY — now in sampling_params.py as DEFAULT_POLICY_TEMPERATURE
# Environment Variables
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", None)
GTA1_API_KEY = os.environ.get("GTA1_API_KEY", None)
proxies = None  # Your proxies


def _dp_rank_headers(dp_size_env: str, worker_index: Optional[int]):
    """Pin a worker to one data-parallel replica of a vLLM server.

    vLLM balances DP replicas by load, not prefix, so step t+1 would otherwise
    miss the prefix cache step t left on another replica. dp_size_env holds the
    server's --data-parallel-size; unset or 1 sends no header.
    """
    # ponytail: ppid offset spreads concurrent runs; runs can still collide.
    dp_size = int(os.environ.get(dp_size_env) or 1)
    if dp_size <= 1 or worker_index is None:
        return None
    return {"X-data-parallel-rank": str((os.getppid() + worker_index) % dp_size)}


def _should_auto_resolve_vllm_model(base_url: Optional[str]) -> bool:
    """Only auto-resolve single-model vLLM endpoints, not multi-model APIs."""
    normalized = (base_url or "").strip().lower()
    if not normalized:
        return False
    return "api.deepinfra.com" not in normalized


def agent_action(func):
    func.is_agent_action = True
    return func


# UBUNTU_APP_SETUP imported from utils.parsing_utils


# Initialize a default global agent for eval(plan_code) usage.
# GTA1Agent.__init__/reset will overwrite this with the instance-specific agent.
agent = OSWorldACI(platform="linux")


# call_llm_safe imported from utils.llm_utils
# parse_single_code_from_string imported from utils.parsing_utils


# Global agent instance removed - now created per GTA1Agent instance


class GTA1Agent:
    """
    class based on https://github.com/xlang-ai/OSWorld/blob/main/mm_agents/jedi_7b_agent.py
    """

    def __init__(
        self,
        platform="ubuntu",
        policy_model="o3",
        max_tokens=DEFAULT_POLICY_MAX_TOKENS,
        top_p=DEFAULT_POLICY_TOP_P,
        temperature=DEFAULT_POLICY_TEMPERATURE,
        action_space="pyautogui",
        observation_type="screenshot",
        max_steps=100,
        max_image_history_length=MAX_IMAGE_HISTORY_LENGTH,
        n_proposed_actions=NUM_PROPOSED_ACTIONS,
        client_password="password",
        use_vllm_policy=False,
        vllm_policy_base_url=None,
        vllm_policy_api_key=None,
        vllm_judge_base_url=None,
        vllm_judge_api_key=None,
        judge_model=None,
        policy_jitter_seconds: Optional[float] = None,
        policy_worker_index: Optional[int] = None,
        policy_num_workers: Optional[int] = None,
        policy_single_call_k: bool = True,
        adaptive_policy: bool = False,
        thought_in_history: bool = True,
        include_old_thought: bool = False,
        num_recent_thoughts: Optional[int] = None,
        add_fail_done: bool = False,
        preground_candidates: bool = False,
        vannila: bool = False,
        use_webp: bool = False,
        max_image_pixels: Optional[int] = None,
        max_image_history_pixels: Optional[int] = 200_000,
        adaptive_history_pixels: bool = False,
        max_image_history_pixels_static: Optional[int] = None,
        max_image_pixels_grounding: Optional[int] = None,
        zoom_in: bool = False,
        prompts_log_path: Optional[str] = None,
        debug_no_images: bool = False,
        sampling_profile: Optional[str] = None,
        judge_full_history: bool = False,
        obs_caption: bool = False,
        dedup_screenshots: Optional[bool] = None,
        allow_answer: bool = False,
        history_fold_size: int = 0,
    ):
        # Skip sending images to policy/judge (text placeholders only). For debugging vLLM response.
        debug_images = os.environ.get("GTA1_DEBUG_IMAGES")
        debug_images_disabled = (
            debug_images is not None
            and debug_images.strip().lower() in ("0", "false", "no", "off", "n")
        )
        self.debug_no_images = debug_no_images or (debug_images_disabled)
        if self.debug_no_images and logger:
            logger.warning(
                "GTA1 debug_no_images=True: policy/judge will receive text placeholders only (no images)."
            )
        self.logger = logger
        self.prompts_log_path = prompts_log_path
        self.platform = platform
        self.use_webp = use_webp
        self._screenshot_mime = "image/webp" if use_webp else "image/png"
        self.max_image_pixels = (
            int(max_image_pixels)
            if max_image_pixels is not None
            else DEFAULT_MAX_PIXELS
        )
        self.max_image_history_pixels = (
            int(max_image_history_pixels)
            if max_image_history_pixels is not None
            else self.max_image_pixels
        )
        self.adaptive_history_pixels = bool(adaptive_history_pixels)
        self.max_image_history_pixels_static = (
            int(max_image_history_pixels_static)
            if max_image_history_pixels_static is not None
            # Default: half of the (possibly model-tuned) changed-tier budget,
            # so an unchanged step never gets *more* pixels than a changed one.
            else max(1, self.max_image_history_pixels // 2)
        )
        # Grounding uses full res by default (DEFAULT_MAX_PIXELS); prompt history
        # uses max_image_history_pixels and current screenshots use max_image_pixels.
        self.max_image_pixels_grounding = (
            int(max_image_pixels_grounding)
            if max_image_pixels_grounding is not None
            else DEFAULT_MAX_PIXELS
        )
        self.zoom_in = zoom_in
        self.max_tokens = max_tokens
        self.top_p = top_p
        self.temperature = temperature
        self.policy_model = policy_model
        self.sampling_profile = sampling_profile
        self._configure_sampling_profile(sampling_profile)
        self.client_password = client_password
        self.action_space = action_space
        self.observation_type = observation_type
        assert action_space in ["pyautogui"], "Invalid action space"
        assert observation_type in ["screenshot"], "Invalid observation type"
        self.obs_caption = obs_caption
        self.dedup_screenshots = (
            prompt_screenshot_dedupe_enabled()
            if dedup_screenshots is None
            else bool(dedup_screenshots)
        )
        set_prompt_screenshot_dedupe_enabled(self.dedup_screenshots)
        self.thoughts = []
        self.actions = []
        self.observations = []
        self.observation_captions = []
        self.judge_rag_context: Optional[str] = None
        self.judge_rag_image_paths: Optional[List[str]] = None
        self.judge_rag_parts: Optional[List[Dict]] = None
        self.policy_rag_context: Optional[str] = None
        self.policy_rag_image_paths: Optional[List[str]] = None
        self.policy_rag_parts: Optional[List[Dict]] = None
        self.max_steps = max_steps
        # False lets the last step take a normal action (ScienceBoard scores the
        # final state, so a forced DONE/FAIL there wastes a step).
        self.final_step_terminal_only = True
        self.current_step = 1
        self.max_image_history_length = max_image_history_length
        self.history_fold_size = history_fold_size
        self.vannila = bool(vannila)
        self.num_needed_proposed_actions = 1 if self.vannila else n_proposed_actions
        self.policy_single_call_k = False if self.vannila else policy_single_call_k
        self.adaptive_policy = False if self.vannila else bool(adaptive_policy)
        self.thought_in_history = thought_in_history
        self.num_recent_thoughts = resolve_num_recent_thoughts(
            num_recent_thoughts,
            include_old_thought=include_old_thought,
        )
        self.include_old_thought = self.num_recent_thoughts == -1
        self.judge_full_history = judge_full_history
        # Policy-only vanilla mode never routes through judge, so add_fail_done is irrelevant.
        self.add_fail_done = False if self.vannila else add_fail_done
        # Ground every candidate before the judge and drop the ones that fail
        # (GT-rollout already does this through its rollouts).
        self.preground_candidates = bool(preground_candidates) and not self.vannila
        self._preground_coords = None
        self.allow_answer = bool(allow_answer)
        self.task_result_dir: Optional[str] = None
        self.task_prompt_max_steps: int = DEFAULT_TASK_PROMPT_MAX_STEPS
        self._task_prompt_sections_written: set[tuple[str, int]] = set()

        # Delimiter used when policy_single_call_k=True
        self._policy_candidate_delim = "===CANDIDATE==="

        # vLLM support for policy
        self.use_vllm_policy = use_vllm_policy
        self.vllm_policy_base_url = (
            vllm_policy_base_url
            or os.environ.get("VLLM_POLICY_BASE_URL")
            or os.environ.get("VLLM_PLANNER_BASE_URL")
        )
        self.vllm_policy_api_key = (
            vllm_policy_api_key
            or os.environ.get("VLLM_POLICY_API_KEY", "EMPTY")
            or os.environ.get("VLLM_PLANNER_API_KEY", "EMPTY")
        )

        if self.use_vllm_policy:
            if not self.vllm_policy_base_url:
                raise ValueError(
                    "vllm_policy_base_url must be provided when use_vllm_policy=True. "
                    "Set it via vllm_policy_base_url parameter or VLLM_POLICY_BASE_URL (or VLLM_PLANNER_BASE_URL) environment variable."
                )
            # The judge reuses this client when it has no server of its own.
            self.vllm_policy_client = self._create_openai_client(
                self.vllm_policy_base_url,
                self.vllm_policy_api_key,
                default_headers=_dp_rank_headers(
                    "GTA1_POLICY_DP_SIZE", policy_worker_index
                ),
            )
            # Auto-resolve policy model name from the vLLM server if not explicitly set
            resolved = (
                resolve_model_from_vllm(self.vllm_policy_base_url)
                if _should_auto_resolve_vllm_model(self.vllm_policy_base_url)
                else None
            )
            if resolved and self.policy_model != resolved:
                logger.info(
                    "Policy model auto-resolved: %s -> %s (from vLLM server)",
                    self.policy_model,
                    resolved,
                )
                self.policy_model = resolved
        else:
            self.vllm_policy_client = None

        # Separate vLLM for judge (selection) LLM - optional; when set, judge uses its own server
        self.vllm_judge_base_url = vllm_judge_base_url or os.environ.get(
            "VLLM_JUDGE_BASE_URL"
        )
        self.vllm_judge_api_key = vllm_judge_api_key or os.environ.get(
            "VLLM_JUDGE_API_KEY", "EMPTY"
        )
        self.judge_model = judge_model or os.environ.get(
            "GTA1_JUDGE_MODEL_NAME", self.policy_model
        )
        # Per-step jitter before policy call to avoid all workers hitting policy at once
        _jitter = os.environ.get("GTA1_POLICY_JITTER_SECONDS") or os.environ.get(
            "GTA1_PLANNER_JITTER_SECONDS"
        )
        self.policy_jitter_seconds = float(
            policy_jitter_seconds
            if policy_jitter_seconds is not None
            else (_jitter if _jitter else 0)
        )
        # Deterministic phase per worker so they spread across the jitter window (avoids convergence)
        self.policy_worker_index = policy_worker_index
        self.policy_num_workers = policy_num_workers
        if self.vllm_judge_base_url:
            self.vllm_judge_client = self._create_openai_client(
                self.vllm_judge_base_url,
                self.vllm_judge_api_key,
                default_headers=_dp_rank_headers(
                    "GTA1_JUDGE_DP_SIZE", policy_worker_index
                ),
            )
            # Auto-resolve judge model name from the vLLM server if not explicitly set
            if (
                not judge_model
                and not os.environ.get("GTA1_JUDGE_MODEL_NAME")
                and _should_auto_resolve_vllm_model(self.vllm_judge_base_url)
            ):
                resolved_judge = resolve_model_from_vllm(self.vllm_judge_base_url)
                if resolved_judge and self.judge_model != resolved_judge:
                    logger.info(
                        "Judge model auto-resolved: %s -> %s (from vLLM server)",
                        self.judge_model,
                        resolved_judge,
                    )
                    self.judge_model = resolved_judge
        else:
            self.vllm_judge_client = None

        self.message_builder = self._create_message_builder()
        self.agent = self._create_grounding_agent()
        # Restore global agent (original-style behavior): eval(plan_code) expects `agent` in globals.
        global agent
        agent = self.agent

        self.response_parser = ResponseParser(
            dummy_agent=self.agent.dummy_agent,
            logger_instance=logger,
            allow_answer=self.allow_answer,
        )
        self.llm_client = self._create_llm_client()
        self.policy = self._create_policy()
        self.judge = self._create_judge()

    def set_task_result_dir(self, result_dir: Optional[str]) -> None:
        """Set the current task result directory for per-task prompt artifacts."""
        self.task_result_dir = result_dir
        self._task_prompt_sections_written = set()
        if not result_dir:
            return
        try:
            os.makedirs(result_dir, exist_ok=True)
            for name in os.listdir(result_dir):
                if name.startswith("task_prompt_") and name.endswith(".log"):
                    try:
                        os.remove(os.path.join(result_dir, name))
                    except OSError:
                        pass
        except OSError:
            pass

    def _configure_sampling_profile(self, sampling_profile: Optional[str]) -> None:
        """Load centralized sampling params and apply the policy defaults."""
        self._sampling_params = {}
        if not sampling_profile:
            self._resolved_sampling_profile = None
            return

        from mm_agents.gta1.sampling_params import get_sampling_params, resolve_profile

        resolved = resolve_profile(sampling_profile, self.policy_model)
        self._resolved_sampling_profile = resolved
        for role in ("policy", "judge", "rwom_judge", "rollout", "grounding"):
            self._sampling_params[role] = get_sampling_params(resolved, role)

        policy_sampling = self._sampling_params["policy"]
        self.temperature = policy_sampling.temperature
        self.top_p = policy_sampling.top_p
        if logger:
            logger.info(
                "Sampling profile '%s' (resolved: '%s'): policy temp=%.1f top_p=%.1f, "
                "judge temp=%.1f top_p=%.1f",
                sampling_profile,
                resolved,
                policy_sampling.temperature,
                policy_sampling.top_p,
                self._sampling_params["judge"].temperature,
                self._sampling_params["judge"].top_p,
            )

    def _create_openai_client(
        self, base_url: str, api_key: Optional[str], default_headers=None
    ):
        """Create an OpenAI-compatible client for local/remote vLLM endpoints."""
        from openai import OpenAI

        normalized_api_key = (
            api_key if api_key and api_key not in {"EMPTY", ""} else "dummy-key"
        )
        return OpenAI(
            base_url=base_url,
            api_key=normalized_api_key,
            timeout=float(os.environ.get("GTA1_VLLM_REQUEST_TIMEOUT", "180")),
            default_headers=default_headers,
        )

    def _create_message_builder(self) -> MessageBuilder:
        """Build the prompt/message assembler used by the policy and judge."""
        return MessageBuilder(
            max_image_history_length=self.max_image_history_length,
            debug_no_images=self.debug_no_images,
            use_webp=self.use_webp,
            max_image_pixels=self.max_image_pixels,
            max_image_history_pixels=self.max_image_history_pixels,
            adaptive_history_pixels=self.adaptive_history_pixels,
            max_image_history_pixels_static=self.max_image_history_pixels_static,
            policy_single_call_k=self.policy_single_call_k,
            adaptive_policy=self.adaptive_policy,
            num_needed_proposed_actions=self.num_needed_proposed_actions,
            client_password=self.client_password,
            current_step=self.current_step,
            max_steps=self.max_steps,
            policy_candidate_delim=self._policy_candidate_delim,
            screenshot_mime=self._screenshot_mime,
            encode_screenshot_fn=encode_screenshot_canonical,
            resize_factor=get_resize_factor(self.policy_model),
            logger=logger,
            use_rag=True,
            thought_in_history=self.thought_in_history,
            include_old_thought=self.include_old_thought,
            num_recent_thoughts=self.num_recent_thoughts,
            allow_answer=self.allow_answer,
            history_fold_size=self.history_fold_size,
        )

    def _create_grounding_agent(self) -> OSWorldACI:
        """Create the OSWorldACI instance used for grounding and eval(plan_code)."""
        aci_platform = "linux" if self.platform == "ubuntu" else self.platform
        return OSWorldACI(
            platform=aci_platform,
            model=self.policy_model,
            vllm_policy_base_url=self.vllm_policy_base_url,
            vllm_policy_api_key=self.vllm_policy_api_key,
        )

    def _create_llm_client(self) -> LLMClient:
        """Create the shared client wrapper for policy, judge, and grounding calls."""
        policy_sampling = self._sampling_params.get("policy")
        return LLMClient(
            vllm_policy_client=self.vllm_policy_client,
            vllm_policy_base_url=self.vllm_policy_base_url,
            use_vllm_policy=self.use_vllm_policy,
            temperature=self.temperature,
            top_p=self.top_p,
            top_k=policy_sampling.top_k if policy_sampling else None,
            repetition_penalty=(
                policy_sampling.repetition_penalty if policy_sampling else None
            ),
            presence_penalty=(
                policy_sampling.presence_penalty if policy_sampling else None
            ),
            enable_thinking=policy_sampling.enable_thinking
            if policy_sampling
            else None,
            max_image_pixels_grounding=self.max_image_pixels_grounding,
            zoom_in=self.zoom_in,
            log_prompts_fn=self._log_prompts_if_debug,
            logger_instance=logger,
        )

    def _create_policy(self) -> Policy:
        """Create the policy wrapper that generates candidate actions."""
        return Policy(
            response_parser=self.response_parser,
            llm_client=self.llm_client,
            policy_model=self.policy_model,
            max_tokens=self.max_tokens,
            policy_candidate_delim=self._policy_candidate_delim,
            add_fail_done=self.add_fail_done,
            allow_answer=self.allow_answer,
            adaptive_policy=self.adaptive_policy,
            log_prompts_fn=self._log_prompts_if_debug,
            logger_instance=logger,
        )

    def _create_judge(self) -> Judge:
        """Create the judge that selects among proposed actions."""
        judge_sampling = self._sampling_params.get("judge")
        return Judge(
            # Policy history layout for the judge user message.
            build_history_content_fn=self._build_history_content,
            judge_model=self.judge_model,
            policy_model=self.policy_model,
            use_vllm_policy=self.use_vllm_policy,
            vllm_judge_client=self.vllm_judge_client,
            vllm_judge_base_url=self.vllm_judge_base_url,
            vllm_policy_client=self.vllm_policy_client,
            vllm_policy_base_url=self.vllm_policy_base_url,
            temperature=(
                judge_sampling.temperature
                if judge_sampling
                else DEFAULT_JUDGE_TEMPERATURE
            ),
            top_p=judge_sampling.top_p if judge_sampling else None,
            top_k=judge_sampling.top_k if judge_sampling else None,
            repetition_penalty=(
                judge_sampling.repetition_penalty if judge_sampling else None
            ),
            presence_penalty=judge_sampling.presence_penalty
            if judge_sampling
            else None,
            enable_thinking=judge_sampling.enable_thinking if judge_sampling else None,
            extract_answer_fn=extract_answer_from_response,
            log_prompts_fn=self._log_prompts_if_debug,
            logger_instance=logger,
            max_rag_image_pixels=self.max_image_pixels,
            allow_answer=self.allow_answer,
        )

    def _snapshot_vllm_unavailable_waits(self) -> Dict[str, float]:
        """Snapshot cumulative vLLM retry-sleep counters by role."""
        waits = {
            "policy": 0.0,
            "judge": 0.0,
            "grounding": 0.0,
        }
        snapshot_fn = getattr(self.llm_client, "snapshot_vllm_unavailable_waits", None)
        if snapshot_fn is not None:
            try:
                for key, value in snapshot_fn().items():
                    if key in waits:
                        waits[key] += float(value or 0.0)
            except Exception:
                pass
        judge_snapshot_fn = getattr(
            self.judge,
            "snapshot_vllm_unavailable_waits",
            None,
        )
        if judge_snapshot_fn is not None:
            try:
                for key, value in judge_snapshot_fn().items():
                    if key in waits:
                        waits[key] += float(value or 0.0)
            except Exception:
                pass
        waits["total"] = waits["policy"] + waits["judge"] + waits["grounding"]
        return waits

    def _record_phase_vllm_unavailable_wait(
        self,
        timings: Dict[str, Optional[float]],
        phase: str,
        before: Dict[str, float],
    ) -> None:
        """Record vLLM retry sleep elapsed during one predict phase."""
        after = self._snapshot_vllm_unavailable_waits()
        phase_wait = max(0.0, after.get(phase, 0.0) - before.get(phase, 0.0))
        total_wait = max(0.0, after.get("total", 0.0) - before.get("total", 0.0))
        timings["vllm_unavailable_wait_s"] = (
            float(timings.get("vllm_unavailable_wait_s") or 0.0) + total_wait
        )
        timings[f"{phase}_vllm_unavailable_wait_s"] = phase_wait

    _build_history_content = _build_history_content_impl
    _build_policy_tutorial_parts = _build_policy_tutorial_parts_impl
    _build_policy_messages = _build_policy_messages_impl
    _select_candidate = _select_candidate_impl
    _ensure_fail_done_among_proposals = _ensure_fail_done_among_proposals_impl
    _log_prompts_if_debug = _log_prompts_if_debug_impl

    def predict(self, instruction: str, obs: Dict) -> Dict:
        """Predict the next action(s) based on the current observation.

        Returns a dictionary with keys: response, actions, num_proposed_actions,
        proposed_actions, select_decision, total_tokens, and timing fields.
        """
        refs = self._init_step_token_refs()
        # judge.select() is skipped on GT-rollout/R-WoM/single-candidate steps;
        # clear so the step output never logs a previous step's (or task's) judge reply.
        if getattr(self, "judge", None) is not None:
            self.judge.last_raw_judge_response = ""
        # After _build_policy_messages, obs dict gains obs["policy_screenshot"]
        # (base64 of compressed image sent to policy).
        # GT-Rollout re-captures obs["screenshot"] right before savevm to avoid
        # state drift; the original raw PNG is preserved as
        # obs["policy_screenshot_png"] for monitor display.
        base_messages = self._build_policy_messages(instruction, obs)

        last_step_error = None
        step_attempt = 0
        policy_response = ""
        explaining = ""
        proposed_actions = []
        num_proposed_actions = 0
        selection_valid_responses = []
        selection_proposed_actions = []
        selection_num_proposed_actions = 0
        thought = ""
        observation_caption = ""
        plan_code = None
        pyautogui_actions = []
        single_call_k_retry_actions = None
        step_execution_attempt_actions = []
        grounding_retry_action = None
        grounding_attempts = 0
        grounding_description_regens = 0
        timings = {
            "policy_to_judge_s": 0.0,
            "policy_call_s": 0.0,
            "judge_call_s": 0.0,
            "policy_to_judge_start_to_run_s": None,
            "judge_to_grounding_s": None,
            "grounding_call_s": None,
            "judge_to_grounding_start_to_run_s": None,
            "vllm_unavailable_wait_s": 0.0,
            "policy_vllm_unavailable_wait_s": 0.0,
            "judge_vllm_unavailable_wait_s": 0.0,
            "grounding_vllm_unavailable_wait_s": 0.0,
        }

        try:
            while (
                grounding_retry_action is not None
                and grounding_attempts < MAX_RETRIES_PER_STEP
            ) or (
                grounding_retry_action is None and step_attempt < MAX_RETRIES_PER_STEP
            ):
                messages = list(base_messages)
                retry_feedback_attempt = (
                    grounding_attempts if grounding_retry_action else step_attempt
                )
                if retry_feedback_attempt > 0 and last_step_error is not None:
                    self._append_retry_message(
                        messages,
                        last_step_error,
                        retry_feedback_attempt,
                        grounding_retry_action=grounding_retry_action,
                    )

                # Phase 1: Generate candidates
                policy_wait_before = self._snapshot_vllm_unavailable_waits()
                (
                    valid_responses,
                    single_call_k_retry_actions,
                    policy_retries_used,
                    timings["policy_call_s"],
                ) = self._invoke_policy(
                    messages,
                    grounding_attempts if grounding_retry_action else step_attempt,
                    refs,
                    num_candidates=1 if grounding_retry_action else None,
                )
                self._record_phase_vllm_unavailable_wait(
                    timings,
                    "policy",
                    policy_wait_before,
                )
                policy_profiles = getattr(self, "_last_policy_request_profiles", None)
                if policy_profiles:
                    timings["policy_request_profiles"] = policy_profiles
                if grounding_retry_action is None:
                    step_attempt += policy_retries_used

                valid_responses, proposed_actions = self._build_proposed_actions(
                    valid_responses
                )
                num_proposed_actions = len(proposed_actions)

                # Phase 2: Select candidate once. Grounding retries keep that
                # decision and ask policy only for a new target description.
                policy_response_done_time = time.time()
                if grounding_retry_action:
                    policy_response = valid_responses[0] if valid_responses else ""
                    timings["policy_to_judge_s"] = 0.0
                    timings["judge_call_s"] = 0.0
                    judge_done_time = policy_response_done_time
                else:
                    judge_wait_before = self._snapshot_vllm_unavailable_waits()
                    (
                        policy_response,
                        explaining,
                        timings["policy_to_judge_s"],
                        timings["judge_call_s"],
                        judge_done_time,
                    ) = self._run_candidate_selection(
                        instruction,
                        obs,
                        valid_responses,
                        proposed_actions,
                        num_proposed_actions,
                        refs,
                        policy_response_done_time,
                    )
                    self._record_phase_vllm_unavailable_wait(
                        timings,
                        "judge",
                        judge_wait_before,
                    )
                    if policy_response is None:
                        # Pre-grounding rejected every candidate. Regenerate
                        # the whole candidate set with the grounding errors;
                        # once the retry budget is spent, wait one step
                        # instead of failing the task.
                        last_step_error = explaining
                        step_attempt += 1
                        if logger:
                            logger.warning(
                                "Step attempt %d/%d failed (pre-grounding): %s",
                                step_attempt,
                                MAX_RETRIES_PER_STEP,
                                explaining,
                            )
                        if step_attempt < MAX_RETRIES_PER_STEP:
                            continue
                        # Template thought tells the next step's history why
                        # this step only waited.
                        policy_response = self.policy.make_terminal_response(
                            "Observation: \nThought: Every proposed action failed "
                            "grounding, so this step waits.\nAction: ```python\n\n```",
                            "agent.wait(1.0)",
                        )
                        explaining = (
                            "Every candidate failed grounding on every attempt; "
                            "waiting instead of failing the task."
                        )
                    # Selection may append a synthetic terminal candidate when
                    # every rollout candidate fails grounding. Snapshot the
                    # canonical lists after selection so output metadata keeps
                    # that candidate aligned with the executed response.
                    selection_valid_responses = list(valid_responses)
                    selection_proposed_actions = list(proposed_actions)
                    selection_num_proposed_actions = len(proposed_actions)

                # Phase 3: Parse response
                codes = self.response_parser.parse_code_from_policy_response(
                    policy_response
                )
                attempt_action = self._extract_attempt_action(codes)
                description_retry_error = (
                    grounding_retry_action_error(
                        grounding_retry_action,
                        attempt_action,
                        step_execution_attempt_actions,
                    )
                    if grounding_retry_action
                    else None
                )
                repeated_action_error = (
                    None
                    if grounding_retry_action
                    else repeated_step_retry_action_error(
                        step_execution_attempt_actions,
                        attempt_action,
                    )
                )
                step_execution_attempt_actions.append(attempt_action)
                if logger:
                    attempt_index = (
                        grounding_attempts if grounding_retry_action else step_attempt
                    )
                    label = (
                        f" (attempt {attempt_index + 1}/{MAX_RETRIES_PER_STEP})"
                        if attempt_index > 0
                        else ""
                    )
                    logger.info(f"Selected action{label}: {codes}")
                    logger.info(f"Explaining: {explaining}")
                thought = self.response_parser.parse_thought_from_policy_response(
                    policy_response
                )
                observation_caption = (
                    self.response_parser.parse_observation_caption_from_policy_response(
                        policy_response
                    )
                    if self.obs_caption
                    else ""
                )

                if description_retry_error:
                    last_step_error = description_retry_error
                    grounding_description_regens += 1
                    if logger:
                        logger.warning(
                            "Grounding description regeneration %d/%d invalid: %s",
                            grounding_description_regens,
                            MAX_GROUNDING_DESCRIPTION_REGENS,
                            description_retry_error,
                        )
                    if grounding_description_regens >= MAX_GROUNDING_DESCRIPTION_REGENS:
                        exhausted_description_error = (
                            "Failed to produce a new, materially different grounding "
                            "description after "
                            f"{MAX_GROUNDING_DESCRIPTION_REGENS} policy regenerations. "
                            f"Last error: {description_retry_error}"
                        )
                        retry_error = _StepRetryError(
                            exhausted_description_error,
                            error_detail=description_retry_error,
                            exhaust_detail=exhausted_description_error,
                            phase="grounding_description",
                            include_timing=True,
                        )
                        return self._handle_retry_exhaustion(
                            retry_error,
                            attempt_action,
                            thought,
                            obs,
                            observation_caption,
                            selection_num_proposed_actions,
                            selection_proposed_actions,
                            refs,
                            explaining,
                            timings,
                            step_execution_attempt_actions,
                            grounding_attempts,
                        )
                    continue

                if repeated_action_error:
                    last_step_error = repeated_action_error
                    step_attempt += 1
                    if logger:
                        logger.warning(
                            "Step attempt %d/%d repeated a failed action: %s",
                            step_attempt,
                            MAX_RETRIES_PER_STEP,
                            attempt_action,
                        )
                    if step_attempt >= MAX_RETRIES_PER_STEP:
                        retry_error = _StepRetryError(
                            repeated_action_error,
                            error_detail=repeated_action_error,
                            exhaust_detail=repeated_action_error,
                            phase="policy_retry",
                            include_timing=True,
                        )
                        return self._handle_retry_exhaustion(
                            retry_error,
                            attempt_action,
                            thought,
                            obs,
                            observation_caption,
                            selection_num_proposed_actions,
                            selection_proposed_actions,
                            refs,
                            explaining,
                            timings,
                            step_execution_attempt_actions,
                            step_attempt,
                        )
                    continue

                # DONE_CHECK gate: ranking alone only redirects away from a
                # bad agent.done() when an alternative candidate exists (or
                # when the model actually complies with the ranking rule).
                # Enforce it directly: a done() whose own DONE_CHECK reports
                # a NOT-MET condition is rejected and retried instead of
                # executed, regardless of how many candidates were judged.
                if is_done_action(attempt_action):
                    done_check_failure = parse_done_check_failure(explaining)
                    if done_check_failure:
                        step_attempt += 1
                        if logger:
                            logger.warning(
                                "Step attempt %d/%d: agent.done() rejected by DONE_CHECK (%s)",
                                step_attempt,
                                MAX_RETRIES_PER_STEP,
                                done_check_failure,
                            )
                        if step_attempt >= MAX_RETRIES_PER_STEP:
                            if logger:
                                logger.error(
                                    "DONE_CHECK kept failing after %d attempts; "
                                    "executing agent.done() anyway to avoid a dead episode.",
                                    step_attempt,
                                )
                        else:
                            last_step_error = (
                                "Your agent.done() was rejected by the judge's DONE_CHECK "
                                f"verification: {done_check_failure}. The task is not "
                                "actually complete — take the necessary corrective "
                                "action(s) instead of calling done()."
                            )
                            continue

                # Phase 4: Ground, validate, execute
                grounding_wait_before = self._snapshot_vllm_unavailable_waits()
                try:
                    plan_code, pyautogui_actions = self._ground_validate_execute(
                        policy_response, obs, refs, codes, judge_done_time, timings
                    )
                except _StepRetryError as e:
                    self._record_phase_vllm_unavailable_wait(
                        timings,
                        "grounding",
                        grounding_wait_before,
                    )
                    # The rollout expectation belongs to the exact action that
                    # the Judge selected.  A retry can regenerate a different
                    # grounding description (and, in practice, a different UI
                    # target), so comparing that later commit against the stale
                    # candidate screenshot produces a false STATE1 mismatch.
                    # A retried action has not been rolled out; fail closed by
                    # dropping its unverifiable expectation.
                    if getattr(self, "_expected_next_screenshot", None) is not None:
                        logger.info(
                            "GT-Rollout: clearing selected candidate State1 "
                            "expectation after %s retry",
                            e.phase,
                        )
                    self._expected_next_screenshot = None
                    self._expected_next_screenshot_idx = None
                    self._expected_next_vlc_rect = None
                    last_step_error = e.error_msg
                    grounding_failure = e.phase == "grounding"
                    if grounding_failure:
                        grounding_attempts += 1
                        if grounding_retry_action is None:
                            grounding_retry_action = attempt_action
                    else:
                        step_attempt += 1
                    failure_attempt = (
                        grounding_attempts if grounding_failure else step_attempt
                    )
                    if logger:
                        logger.warning(
                            "Step attempt %d/%d failed (%s): %s",
                            failure_attempt,
                            MAX_RETRIES_PER_STEP,
                            e.phase,
                            e.error_detail,
                        )
                    if failure_attempt >= MAX_RETRIES_PER_STEP:
                        return self._handle_retry_exhaustion(
                            e,
                            attempt_action,
                            thought,
                            obs,
                            observation_caption,
                            selection_num_proposed_actions,
                            selection_proposed_actions,
                            refs,
                            explaining,
                            timings,
                            step_execution_attempt_actions,
                            failure_attempt,
                        )
                    continue
                self._record_phase_vllm_unavailable_wait(
                    timings,
                    "grounding",
                    grounding_wait_before,
                )
                break
        except Exception as exc:
            # Attach step context so _handle_task_error can persist actions/response
            # in the error traj entry for monitor display.
            retry_actions = getattr(exc, "retry_candidate_actions", None)
            if retry_actions is None:
                retry_actions = single_call_k_retry_actions
            exc._predict_step_context = {
                "proposed_actions": proposed_actions,
                "response": policy_response,
                "raw_policy_responses": getattr(
                    self.policy, "last_raw_policy_responses", []
                ),
            }
            if retry_actions is not None:
                exc._predict_step_context["single_call_k_retry_actions"] = retry_actions
            error_messages = getattr(exc, "error_messages", None)
            if error_messages:
                exc._predict_step_context["policy_error_messages"] = list(
                    error_messages
                )
            raise

        self._finalize_step_state(thought, obs, observation_caption, [[plan_code]])
        return self._build_step_success_output(
            policy_response=policy_response,
            valid_responses=selection_valid_responses,
            pyautogui_actions=pyautogui_actions,
            num_proposed_actions=selection_num_proposed_actions,
            proposed_actions=selection_proposed_actions,
            explaining=explaining,
            step_retries=(
                grounding_attempts if grounding_retry_action else step_attempt
            ),
            single_call_k_retry_actions=single_call_k_retry_actions,
            step_execution_attempt_actions=step_execution_attempt_actions,
            **timings,
        )

    _init_step_token_refs = _init_step_token_refs_impl
    _sync_token_refs = _sync_token_refs_impl
    _extract_attempt_action = _extract_attempt_action_impl
    _apply_client_password = _apply_client_password_impl
    _ground_validate_execute = _ground_validate_execute_impl
    _handle_retry_exhaustion = _handle_retry_exhaustion_impl
    _build_step_failure_output = _build_step_failure_output_impl
    _append_retry_message = _append_retry_message_impl
    _invoke_policy = _invoke_policy_impl
    _build_proposed_actions = _build_proposed_actions_impl
    _build_judge_history_entries = _build_judge_history_entries_impl
    _run_candidate_selection = _run_candidate_selection_impl
    _run_grounding = _run_grounding_impl
    _validate_grounded_plan_code = _validate_grounded_plan_code_impl
    _finalize_step_state = _finalize_step_state_impl
    _build_step_success_output = _build_step_success_output_impl

    def unsetonestep(self):
        self.actions = self.actions[:-1]
        self.observations = self.observations[:-1]
        self.thoughts = self.thoughts[:-1]
        self.observation_captions = self.observation_captions[:-1]
        self.current_step -= 1

    def set_task_step_budget(self, max_steps: int, final_step_terminal_only: bool = True) -> None:
        """Match the prompts' "step N of max" to the step loop's budget for this task."""
        self.max_steps = max_steps
        self.final_step_terminal_only = final_step_terminal_only
        self.message_builder.max_steps = max_steps
        self.message_builder.final_step_terminal_only = final_step_terminal_only

    def reset(
        self,
        _logger=None,
        vm_ip=None,
        judge_rag_context=None,
        judge_rag_image_paths=None,
        judge_rag_parts=None,
        policy_rag_context=None,
        policy_rag_image_paths=None,
        policy_rag_parts=None,
    ):
        """
        Reset the agent's internal state.

        Args:
            _logger: Optional logger instance
            vm_ip: Optional VM IP (not used by GTA1Agent, kept for API compatibility)
            judge_rag_context: Optional tutorial text for judge (legacy; RAG now goes to policy)
            judge_rag_image_paths: Optional list of image paths for judge when using rag_context only
            judge_rag_parts: Optional interleaved parts for judge
            policy_rag_context: Optional tutorial text for policy (--rag: put tutorial to policy)
            policy_rag_image_paths: Optional list of image paths for policy RAG
            policy_rag_parts: Optional interleaved [{"type":"text","text":...}|{"type":"image","path":...}] for policy
        """
        global logger
        logger = (
            _logger if _logger is not None else logging.getLogger("desktopenv.agent")
        )
        _step_helpers.set_logger(logger)
        # Keep module-level global `agent` in sync for eval(plan_code).
        global agent
        agent = self.agent

        self.thoughts = []
        self.action_descriptions = []
        self.actions = []
        self.observations = []
        self.observation_captions = []
        self.current_step = 1
        self.judge_rag_context = judge_rag_context
        self.judge_rag_image_paths = judge_rag_image_paths or []
        self.judge_rag_parts = judge_rag_parts
        self.policy_rag_context = policy_rag_context
        self.policy_rag_image_paths = policy_rag_image_paths or []
        self.policy_rag_parts = policy_rag_parts
        # use_rag: tutorial in system+user layout; set when policy or judge has RAG
        has_policy_rag = bool(
            policy_rag_context
            or self.policy_rag_image_paths
            or (policy_rag_parts and len(policy_rag_parts) > 0)
        )
        has_judge_rag = bool(
            judge_rag_context
            or self.judge_rag_image_paths
            or (judge_rag_parts and len(judge_rag_parts) > 0)
        )
        self.message_builder.use_rag = has_policy_rag or has_judge_rag


# fix_quotes_in_function_string imported from utils.parsing_utils
# extract_first_agent_function imported from utils.parsing_utils


def split_to_batches(n, batch_size=8):
    batches = [batch_size] * (n // batch_size)
    remainder = n % batch_size
    if remainder:
        batches.append(remainder)
    return batches


# pil_to_base64, encode_numpy_image_to_base64, encode_image_bytes imported from utils.image_utils
