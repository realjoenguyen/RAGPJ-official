"""Vanilla (multi-call N) policy generation flow for the Policy component."""

import json
import time
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.action_schema import (
    parse_structured_policy_response,
    structured_policy_extra_body,
    structured_policy_instruction,
)
from mm_agents.gta1.prompt_policy_vanilla_retry import RETRY_PROMPT
from mm_agents.gta1.prompt_with_answer import filter_answer_prompt
from mm_agents.gta1.utils.prompt_screenshot_dedupe import deduplicate_prompt_screenshots
from mm_agents.gta1.components.policy_utils import (
    REPETITION_TRUNCATION_ERROR,
    _bound_error_messages,
    _format_forbidden_actions,
    _format_retry_error_messages,
    _sanitize_batch_responses,
)


class PolicyVanillaMixin:
    """Vanilla policy flow: N independent LLM calls with retry logic."""

    @staticmethod
    def _content_to_parts(content) -> List[Dict]:
        if isinstance(content, str):
            return [{"type": "text", "text": content}]
        if isinstance(content, list):
            return [dict(part) if isinstance(part, dict) else part for part in content]
        return [{"type": "text", "text": str(content)}]

    @staticmethod
    def _messages_contain_structured_instruction(messages: List[Dict]) -> bool:
        needle = "Return only JSON matching the structured action schema."
        for message in messages:
            for part in PolicyVanillaMixin._content_to_parts(message.get("content")):
                if (
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and needle in str(part.get("text", ""))
                ):
                    return True
        return False

    def _merge_vanilla_user_messages(
        self,
        messages: List[Dict],
        extra_instruction: Optional[str] = None,
    ) -> List[Dict]:
        merged_messages: List[Dict] = []
        merged_user_content: List[Dict] = []
        for message in messages:
            if message.get("role") != "user":
                merged_messages.append(message)
                continue
            if merged_user_content:
                merged_user_content.append({"type": "text", "text": "\n\n"})
            merged_user_content.extend(self._content_to_parts(message.get("content")))

        if extra_instruction:
            if merged_user_content:
                merged_user_content.append(
                    {"type": "text", "text": "\n\n" + extra_instruction}
                )
            else:
                merged_user_content.append({"type": "text", "text": extra_instruction})

        if merged_user_content:
            merged_messages.append({"role": "user", "content": merged_user_content})
        return merged_messages

    def _maybe_log_truncated_attempt(
        self, truncated_flags: List[bool], is_retry: bool
    ) -> None:
        if not any(truncated_flags) or not self.logger:
            return
        label = (
            "[vanilla] Truncated retry policy response"
            if is_retry
            else "[vanilla] Truncated policy response"
        )
        self.logger.warning("%s at runaway repetition before validation", label)

    def _record_attempt_previews(
        self,
        retry_candidate_actions: List[List[str]],
        responses: List[str],
    ) -> None:
        previews: List[str] = []
        for response in responses:
            preview = self._action_preview_from_response(response)
            if preview:
                previews.append(preview)
        retry_candidate_actions.append(previews)

    def _validate_policy_attempt(
        self,
        responses: List[str],
        truncated_flags: List[bool],
        forbidden_action_previews: List[str],
    ) -> Tuple[List[str], List[str]]:
        valid_responses: List[str] = []
        error_messages: List[str] = []
        for response, was_truncated in zip(responses, truncated_flags):
            is_valid, error_message = self.response_parser.isvalid(
                response, verbose=True
            )
            if is_valid:
                valid_responses.append(response)
                continue
            action_preview = self._action_preview_from_response(response)
            if action_preview:
                forbidden_action_previews.append(action_preview)
            error_messages.append(
                REPETITION_TRUNCATION_ERROR if was_truncated else error_message
            )
        return valid_responses, _bound_error_messages(error_messages)

    def _build_vanilla_call_messages(
        self,
        messages: List[Dict],
        *,
        dedupe_screenshots: bool = True,
    ) -> List[Dict]:
        extra_instruction = None
        if self._should_use_structured_policy() and not (
            self._messages_contain_structured_instruction(messages)
        ):
            extra_instruction = structured_policy_instruction(
                1,
                allow_answer=self.allow_answer,
            )
        call_messages = self._merge_vanilla_user_messages(
            messages,
            extra_instruction=extra_instruction,
        )
        if not dedupe_screenshots:
            return call_messages
        call_messages, duplicate_screenshots = deduplicate_prompt_screenshots(
            call_messages
        )
        if duplicate_screenshots and self.logger:
            self.logger.info(
                "Policy prompt replaced %d duplicate screenshot(s) "
                "with text references",
                duplicate_screenshots,
            )
        return call_messages

    def _structured_vanilla_extra_body(self) -> Optional[Dict]:
        if not self._should_use_structured_policy():
            return None
        return structured_policy_extra_body(
            1,
            allow_answer=self.allow_answer,
        )

    def _validate_structured_vanilla_attempt(
        self,
        responses: List[str],
        truncated_flags: List[bool],
        forbidden_action_previews: List[str],
    ) -> Tuple[List[str], List[str], List[str]]:
        valid_responses: List[str] = []
        attempt_actions: List[str] = []
        error_messages: List[str] = []
        for idx, (response, was_truncated) in enumerate(
            zip(responses, truncated_flags), start=1
        ):
            if was_truncated:
                error_messages.append(REPETITION_TRUNCATION_ERROR)
                continue
            observation, thought, actions, parse_errors = (
                parse_structured_policy_response(
                    response,
                    k=1,
                    allow_answer=self.allow_answer,
                )
            )
            attempt_actions.extend(actions)
            if parse_errors:
                error_messages.extend(
                    f"Candidate {idx}: {message}" for message in parse_errors
                )
                continue
            candidate = self._build_policy_candidate(observation, thought, actions[0])
            is_valid, error_message = self.response_parser.isvalid(
                candidate, verbose=True
            )
            if is_valid:
                valid_responses.append(candidate)
                continue
            forbidden_action_previews.append(actions[0])
            error_messages.append(f"Candidate {idx}: {error_message}")
        return (
            valid_responses,
            attempt_actions,
            _bound_error_messages(error_messages),
        )

    def _run_vanilla_attempt(
        self,
        messages: List[Dict],
        num_responses: int,
        retry_candidate_actions: List[List[str]],
        forbidden_action_previews: List[str],
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
        *,
        is_retry: bool,
    ) -> Tuple[List[str], List[str]]:
        raw_responses = self._call_policy_batches(
            messages,
            num_responses,
            current_step_tokens_ref,
            policy_tokens_ref,
            extra_body=self._structured_vanilla_extra_body(),
        )
        processing_start = time.time()
        try:
            responses, truncated_flags = _sanitize_batch_responses(raw_responses)
            self._maybe_log_truncated_attempt(truncated_flags, is_retry)
            if self._should_use_structured_policy():
                valid_responses, attempt_actions, error_messages = (
                    self._validate_structured_vanilla_attempt(
                        responses,
                        truncated_flags,
                        forbidden_action_previews,
                    )
                )
                retry_candidate_actions.append(attempt_actions)
                return valid_responses, error_messages
            self._record_attempt_previews(retry_candidate_actions, responses)
            return self._validate_policy_attempt(
                responses,
                truncated_flags,
                forbidden_action_previews,
            )
        finally:
            self._record_elapsed_since("processing_s", processing_start)

    def _build_retry_messages(
        self,
        messages: List[Dict],
        error_messages: List[str],
        forbidden_action_previews: List[str],
    ) -> List[Dict]:
        retry_prompt = filter_answer_prompt(
            RETRY_PROMPT,
            allow_answer=self.allow_answer,
        ).format(error_messages=_format_retry_error_messages(error_messages))
        forbidden_actions_text = _format_forbidden_actions(forbidden_action_previews)
        if forbidden_actions_text:
            retry_prompt += (
                "\n\nDo NOT repeat these invalid actions from previous attempts:\n"
                f"{forbidden_actions_text}"
            )
        retry_messages = messages.copy()
        retry_messages.append(
            {"role": "user", "content": [{"type": "text", "text": retry_prompt}]}
        )
        return retry_messages

    def _raise_no_valid_policy_responses(
        self,
        error_messages: List[str],
        retry_candidate_actions: List[List[str]],
    ) -> None:
        try:
            retry_json = json.dumps(retry_candidate_actions)
        except Exception:
            retry_json = "[]"
        raise ValueError(
            f"No valid responses from policy. Error messages: {_format_retry_error_messages(error_messages)}\n"
            f"SINGLE_CALL_K_RETRY_ACTIONS_JSON: {retry_json}"
        )

    def _build_vanilla_failure_fallback(
        self,
        error_messages: List[str],
        retry_candidate_actions: List[List[str]],
    ) -> str:
        try:
            retry_json = json.dumps(retry_candidate_actions)
        except Exception:
            retry_json = "[]"
        formatted_errors = _format_retry_error_messages(error_messages)
        if self.logger:
            self.logger.warning(
                "No valid vanilla policy response after retries; "
                "falling back to agent.fail(). Error messages: %s",
                formatted_errors,
            )
        return (
            "Observation: \n"
            "Thought: Vanilla policy retries were exhausted with invalid responses, "
            "so the agent is failing this task instead of raising an infrastructure error.\n\n"
            f"Error messages: {formatted_errors}\n"
            f"Retry actions JSON: {retry_json}\n"
            "Action: ```python\nagent.fail()\n```"
        )

    def generate_responses(
        self,
        messages: List[Dict],
        num_responses: int,
        current_step: int = 1,
        current_step_tokens_ref: Optional[Dict] = None,
        policy_tokens_ref: Optional[Dict] = None,
        max_retries: int = 3,
    ) -> Tuple[List[str], List[List[str]], int]:
        """Generate multiple policy responses with retry logic.

        Returns:
            (valid_responses, retry_candidate_actions, retries_used)
            retry_candidate_actions: list of lists, one per attempt (initial + retries),
            each a list of action preview strings for that attempt (for monitor --vanilla).
            retries_used: number of retries consumed (for shared budget tracking).
        """
        self._reset_request_timing_breakdown()
        build_start = time.time()
        call_messages = self._build_vanilla_call_messages(messages)
        if self.log_prompts_fn:
            self.log_prompts_fn("policy", call_messages, step=current_step)
        self.last_raw_policy_responses = []
        self._record_elapsed_since("building_s", build_start)
        retry_candidate_actions: List[List[str]] = []
        forbidden_action_previews: List[str] = []
        valid_responses, error_messages = self._run_vanilla_attempt(
            call_messages,
            num_responses,
            retry_candidate_actions,
            forbidden_action_previews,
            current_step_tokens_ref,
            policy_tokens_ref,
            is_retry=False,
        )
        if self.logger:
            self.logger.info("Error messages: %s", error_messages)
        retry_count = 0
        while len(valid_responses) < num_responses and retry_count < max_retries:
            retry_count += 1
            remaining = num_responses - len(valid_responses)
            if self.logger:
                self.logger.info(
                    "Retry %d/%d: Need %d more valid responses",
                    retry_count,
                    max_retries,
                    remaining,
                )
                self.logger.info(
                    "Error messages from previous attempt: %s", error_messages
                )
            build_start = time.time()
            retry_messages = self._build_retry_messages(
                messages,
                error_messages,
                forbidden_action_previews,
            )
            retry_call_messages = self._build_vanilla_call_messages(retry_messages)
            self._record_elapsed_since("building_s", build_start)
            attempt_valid, error_messages = self._run_vanilla_attempt(
                retry_call_messages,
                remaining,
                retry_candidate_actions,
                forbidden_action_previews,
                current_step_tokens_ref,
                policy_tokens_ref,
                is_retry=True,
            )
            valid_responses.extend(attempt_valid)
            if self.logger:
                self.logger.info("Retry error messages: %s", error_messages)
        if len(valid_responses) == 0:
            valid_responses.append(
                self._build_vanilla_failure_fallback(
                    error_messages,
                    retry_candidate_actions,
                )
            )
        if self.logger:
            self.logger.info(
                "Valid responses returned without response deduplication: %s",
                len(valid_responses),
            )
        return valid_responses[:num_responses], retry_candidate_actions, retry_count
