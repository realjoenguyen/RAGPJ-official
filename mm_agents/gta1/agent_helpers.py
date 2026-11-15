import os
import re
import time
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.components.judge_rag import _rag_parts_to_content
from mm_agents.gta1.components.message_builder import MessageBuilder
from mm_agents.gta1.prompt_action_space import AGENT_CLASS
from mm_agents.gta1.prompt_policy_vanilla import (
    POLICY_VANILLA_SYSTEM,
    POLICY_VANILLA_SYSTEM_WITH_TUTORIAL,
)
from mm_agents.gta1.prompt_with_answer import filter_answer_prompt
from mm_agents.gta1.utils.parsing_utils import extract_first_agent_function


DEFAULT_TASK_PROMPT_MAX_STEPS = 10


_THOUGHT_RE = re.compile(
    r"Thought:\s*\n?(.*?)(?=\n(?:Action|Observation):|\Z)",
    re.DOTALL | re.IGNORECASE,
)


def _coerce_optional_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def extract_thought(response_text: str) -> str:
    """Extract the policy response Thought block, or return an empty string."""
    match = _THOUGHT_RE.search(response_text or "")
    return match.group(1).strip() if match else ""


def build_history_content(self, instruction: str, obs: Dict) -> Tuple[List[Dict], int]:
    """Build full history content for the policy."""
    self.message_builder.current_step = self.current_step
    current_step_thought = getattr(self, "_current_step_thought_for_history", None)
    return self.message_builder.build_history_content(
        instruction=instruction,
        obs=obs,
        thoughts=self.thoughts,
        actions=self.actions,
        current_step_thought=current_step_thought,
        observations=self.observations,
    )


def build_policy_tutorial_parts(self) -> Optional[List[Dict]]:
    """Build content parts for policy RAG."""
    if not (
        self.policy_rag_context
        or self.policy_rag_image_paths
        or (self.policy_rag_parts and len(self.policy_rag_parts) > 0)
    ):
        return None
    return _rag_parts_to_content(
        rag_parts=self.policy_rag_parts,
        rag_context=self.policy_rag_context,
        rag_image_paths=self.policy_rag_image_paths or None,
        max_rag_image_pixels=self.max_image_pixels,
    )


def build_policy_messages(self, instruction: str, obs: Dict) -> List[Dict]:
    """Build the message history for the policy."""
    self.message_builder.current_step = self.current_step
    policy_tutorial_parts = self._build_policy_tutorial_parts()
    if self.vannila:
        user_content, _ = self.message_builder.build_policy_vanilla_user_content(
            instruction=instruction,
            obs=obs,
            thoughts=self.thoughts,
            actions=self.actions,
            policy_tutorial_parts=policy_tutorial_parts,
            observations=self.observations,
        )
        base_prompt = (
            POLICY_VANILLA_SYSTEM_WITH_TUTORIAL
            if policy_tutorial_parts
            else POLICY_VANILLA_SYSTEM
        )
        system_prompt = base_prompt.replace(
            "{CLIENT_PASSWORD}", self.client_password or ""
        )
        system_prompt = filter_answer_prompt(
            system_prompt,
            allow_answer=getattr(self, "allow_answer", False),
        )
        return [
            {
                "role": "system",
                "content": [{"type": "text", "text": system_prompt}],
            },
            {"role": "user", "content": user_content},
        ]
    return self.message_builder.build_policy_messages(
        instruction=instruction,
        obs=obs,
        thoughts=self.thoughts,
        actions=self.actions,
        policy_tutorial_parts=policy_tutorial_parts,
        observations=self.observations,
    )


def select_candidate(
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
    """Select the best candidate action."""
    judge_start = time.time()
    # Pass only the clean agent.*() call to the judge, not the full
    # Observation+Thought+Action text that valid_responses may contain.
    clean_actions = [
        extract_first_agent_function(p["action"]) or p["action"]
        for p in proposed_actions
    ]
    _, explaining, selected_idx = self.judge.select(
        instruction,
        obs["screenshot"],
        clean_actions,
        history_entries,
        current_step=self.current_step,
        max_steps=self.max_steps,
        current_step_tokens_ref=current_step_tokens_ref,
        select_tokens_ref=select_tokens_ref,
        rag_context=self.judge_rag_context,
        rag_image_paths=self.judge_rag_image_paths or None,
        rag_parts=self.judge_rag_parts,
        final_step_terminal_only=getattr(self, "final_step_terminal_only", True),
    )
    judge_call_s = time.time() - judge_start
    return (selected_idx, explaining, judge_call_s)


def ensure_fail_done_among_proposals(
    self,
    valid_responses: List[str],
    proposed_actions: List[Dict],
) -> Tuple[List[str], List[Dict]]:
    """Ensure synthetic fail/done candidates exist when requested."""

    def _norm(s: str) -> str:
        return (s or "").strip().replace(" ", "")

    has_fail = any("agent.fail()" in _norm(p["action"]) for p in proposed_actions)
    has_done = any("agent.done()" in _norm(p["action"]) for p in proposed_actions)
    template = valid_responses[0] if valid_responses else ""
    if not has_fail:
        fail_response = self.policy.make_terminal_response(template, "agent.fail()")
        valid_responses.append(fail_response)
        proposed_actions.append({"action": "agent.fail()"})
    if not has_done:
        done_response = self.policy.make_terminal_response(template, "agent.done()")
        valid_responses.append(done_response)
        proposed_actions.append({"action": "agent.done()"})
    return valid_responses, proposed_actions


def log_prompts_if_debug(
    self, role: str, messages: List[Dict], step: Optional[int] = None
) -> None:
    """Append unfolded prompts to debug logs when prompts logging is enabled."""
    has_run_log = bool(getattr(self, "prompts_log_path", None))
    has_task_dir = bool(getattr(self, "task_result_dir", None))
    if not has_run_log and not has_task_dir:
        return
    try:
        effective_step = _coerce_optional_int(step)
        if effective_step is None and step is None:
            effective_step = _coerce_optional_int(getattr(self, "current_step", 0) or 0)
        step_suffix = f" (step {effective_step})" if effective_step is not None else ""
        header = f"\n{'=' * 60}\n{role.upper()}{step_suffix}\n{'=' * 60}\n"
        body = MessageBuilder.unfold_messages_to_prompt(messages)
        body = body.replace(AGENT_CLASS, "AGENT_CLASS")
        chunk = header + body + "\n"

        if has_run_log:
            with open(self.prompts_log_path, "a", encoding="utf-8") as f:
                f.write(chunk)
                f.flush()
            latest_path = os.path.join(
                os.path.dirname(self.prompts_log_path), "latest_prompts.log"
            )
            try:
                with open(latest_path, "a", encoding="utf-8") as f:
                    f.write(chunk)
                    f.flush()
            except OSError:
                pass

        task_result_dir = getattr(self, "task_result_dir", None)
        max_task_steps = _coerce_optional_int(
            getattr(self, "task_prompt_max_steps", DEFAULT_TASK_PROMPT_MAX_STEPS) or 0
        )
        max_task_steps = max_task_steps if max_task_steps is not None else 0
        task_prompt_path = None
        should_write_task_prompt = (
            task_result_dir
            and effective_step is not None
            and effective_step > 0
            and effective_step <= max_task_steps
        )
        if should_write_task_prompt:
            role_key = (role or "unknown").strip().lower().replace("-", "_")
            section_key = (role_key, int(effective_step))
            written = getattr(self, "_task_prompt_sections_written", set())
            # GT horizon policy can issue multiple candidate/retry prompts for
            # the same logical step. Keep every section so the task page can
            # pair each prompt with its raw response.
            dedupe_task_prompt = role_key != "gt_horizon_policy"
            if not dedupe_task_prompt or section_key not in written:
                os.makedirs(task_result_dir, exist_ok=True)
                task_prompt_path = os.path.join(
                    task_result_dir, f"task_prompt_{role_key}.log"
                )
                with open(task_prompt_path, "a", encoding="utf-8") as f:
                    f.write(chunk)
                    f.flush()
                if dedupe_task_prompt:
                    written.add(section_key)
                    self._task_prompt_sections_written = written

        if getattr(self, "logger", None):
            step_part = f" step {effective_step}" if effective_step is not None else ""
            self.logger.info(
                "Logged %s prompt%s%s%s",
                role,
                step_part,
                f" to {self.prompts_log_path}" if has_run_log else "",
                f" and {task_prompt_path}" if task_prompt_path else "",
            )
    except Exception as exc:
        if getattr(self, "logger", None):
            self.logger.warning("Failed to write prompts log: %s", exc)
