"""
R-WoM agent: Retrieval-augmented World Model for computer-use agents.
Reuses GTA1 policy and execution; replaces judge selection with world-model
LongCoT rollouts + listwise reward ranking (paper: arXiv:2510.11892).
"""

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.gta1_agent import GTA1Agent
from mm_agents.gta1.components.judge_rag import _rag_parts_to_content
from mm_agents.gta1.components.world_model import rollout as world_model_rollout
from mm_agents.gta1.components.rwom_judge import rank as rwom_judge_rank
from mm_agents.gta1.utils.errors import VLLMUnavailableError

from mm_agents.gta1.sampling_params import (
    DEFAULT_ROLLOUT_TEMPERATURE,
    DEFAULT_ROLLOUT_MAX_TOKENS,
    DEFAULT_RWOM_JUDGE_TEMPERATURE,
    DEFAULT_RWOM_JUDGE_MAX_TOKENS,
)

logger = logging.getLogger("desktopenv.agent")


def _format_evidence_from_rag(
    judge_rag_context: Optional[str],
    judge_rag_parts: Optional[List[Dict]],
) -> str:
    """Format judge RAG (context or parts) into a single string for world model and R-WoM judge."""
    if judge_rag_context and (judge_rag_context or "").strip():
        return (judge_rag_context or "").strip()
    if judge_rag_parts:
        parts = []
        for p in judge_rag_parts:
            if isinstance(p, dict) and p.get("type") == "text" and p.get("text"):
                parts.append(p["text"].strip())
        if parts:
            return "\n\n".join(parts)
    return ""


class GTA1AgentRWoM(GTA1Agent):
    """GTA1 agent with R-WoM: world-model rollouts + listwise ranking for action selection."""

    def __init__(
        self,
        rwom_rollout_steps: Optional[int] = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        # R-WoM policy format: shared observation, one thought per candidate.
        self.policy.per_candidate_thought = True
        # Prompt and parser must agree: only structured vLLM output uses it.
        self.message_builder.per_candidate_thought = (
            self.policy._per_candidate_thought()
        )
        self.rwom_rollout_steps = int(
            rwom_rollout_steps
            if rwom_rollout_steps is not None
            else os.environ.get("RWoM_ROLLOUT_STEPS", "3")
        )
        self._world_model_tokens = 0
        self._rwom_judge_tokens = 0

    def _rwom_extra_kwargs(self, role: str) -> dict:
        """Build extra sampling kwargs (top_p, top_k, etc.) for a rollout/R-WoM judge call."""
        sp = self._sampling_params.get(role)
        if sp is None:
            return {}
        extra: dict = {}
        if sp.top_p is not None:
            extra["top_p"] = sp.top_p
        if sp.top_k is not None:
            extra["top_k"] = sp.top_k
        if sp.repetition_penalty is not None and sp.repetition_penalty != 1.0:
            extra["repetition_penalty"] = sp.repetition_penalty
        if sp.presence_penalty is not None and sp.presence_penalty != 0.0:
            extra["presence_penalty"] = sp.presence_penalty
        if sp.enable_thinking is not None:
            extra["enable_thinking"] = sp.enable_thinking
        return extra

    def _select_candidate(
        self,
        instruction: str,
        obs: Dict,
        valid_responses: List[str],
        proposed_actions: List[Dict],
        history_entries: List[Dict],
        *,
        current_step_tokens_ref: Optional[Dict] = None,
        select_tokens_ref: Optional[Dict] = None,
        policy_tokens_ref: Optional[Dict] = None,
        grounding_tokens_ref: Optional[Dict] = None,
        policy_response_done_time: float = 0.0,
    ) -> Tuple[int, str, float]:
        """R-WoM selection: run world-model rollouts per candidate, then listwise rank."""
        if not valid_responses or not proposed_actions:
            return (0, "", 0.0)

        evidence_text = _format_evidence_from_rag(
            self.judge_rag_context,
            self.judge_rag_parts,
        )
        if self.obs_caption:
            current_obs_caption = (
                self.response_parser.parse_observation_caption_from_policy_response(
                    valid_responses[0]
                )
            )
            if not current_obs_caption.strip():
                current_obs_caption = f"Step {self.current_step} of {self.max_steps}."
        else:
            current_obs_caption = f"Step {self.current_step} of {self.max_steps}."

        # R-WoM rollout uses current screenshot plus prior-step text history
        # (thoughts + actions); R-WoM judge uses policy-style history.
        self.message_builder.current_step = self.current_step
        tutorial_content_parts = _rag_parts_to_content(
            rag_parts=self.judge_rag_parts,
            rag_context=self.judge_rag_context,
            rag_image_paths=self.judge_rag_image_paths or None,
            max_rag_image_pixels=self.max_image_pixels,
        )
        # Start rollout history with current screenshot block.
        rollout_history_parts, _ = (
            self.message_builder.build_current_screenshot_content_parts(obs)
        )
        # Reuse the same step-history builder as policy (always include thoughts).
        # No observations passed — rollout gets text-only history (no history screenshots).
        step_history_parts, _ = self.message_builder.build_step_history_parts(
            self.thoughts,
            self.actions,
        )
        if step_history_parts:
            rollout_history_parts = step_history_parts + rollout_history_parts

        # Base GTA1Agent renamed planner_* -> policy_*; keep fallback for
        # compatibility with older checkpoints/objects.
        policy_client = getattr(
            self, "vllm_policy_client", getattr(self, "vllm_planner_client", None)
        )
        policy_model = getattr(
            self, "policy_model", getattr(self, "planner_model", None)
        )
        client = self.vllm_judge_client or policy_client
        model = self.judge_model if self.vllm_judge_client else policy_model
        if not client:
            if logger:
                logger.warning("R-WoM: no vLLM client, using first candidate.")
            return (0, "R-WoM: no LLM client.", 0.0)

        rwom_judge_tokens_ref = {"value": 0}
        n_candidates = len(valid_responses)
        candidate_thoughts = [
            self.response_parser.parse_thought_from_policy_response(response)
            for response in valid_responses
        ]

        def run_rollout(j: int) -> Tuple[int, str, int]:
            tokens_ref = {"value": 0}
            action_j = proposed_actions[j].get("action", "")
            # Rollout input: [tutorial][previous thought+action text][current screenshot]
            # [candidate thought+action][current_step]. R-WoM conditions on (o, t, a).
            traj = world_model_rollout(
                instruction=instruction,
                current_obs_caption=current_obs_caption,
                thought=candidate_thoughts[j],
                action_code=action_j,
                evidence_text=evidence_text,
                k_steps=self.rwom_rollout_steps,
                llm_client=client,
                model=model,
                max_tokens=(
                    self._sampling_params["rollout"].max_tokens
                    if "rollout" in self._sampling_params
                    else DEFAULT_ROLLOUT_MAX_TOKENS
                ),
                temperature=(
                    self._sampling_params["rollout"].temperature
                    if "rollout" in self._sampling_params
                    else DEFAULT_ROLLOUT_TEMPERATURE
                ),
                log_prompts_fn=self._log_prompts_if_debug,
                tokens_ref=tokens_ref,
                logger_instance=logger,
                history_content_parts=list(rollout_history_parts),
                tutorial_content_parts=tutorial_content_parts,
                current_step=self.current_step,
                max_steps=self.max_steps,
                allow_answer=self.allow_answer,
                **(self._rwom_extra_kwargs("rollout")),
            )
            return (j, traj, tokens_ref["value"])

        rollouts: List[str] = [""] * n_candidates
        world_model_tokens_total = 0
        max_workers = min(n_candidates, 8)
        _max_rollout_retries = 2
        rollout_t0 = time.time()
        for _rollout_attempt in range(_max_rollout_retries):
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(run_rollout, j): j for j in range(n_candidates)
                }
                failed = False
                for future in as_completed(futures):
                    try:
                        j, traj, tok = future.result()
                        rollouts[j] = traj
                        world_model_tokens_total += tok
                    except Exception as e:
                        err_str = str(e)
                        # The rollout already retried an unavailable endpoint; end the task.
                        if isinstance(e, VLLMUnavailableError):
                            raise
                        if (
                            "maximum context length" in err_str
                            or "context_length_exceeded" in err_str
                        ):
                            if logger:
                                logger.error(
                                    "R-WoM rollout context length exceeded (non-retryable): %s",
                                    e,
                                )
                            raise
                        failed = True
                        j = futures[future]
                        if logger:
                            logger.warning(
                                "R-WoM rollout %d failed (attempt %d/%d): %s",
                                j,
                                _rollout_attempt + 1,
                                _max_rollout_retries,
                                e,
                            )
                        rollouts[j] = f"ROLLOUT UNAVAILABLE. Rollout failed: {e}"
            if not failed:
                break
            if _rollout_attempt < _max_rollout_retries - 1 and logger:
                logger.info(
                    "Retrying all R-WoM rollouts (attempt %d/%d)...",
                    _rollout_attempt + 2,
                    _max_rollout_retries,
                )
        rollout_call_s = time.time() - rollout_t0
        world_model_tokens_ref = {"value": world_model_tokens_total}

        # Same history context as the policy+judge judge (judge.py), so the
        # rollouts are the only extra judge input.
        rwom_judge_history_parts, _ = self._build_history_content(
            instruction, {"screenshot": obs["screenshot"]}
        )
        _max_rank_retries = 2
        ranking, thought = None, ""
        rwom_judge_raw_response_ref = {"value": ""}
        rwom_judge_t0 = time.time()
        for _rank_attempt in range(_max_rank_retries):
            try:
                ranking, thought = rwom_judge_rank(
                    instruction=instruction,
                    evidence_text=evidence_text,
                    rollout_texts=rollouts,
                    candidate_thoughts=candidate_thoughts,
                    llm_client=client,
                    model=model,
                    max_tokens=(
                        self._sampling_params["rwom_judge"].max_tokens
                        if "rwom_judge" in self._sampling_params
                        else DEFAULT_RWOM_JUDGE_MAX_TOKENS
                    ),
                    temperature=(
                        self._sampling_params["rwom_judge"].temperature
                        if "rwom_judge" in self._sampling_params
                        else DEFAULT_RWOM_JUDGE_TEMPERATURE
                    ),
                    log_prompts_fn=self._log_prompts_if_debug,
                    tokens_ref=rwom_judge_tokens_ref,
                    raw_response_ref=rwom_judge_raw_response_ref,
                    logger_instance=logger,
                    history_content_parts=list(rwom_judge_history_parts),
                    tutorial_content_parts=tutorial_content_parts,
                    current_step=self.current_step,
                    max_steps=self.max_steps,
                    allow_answer=self.allow_answer,
                    final_step_terminal_only=getattr(self, "final_step_terminal_only", True),
                    **(self._rwom_extra_kwargs("rwom_judge")),
                )
                break
            except (ValueError, Exception) as e:
                err_str = str(e)
                if isinstance(e, VLLMUnavailableError):
                    raise
                if (
                    "maximum context length" in err_str
                    or "context_length_exceeded" in err_str
                ):
                    if logger:
                        logger.error(
                            "R-WoM judge context length exceeded (non-retryable): %s", e
                        )
                    raise
                if logger:
                    logger.warning(
                        "R-WoM judge rank failed (attempt %d/%d): %s",
                        _rank_attempt + 1,
                        _max_rank_retries,
                        e,
                    )
                if _rank_attempt >= _max_rank_retries - 1:
                    if logger:
                        logger.warning(
                            "R-WoM ranking exhausted retries — falling back to first candidate"
                        )
                    ranking, thought = (
                        list(range(n_candidates)),
                        "R-WoM ranking failed; using first candidate.",
                    )

        selected_idx = ranking[0] if ranking else 0
        if logger.isEnabledFor(logging.INFO):
            logger.info("R-WoM chosen: candidate %d", selected_idx)
            traj = rollouts[selected_idx]
            action_j = proposed_actions[selected_idx].get("action", "")
            _preview = (traj[:600] + "…") if len(traj) > 600 else traj
            _preview_log = _preview.replace(" STATE ", "\nSTATE ")
            logger.info(
                "R-WoM rollout [%d] action=%s:\n%s",
                selected_idx,
                (action_j[:80] + "…") if len(action_j) > 80 else action_j,
                _preview_log,
            )
        # Store rollouts for traj.jsonl / monitor (when --rwom, show rollout per proposed action on click)
        self._rwom_rollouts_last = rollouts
        if current_step_tokens_ref is not None:
            current_step_tokens_ref["value"] = (
                current_step_tokens_ref.get("value", 0)
                + world_model_tokens_ref["value"]
                + rwom_judge_tokens_ref["value"]
            )
        if select_tokens_ref is not None:
            select_tokens_ref["value"] = (
                select_tokens_ref.get("value", 0)
                + world_model_tokens_ref["value"]
                + rwom_judge_tokens_ref["value"]
            )
        rwom_judge_call_s = time.time() - rwom_judge_t0
        self._world_model_tokens = world_model_tokens_ref["value"]
        self._rwom_judge_tokens = rwom_judge_tokens_ref["value"]
        self._rwom_judge_raw_response = rwom_judge_raw_response_ref.get("value", "")
        self._rollout_call_s = rollout_call_s
        self._rwom_judge_call_s = rwom_judge_call_s

        total_s = rollout_call_s + rwom_judge_call_s
        return (selected_idx, thought or "R-WoM listwise ranking.", total_s)

    def predict(self, instruction: str, obs: Dict) -> Dict:
        """Same as GTA1; adds world_model_tokens and rwom_judge_tokens to the return dict."""
        self._rwom_judge_raw_response = ""
        out = super().predict(instruction, obs)
        # R-WoM replaces the judge with rollout + R-WoM judge, so keep the legacy
        # compatibility field at zero and expose the real sub-stage timings separately.
        out["judge_call_s"] = 0.0
        out["world_model_tokens"] = getattr(self, "_world_model_tokens", 0)
        out["rwom_judge_tokens"] = getattr(self, "_rwom_judge_tokens", 0)
        out["rollout_call_s"] = getattr(self, "_rollout_call_s", None)
        out["rwom_judge_call_s"] = getattr(self, "_rwom_judge_call_s", None)
        raw_rwom_judge_response = getattr(self, "_rwom_judge_raw_response", "")
        if raw_rwom_judge_response:
            out["raw_rwom_judge_response"] = raw_rwom_judge_response
        return out
