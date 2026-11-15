"""
Policy component for GTA1 Agent.
Generates and validates multiple policy responses (single-call K or N independent calls).
"""

import logging
import re
import time
from typing import Dict, List, Optional, Callable

from mm_agents.gta1.components.policy_utils import (
    _allowed_agent_methods,
    _split_to_batches,
)
from mm_agents.gta1.components.policy_vanilla import PolicyVanillaMixin
from mm_agents.gta1.components.policy_single_call_k import PolicySingleCallKMixin
from mm_agents.gta1.utils.parsing_utils import extract_first_agent_function

logger = logging.getLogger("desktopenv.agent")

DEFAULT_BATCH_SIZE = 8
POLICY_TIMING_KEYS = ("building_s", "sending_s", "processing_s")
SYNTHETIC_TERMINAL_THOUGHT = (
    "Terminal candidate added by the harness, not proposed by the policy."
)


class Policy(PolicyVanillaMixin, PolicySingleCallKMixin):
    """Generates and validates policy LLM responses (single-call K or N calls)."""

    # R-WoM policy format (structured mode only): shared observation plus a
    # thought inside each action candidate. Set by GTA1AgentRWoM.
    per_candidate_thought = False

    def __init__(
        self,
        response_parser,
        llm_client,
        policy_model: str,
        max_tokens: int,
        policy_candidate_delim: str,
        add_fail_done: bool = False,
        allow_answer: bool = False,
        adaptive_policy: bool = False,
        log_prompts_fn: Optional[Callable] = None,
        logger_instance: Optional[logging.Logger] = None,
    ):
        self.response_parser = response_parser
        self.llm_client = llm_client
        self.policy_model = policy_model
        self.max_tokens = max_tokens
        self.policy_candidate_delim = policy_candidate_delim
        self.add_fail_done = add_fail_done
        self.allow_answer = allow_answer
        self.adaptive_policy = bool(adaptive_policy)
        self._allowed_agent_methods = _allowed_agent_methods(allow_answer)
        self.log_prompts_fn = log_prompts_fn
        self.logger = logger_instance or logger
        self.last_raw_policy_responses: List[str] = []
        self.last_request_timing_breakdown = self._new_request_timing_breakdown()

    # --- Timing ---

    @staticmethod
    def _new_request_timing_breakdown() -> Dict[str, float]:
        return {key: 0.0 for key in POLICY_TIMING_KEYS}

    def _reset_request_timing_breakdown(self) -> None:
        self.last_request_timing_breakdown = self._new_request_timing_breakdown()
        reset_profiles = getattr(self.llm_client, "reset_policy_request_profiles", None)
        if callable(reset_profiles):
            reset_profiles()

    def _record_request_timing(self, key: str, elapsed_s: float) -> None:
        if key not in self.last_request_timing_breakdown:
            return
        self.last_request_timing_breakdown[key] += max(0.0, float(elapsed_s))

    def _record_elapsed_since(self, key: str, start_time: float) -> None:
        self._record_request_timing(key, time.time() - start_time)

    # --- Shared helpers ---

    def split_policy_candidates(self, raw_text: str) -> List[str]:
        """Split a single policy response into multiple candidate responses."""
        if not raw_text:
            return []
        delim = self.policy_candidate_delim
        if delim not in raw_text:
            return [raw_text]
        try:
            header_match = re.search(
                r"(Observation:\s*[\s\S]*?Thought:\s*[\s\S]*?)(?=Action:)",
                raw_text,
                re.IGNORECASE,
            )
            if not header_match:
                parts = [p.strip() for p in raw_text.split(delim)]
                return [p for p in parts if p]
            header = header_match.group(1).strip()
            rest = raw_text[header_match.end() :].strip()
            action_parts = [p.strip() for p in rest.split(delim)]
            candidates: List[str] = []
            for part in action_parts:
                if not part:
                    continue
                candidates.append(f"{header}\n{part}")
            return candidates
        except Exception:
            parts = [p.strip() for p in raw_text.split(delim)]
            return [p for p in parts if p]

    def make_terminal_response(self, template: str, action: str) -> str:
        """Create a policy-style response with the given terminal action (e.g. agent.fail())."""
        if self._per_candidate_thought():
            # The template's thought argues for another candidate's action.
            return self._build_policy_candidate(
                self.response_parser.parse_observation_caption_from_policy_response(
                    template or ""
                ),
                SYNTHETIC_TERMINAL_THOUGHT,
                action,
            )
        if not template:
            return f"Observation: \nThought: \nAction: ```python\n{action}\n```"
        action_block = re.search(
            r"(?i)(Action:\s*```\w*\n)[\s\S]*?(```)",
            template,
        )
        if action_block:
            return (
                template[: action_block.start(1)]
                + f"Action: ```python\n{action}\n```"
                + template[action_block.end(2) :]
            )
        return template + f"\nAction: ```python\n{action}\n```"

    def _action_preview_from_response(self, response: str) -> str:
        """One-line preview of the first agent call in a policy response (for retry UI)."""
        code = extract_first_agent_function(response or "")
        if not code:
            return ""
        first_line = (code.strip().split("\n")[0] or "").strip()
        return first_line[:200] + ("..." if len(first_line) > 200 else "")

    def _call_policy_batches(
        self,
        messages: List[Dict],
        num_responses: int,
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
        last_response_meta_ref: Optional[Dict] = None,
        extra_body: Optional[Dict] = None,
    ) -> List[str]:
        responses: List[str] = []
        for batch_size in _split_to_batches(
            num_responses, batch_size=DEFAULT_BATCH_SIZE
        ):
            build_start = time.time()
            payload = {
                "model": self.policy_model,
                "messages": messages,
                "n": batch_size,
                "max_completion_tokens": self.max_tokens,
            }
            if extra_body:
                payload["extra_body"] = extra_body
            self._record_elapsed_since("building_s", build_start)
            send_start = time.time()
            try:
                batch_responses = self.llm_client.call_llm(
                    payload,
                    model=self.policy_model,
                    current_step_tokens_ref=current_step_tokens_ref,
                    policy_tokens_ref=policy_tokens_ref,
                    last_response_meta_ref=last_response_meta_ref,
                )
            finally:
                self._record_elapsed_since("sending_s", send_start)
            self.last_raw_policy_responses.extend(
                str(response) for response in (batch_responses or [])
            )
            responses.extend(batch_responses or [])
        return responses

    def _should_use_structured_policy(self) -> bool:
        from mm_agents.gta1.action_schema import structured_policy_enabled

        return structured_policy_enabled() and bool(
            getattr(self.llm_client, "use_vllm_policy", False)
        )

    def _per_candidate_thought(self) -> bool:
        return self.per_candidate_thought and self._should_use_structured_policy()

    def _build_policy_candidate(
        self,
        observation: str,
        thought: str,
        action: str,
    ) -> str:
        return (
            "Observation: "
            + observation
            + "\nThought: "
            + thought
            + "\nAction: ```python\n"
            + action
            + "\n```"
        )

    def _append_fail_done_candidates(
        self,
        candidates: List[str],
        observation: str,
        thought: str,
        actions: List[str],
    ) -> None:
        if not self.add_fail_done:
            return
        if self._per_candidate_thought():
            thought = SYNTHETIC_TERMINAL_THOUGHT
        normalized_actions = [
            (action or "").strip().replace(" ", "") for action in actions
        ]
        if not any("agent.fail()" in action for action in normalized_actions):
            candidates.append(
                self._build_policy_candidate(observation, thought, "agent.fail()")
            )
        if not any("agent.done()" in action for action in normalized_actions):
            candidates.append(
                self._build_policy_candidate(observation, thought, "agent.done()")
            )

    def _build_fallback_candidates(
        self,
        observation: str,
        thought: str,
        actions: List[str],
        thought_by_action: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        thought_by_action = thought_by_action or {}
        return [
            self._build_policy_candidate(
                observation, thought_by_action.get(action) or thought, action
            )
            for action in actions
        ]
