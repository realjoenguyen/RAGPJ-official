"""Single-call-K policy generation flow for the Policy component."""

import json
import re
import time
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.action_schema import (
    append_structured_policy_instruction,
    extract_structured_policy_fragments,
    parse_structured_policy_response,
    structured_candidate_thoughts,
    structured_policy_extra_body,
)
from mm_agents.gta1.prompt_policy_K_actions_retry import (
    SINGLE_CALL_K_RETRY_PROMPT_ADAPTIVE,
    SINGLE_CALL_K_RETRY_PROMPT,
    SINGLE_CALL_K_STRUCTURED_RETRY_PROMPT_ADAPTIVE,
    SINGLE_CALL_K_STRUCTURED_RETRY_PROMPT,
)
from mm_agents.gta1.prompt_with_answer import filter_answer_prompt
from mm_agents.gta1.components.message_builder import move_step_counter_to_prompt_end
from mm_agents.gta1.utils.errors import (
    PolicyCandidateBatchExhaustedError,
    VLLMUnavailableError,
)
from mm_agents.gta1.utils.prompt_screenshot_dedupe import deduplicate_prompt_screenshots
from mm_agents.gta1.components.policy_utils import _truncate_repetition
from mm_agents.gta1.utils.parsing_utils import extract_first_agent_function


class PolicySingleCallKMixin:
    """Single-call-K policy flow: one LLM call produces K candidate actions."""

    def _split_single_call_k_parts(self, text: str) -> List[str]:
        delim = self.policy_candidate_delim
        if delim in text:
            match = re.search(r"(?:^|\n)Action:\s*", text, re.IGNORECASE)
            actions_area = text[match.start() :].strip() if match else text
            return [part.strip() for part in actions_area.split(delim) if part.strip()]
        matches = list(re.finditer(r"(?im)(^|\n)Action:\s*", text))
        parts: List[str] = []
        for idx, match in enumerate(matches):
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            block = text[match.start() : end].strip()
            if block:
                parts.append(block)
        return parts

    def _extract_single_call_k_action_section(self, part: str) -> str:
        match = re.search(r"(?:^|\n)Action:\s*", part, re.IGNORECASE)
        action_section = part[match.start() :].strip() if match else f"Action:\n{part}"
        code_block = re.search(
            r"```(?:\w*\n[\s\S]*?|agent\.[\s\S]*?)```", action_section
        )
        return action_section[: code_block.end()] if code_block else action_section

    @staticmethod
    def _hint_for_invalid_action(action_line: str) -> str:
        """Return a one-line corrective hint for known small-model mistakes."""
        stripped = action_line.strip()
        if re.match(r"^agent\.right_click\(", stripped):
            return (
                "Hint: there is no agent.right_click(). "
                "Use agent.click(instruction=..., button_type='right')."
            )
        if re.match(r"^agent\.double_click\(", stripped):
            return (
                "Hint: there is no agent.double_click(). "
                "Use agent.click(instruction=..., num_clicks=2)."
            )
        if re.match(r"^agent\.hotkey\([^)]*\bpress_keys\s*=", stripped):
            return (
                "Hint: agent.hotkey() takes ONLY keys=[...]. "
                "For a combo like Alt+F11, use agent.hotkey(keys=['alt','f11']). "
                "For modifier+sequence, use agent.hold_and_press(hold_keys=[...], press_keys=[...])."
            )
        return ""

    def _validate_single_call_k_tool(
        self,
        action_line: str,
        idx: int,
    ) -> Tuple[bool, str]:
        match = re.match(r"^\s*agent\.([a-zA-Z_]\w*)\s*\(", action_line.strip())
        tool_name = match.group(1) if match else None
        if tool_name and tool_name in self._allowed_agent_methods:
            return True, ""
        allowed = ", ".join(sorted(self._allowed_agent_methods))
        return (
            False,
            f"Candidate {idx}: invalid agent method {tool_name!r}. Allowed methods: {allowed}.",
        )

    def _parse_single_call_k_candidate(
        self,
        part: str,
        idx: int,
    ) -> Tuple[Optional[str], List[str]]:
        action_section = self._extract_single_call_k_action_section(part)
        codes = self.response_parser.parse_code_from_policy_response(action_section)
        if not codes:
            return (
                None,
                [f"Candidate {idx}: failed to extract code from Action block"],
            )
        action_line = extract_first_agent_function("\n".join(codes))
        if not action_line:
            return None, [f"Candidate {idx}: no valid agent.*(...) call found"]
        is_valid_tool, error_message = self._validate_single_call_k_tool(
            action_line, idx
        )
        if not is_valid_tool:
            hint = self._hint_for_invalid_action(action_line)
            return None, [f"{error_message} {hint}".rstrip()]
        validation_response = (
            "Thought: Candidate validation.\n"
            f"Action: ```python\n{action_line.strip()}\n```"
        )
        is_valid_action, action_error = self.response_parser.isvalid(
            validation_response, verbose=False
        )
        if not is_valid_action:
            hint = self._hint_for_invalid_action(action_line)
            base = f"Candidate {idx}: {action_error}"
            return None, [f"{base} {hint}".rstrip()]
        return action_line.strip(), []

    def parse_single_call_k_output(
        self,
        raw_text: str,
        k: int,
        *,
        adaptive_policy: Optional[bool] = None,
        terminal_only: bool = False,
    ) -> Tuple[str, str, List[str], List[str]]:
        """Parse single-call K output into (observation, thought, actions, errors)."""
        if not raw_text or not raw_text.strip():
            return "", "", [], ["Empty response"]
        text = raw_text.strip()
        observation = (
            self.response_parser.parse_observation_caption_from_policy_response(text)
        )
        thought = self.response_parser.parse_thought_from_policy_response(text)
        errors = (
            ['Thought is empty or missing ("Thought:" ... "Action:")']
            if not thought
            else []
        )
        parts = self._split_single_call_k_parts(text)
        if not parts:
            errors.append(
                'No action candidates found (missing "Action:" blocks or invalid format)'
            )
        actions: List[str] = []
        seen_terminal_types = set()
        allowed_terminal_types = {"done", "fail"}
        if self.allow_answer:
            allowed_terminal_types.add("answer")
        for idx, part in enumerate(parts, start=1):
            action, candidate_errors = self._parse_single_call_k_candidate(part, idx)
            errors.extend(candidate_errors)
            if action is not None:
                method_match = re.match(r"^\s*agent\.([a-zA-Z_]\w*)\s*\(", action)
                method = method_match.group(1) if method_match else None
                if terminal_only and method not in allowed_terminal_types:
                    errors.append(
                        f"Candidate {idx}: final step permits only "
                        + ", ".join(sorted(allowed_terminal_types))
                    )
                    continue
                if terminal_only and method in seen_terminal_types:
                    errors.append(
                        f"Candidate {idx}: duplicate final action type {method!r}"
                    )
                    continue
                if (
                    terminal_only
                    and method == "done"
                    and re.sub(r"\s+", "", action) != "agent.done()"
                ):
                    errors.append(
                        f"Candidate {idx}: final agent.done() must not use "
                        "return_value variants"
                    )
                    continue
                actions.append(action)
                if terminal_only:
                    seen_terminal_types.add(method)
        requested = max(1, int(k))
        use_adaptive_policy = (
            self.adaptive_policy if adaptive_policy is None else bool(adaptive_policy)
        )
        if use_adaptive_policy:
            if not (1 <= len(actions) <= requested):
                if requested == 1:
                    errors.append("Expected exactly 1 valid action, got 0")
                else:
                    errors.append(
                        f"Expected 1 to {requested} valid actions, got {len(actions)}"
                    )
        elif len(actions) != requested:
            errors.append(
                f"Expected exactly {requested} valid actions, got {len(actions)}"
            )
        return observation, thought, actions, errors

    def _make_single_call_k_retry_prompt(
        self,
        k: int,
        error_messages: List[str],
        *,
        adaptive_policy: Optional[bool] = None,
        terminal_only: bool = False,
    ) -> str:
        use_adaptive_policy = (
            self.adaptive_policy if adaptive_policy is None else bool(adaptive_policy)
        )
        retry_template = (
            (
                SINGLE_CALL_K_STRUCTURED_RETRY_PROMPT_ADAPTIVE
                if use_adaptive_policy
                else SINGLE_CALL_K_STRUCTURED_RETRY_PROMPT
            )
            if self._should_use_structured_policy()
            else (
                SINGLE_CALL_K_RETRY_PROMPT_ADAPTIVE
                if use_adaptive_policy
                else SINGLE_CALL_K_RETRY_PROMPT
            )
        )
        retry_template = filter_answer_prompt(
            retry_template,
            allow_answer=self.allow_answer,
        )
        prompt = retry_template
        replacements = {
            "K": str(k),
            "DELIMITER": self.policy_candidate_delim,
            "error_messages": (
                "\n".join(error_messages)
                if error_messages
                else "No specific errors reported"
            ),
        }
        for key, value in replacements.items():
            prompt = prompt.replace(f"{{{{{key}}}}}", value)
            prompt = prompt.replace(f"{{{key}}}", value)
        if terminal_only:
            prompt += (
                "\nFinal step: return only one each of done/fail"
                + ("/answer" if self.allow_answer else "")
                + "; no nonterminal actions or done return_value variants."
            )
        return prompt

    def _build_single_call_k_call_messages(
        self,
        messages: List[Dict],
        current_step: int,
        retry_count: int,
        k: int,
        error_messages: List[str],
        *,
        adaptive_policy: Optional[bool] = None,
        terminal_only: bool = False,
    ) -> List[Dict]:
        use_adaptive_policy = (
            self.adaptive_policy if adaptive_policy is None else bool(adaptive_policy)
        )
        if retry_count == 0:
            call_messages = messages
        else:
            call_messages = messages.copy()
            call_messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": self._make_single_call_k_retry_prompt(
                                k,
                                error_messages,
                                adaptive_policy=use_adaptive_policy,
                                terminal_only=terminal_only,
                            ),
                        }
                    ],
                }
            )
        if self._should_use_structured_policy():
            call_messages = append_structured_policy_instruction(
                call_messages,
                k,
                adaptive_policy=use_adaptive_policy,
                diverse_actions=True,
                allow_answer=self.allow_answer,
                terminal_only=terminal_only,
                per_candidate_thought=self.per_candidate_thought,
            )
        call_messages = move_step_counter_to_prompt_end(call_messages)
        call_messages, duplicate_screenshots = deduplicate_prompt_screenshots(
            call_messages
        )
        if duplicate_screenshots and self.logger:
            self.logger.info(
                "Policy prompt replaced %d duplicate screenshot(s) "
                "with text references",
                duplicate_screenshots,
            )
        if self.log_prompts_fn:
            step = (
                current_step
                if retry_count == 0
                else f"{current_step} (retry {retry_count})"
            )
            self.log_prompts_fn("policy", call_messages, step=step)
        return call_messages

    def _extract_single_call_k_attempt_actions(
        self,
        raw_text: str,
        retry_count: int,
        num_retry: int,
        current_step: int,
    ) -> List[str]:
        parts = re.split(re.escape(self.policy_candidate_delim), raw_text)
        attempt_actions: List[str] = []
        log_lines = [
            f"single-call-k candidate actions (retry={retry_count}/{num_retry}, step={current_step}):"
        ]
        for idx, part in enumerate(parts, start=1):
            block_match = re.search(r"(?is)Action:\s*```(?:\w*\n)?([\s\S]*?)```", part)
            code_preview = ""
            if block_match:
                code = (block_match.group(1) or "").strip()
                code_preview = code.splitlines()[0] if code else ""
            else:
                inline_match = re.search(r"agent\.[a-zA-Z_]\w*\s*\([^\n]*", part)
                if inline_match:
                    code_preview = inline_match.group(0).strip()
            if code_preview:
                attempt_actions.append(code_preview)
                log_lines.append(f"  [{idx}] {code_preview}")
        if self.logger and len(log_lines) > 1:
            self.logger.info("\n".join(log_lines))
        return attempt_actions

    def _log_structured_single_call_k_attempt_actions(
        self,
        actions: List[str],
        retry_count: int,
        num_retry: int,
        current_step: int,
    ) -> List[str]:
        log_lines = [
            "single-call-k candidate actions "
            f"(retry={retry_count}/{num_retry}, step={current_step}):"
        ]
        for idx, action in enumerate(actions, start=1):
            log_lines.append(f"  [{idx}] {action}")
        if self.logger and len(log_lines) > 1:
            self.logger.info("\n".join(log_lines))
        return list(actions)

    def _log_single_call_k_parse(
        self,
        actions: List[str],
        parse_errors: List[str],
    ) -> None:
        if not self.logger:
            return
        parse_log = f"single-call-k parse: len(actions)={len(actions)}"
        if parse_errors:
            parse_log += f", len(parse_errors)={len(parse_errors)}"
        self.logger.info(parse_log)

    def _log_single_call_k_diagnostics(
        self,
        raw_text: str,
        error_messages: List[str],
        k: int,
        last_response_meta_ref: Dict,
        *,
        adaptive_policy: Optional[bool] = None,
    ) -> None:
        if not self.logger:
            return
        self.logger.info("single-call-k errors: %s", error_messages)
        action_block_count = len(re.findall(r"(?im)(^|\n)Action:\s*", raw_text))
        delim_present = self.policy_candidate_delim in raw_text
        finish_reason = last_response_meta_ref.get("finish_reason")
        completion_tokens = last_response_meta_ref.get("completion_tokens")
        if finish_reason == "length" or (
            isinstance(completion_tokens, (int, float))
            and int(completion_tokens) >= int(self.max_tokens) - 50
        ):
            likely = "Truncation (hit max_completion_tokens or finish_reason=length)"
        elif action_block_count < 1 and not delim_present:
            likely = "Format (model output no Action blocks and no delimiter)"
        elif action_block_count >= k or delim_present:
            use_adaptive_policy = (
                self.adaptive_policy
                if adaptive_policy is None
                else bool(adaptive_policy)
            )
            batch_desc = "1-to-K" if use_adaptive_policy else "exact-K"
            likely = (
                "Format "
                f"(parser could not extract a valid {batch_desc} action batch from {action_block_count} Action block(s))"
            )
        else:
            likely = f"Format (model output {action_block_count} Action block(s))"
        self.logger.info(
            "single-call-k diagnostic: raw_len=%d chars, delimiter_present=%s, "
            "Action_block_count=%d, finish_reason=%s, completion_tokens=%s, max_tokens=%s => %s",
            len(raw_text),
            delim_present,
            action_block_count,
            finish_reason,
            completion_tokens,
            self.max_tokens,
            likely,
        )
        preview = (
            raw_text if len(raw_text) <= 4000 else raw_text[:4000] + "\n... [truncated]"
        )
        self.logger.info("single-call-k response on error:\n%s", preview)

    def _fallback_partial_single_call_k_candidates(
        self,
        observation: str,
        thought: str,
        actions: List[str],
        retry_candidate_actions: List[List[str]],
        retries_used: int,
        thought_by_action: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[str], List[List[str]], int]:
        unique_actions = list(dict.fromkeys(action for action in actions if action))
        fallback_thought = (
            thought or "Using partial policy response after retry exhaustion."
        )
        if self.logger:
            self.logger.warning(
                "Single-call-K retries exhausted; using %d partial candidate(s) instead of raising task ERROR.",
                len(unique_actions),
            )
        candidates = self._build_fallback_candidates(
            observation,
            fallback_thought,
            unique_actions,
            thought_by_action,
        )
        self._append_fail_done_candidates(
            candidates,
            observation,
            fallback_thought,
            unique_actions,
        )
        return candidates, retry_candidate_actions, retries_used

    def _parse_structured_single_call_k_attempt(
        self,
        raw_text: str,
        k: int,
        retry_count: int,
        max_retries: int,
        current_step: int,
        *,
        adaptive_policy: bool,
        terminal_only: bool,
    ) -> Tuple[str, bool, str, str, List[str], List[str], List[str]]:
        parse_text = raw_text
        repetition_truncated = False
        observation, thought, actions, parse_errors = parse_structured_policy_response(
            raw_text,
            k=k,
            allow_answer=self.allow_answer,
            adaptive_policy=adaptive_policy,
            terminal_only=terminal_only,
            per_candidate_thought=self.per_candidate_thought,
        )
        invalid_document_errors = {
            "Empty structured response",
            "Structured response is not valid JSON",
            "Structured response root must be an object",
        }
        if not actions and any(
            message in invalid_document_errors for message in parse_errors
        ):
            truncated_text, repetition_truncated = _truncate_repetition(raw_text)
            if repetition_truncated:
                raw_text = truncated_text
                parse_text = truncated_text
                if self.logger:
                    self.logger.warning(
                        "[single-call-k] Truncated policy response at runaway repetition (will retry or fail with parse errors)"
                    )
                observation, thought, actions, parse_errors = (
                    parse_structured_policy_response(
                        parse_text,
                        k=k,
                        allow_answer=self.allow_answer,
                        adaptive_policy=adaptive_policy,
                        terminal_only=terminal_only,
                        per_candidate_thought=self.per_candidate_thought,
                    )
                )
        if not actions and not terminal_only:
            recovered_thought, recovered_actions = extract_structured_policy_fragments(
                parse_text,
                allow_answer=self.allow_answer,
            )
            if recovered_actions:
                thought = thought or recovered_thought
                actions = recovered_actions
                parse_errors = list(parse_errors) + [
                    "Recovered partial structured action candidate(s) from incomplete JSON"
                ]
        attempt_actions = self._log_structured_single_call_k_attempt_actions(
            actions,
            retry_count,
            max_retries,
            current_step,
        )
        return (
            raw_text,
            repetition_truncated,
            observation,
            thought,
            actions,
            parse_errors,
            attempt_actions,
        )

    def _run_single_call_k_attempt(
        self,
        messages: List[Dict],
        current_step: int,
        retry_count: int,
        max_retries: int,
        k: int,
        error_messages: List[str],
        current_step_tokens_ref: Optional[Dict],
        policy_tokens_ref: Optional[Dict],
        last_response_meta_ref: Dict,
        *,
        adaptive_policy: Optional[bool] = None,
        terminal_only: bool = False,
    ) -> Tuple[str, bool, str, str, List[str], List[str], List[str]]:
        use_adaptive_policy = (
            self.adaptive_policy if adaptive_policy is None else bool(adaptive_policy)
        )
        build_start = time.time()
        call_messages = self._build_single_call_k_call_messages(
            messages,
            current_step,
            retry_count,
            k,
            error_messages,
            adaptive_policy=use_adaptive_policy,
            terminal_only=terminal_only,
        )
        use_structured_policy = self._should_use_structured_policy()
        extra_body = (
            structured_policy_extra_body(
                k,
                allow_answer=self.allow_answer,
                adaptive_policy=use_adaptive_policy,
                terminal_only=terminal_only,
                per_candidate_thought=self.per_candidate_thought,
            )
            if use_structured_policy
            else None
        )
        self._record_elapsed_since("building_s", build_start)
        raw = self._call_policy_batches(
            call_messages,
            1,
            current_step_tokens_ref,
            policy_tokens_ref,
            last_response_meta_ref=last_response_meta_ref,
            extra_body=extra_body,
        )
        processing_start = time.time()
        try:
            raw_text = raw[0] if raw else ""
            if use_structured_policy:
                result = self._parse_structured_single_call_k_attempt(
                    raw_text,
                    k,
                    retry_count,
                    max_retries,
                    current_step,
                    adaptive_policy=use_adaptive_policy,
                    terminal_only=terminal_only,
                )
                (
                    raw_text,
                    repetition_truncated,
                    observation,
                    thought,
                    actions,
                    parse_errors,
                    attempt_actions,
                ) = result
            else:
                raw_text, repetition_truncated = _truncate_repetition(raw_text)
                if repetition_truncated and self.logger:
                    self.logger.warning(
                        "[single-call-k] Truncated policy response at runaway repetition (will retry or fail with parse errors)"
                    )
                attempt_actions = self._extract_single_call_k_attempt_actions(
                    raw_text, retry_count, max_retries, current_step
                )
                observation, thought, actions, parse_errors = (
                    self.parse_single_call_k_output(
                        raw_text,
                        k=k,
                        adaptive_policy=use_adaptive_policy,
                        terminal_only=terminal_only,
                    )
                )
            self._log_single_call_k_parse(actions, parse_errors)
            return (
                raw_text,
                repetition_truncated,
                observation,
                thought,
                actions,
                parse_errors,
                attempt_actions,
            )
        finally:
            self._record_elapsed_since("processing_s", processing_start)

    def _single_call_k_retry_errors(
        self,
        raw_text: str,
        parse_errors: List[str],
        unique_action_count: int,
        repetition_truncated: bool,
        k: int,
        last_response_meta_ref: Dict,
        *,
        adaptive_policy: bool,
    ) -> List[str]:
        expected_count = f"1 to {k}" if adaptive_policy else f"exactly {k}"
        error_messages = parse_errors or [
            f"Expected {expected_count} unique valid actions, got {unique_action_count} after deduplication"
        ]
        if repetition_truncated:
            error_messages = [
                "Output contained repetitive text (truncated). Output the required format without repeating the same phrase."
            ] + list(error_messages)
        if last_response_meta_ref.get("finish_reason") == "length":
            # Guided JSON closes the string at a raw `"` inside thought; the model
            # then emits only whitespace until max_tokens. _truncate_repetition may
            # have already stripped that whitespace, so it is optional here.
            if '"action_candidates"' not in (raw_text or "") and re.search(
                r'(?<!\\)"[ \t\r\n]*\Z', raw_text or ""
            ):
                hint = (
                    "Output broke at a raw double quote inside the thought string, "
                    "then padded with whitespace until the token limit. Never write "
                    'a raw " inside the thought; quote tutorial text with single '
                    "quotes instead. Return the required candidates."
                )
            else:
                hint = (
                    f"Output hit the {self.max_tokens}-token limit and was cut off. "
                    "Keep the thought brief and each candidate short (short formulas, "
                    "no repeated literal text); still return the required candidates."
                )
            error_messages = [hint] + list(error_messages)
        self._log_single_call_k_diagnostics(
            raw_text,
            error_messages,
            k,
            last_response_meta_ref,
            adaptive_policy=adaptive_policy,
        )
        return error_messages

    def _raise_single_call_k_candidate_batch_exhausted(
        self,
        raw_text: str,
        error_messages: List[str],
        retry_candidate_actions: List[List[str]],
    ) -> None:
        resp_preview = (
            raw_text if len(raw_text) <= 2000 else raw_text[:2000] + "\n... [truncated]"
        )
        if not resp_preview or not resp_preview.strip():
            resp_preview = "(empty - policy vLLM returned no text; possible timeout, overload, or max_tokens)"
        if self.logger:
            self.logger.warning(
                "No valid single-call K response from policy (exhausted retries); "
                "raising task ERROR. Last response:\n%s",
                resp_preview,
            )
        try:
            retry_json = json.dumps(retry_candidate_actions)
        except Exception:
            retry_json = "[]"
        formatted_errors = "; ".join(str(message) for message in (error_messages or []))
        message = (
            "Single-call-K policy retries were exhausted with invalid candidate "
            "batches; marking task ERROR instead of emitting agent.fail()."
            + "\nError messages: "
            + formatted_errors
            + "\nSINGLE_CALL_K_RETRY_ACTIONS_JSON: "
            + retry_json
        )
        raise PolicyCandidateBatchExhaustedError(
            message,
            error_messages=error_messages,
            retry_candidate_actions=retry_candidate_actions,
            raw_text=raw_text,
        )

    def generate_responses_single_call_k(
        self,
        messages: List[Dict],
        num_responses: int,
        current_step: int = 1,
        current_step_tokens_ref: Optional[Dict] = None,
        policy_tokens_ref: Optional[Dict] = None,
        max_retries: int = 5,
        final_step: bool = False,
    ) -> Tuple[List[str], List[List[str]], int]:
        """Generate K responses, or 1-K terminal responses on the final step."""
        self._reset_request_timing_breakdown()
        k = int(num_responses)
        terminal_only = bool(final_step)
        use_adaptive_policy = self.adaptive_policy or terminal_only
        self.last_raw_policy_responses = []
        retry_count = 0
        error_messages: List[str] = []
        retry_candidate_actions: List[List[str]] = []
        raw_text = ""
        last_response_meta_ref: Dict = {}
        best_partial_observation = ""
        best_partial_thought = ""
        best_partial_actions: List[str] = []
        best_partial_thought_by_action: Dict[str, str] = {}
        per_candidate_thought = self._per_candidate_thought()
        while retry_count <= max_retries:
            last_response_meta_ref.pop("finish_reason", None)
            try:
                (
                    raw_text,
                    repetition_truncated,
                    observation,
                    thought,
                    actions,
                    parse_errors,
                    attempt_actions,
                ) = self._run_single_call_k_attempt(
                    messages,
                    current_step,
                    retry_count,
                    max_retries,
                    k,
                    error_messages,
                    current_step_tokens_ref,
                    policy_tokens_ref,
                    last_response_meta_ref,
                    adaptive_policy=use_adaptive_policy,
                    terminal_only=terminal_only,
                )
            except VLLMUnavailableError as exc:
                retry_candidate_actions.append([])
                exc.retry_candidate_actions = retry_candidate_actions
                exc.error_messages = [str(exc)]
                raise
            retry_candidate_actions.append(attempt_actions)
            unique_actions = list(dict.fromkeys(action for action in actions if action))
            thought_by_action = (
                structured_candidate_thoughts(raw_text, allow_answer=self.allow_answer)
                if per_candidate_thought
                else {}
            )
            if unique_actions and (len(unique_actions) <= k or not use_adaptive_policy):
                best_partial_observation = observation
                best_partial_thought = thought
                best_partial_actions = unique_actions
                best_partial_thought_by_action = thought_by_action
            if (
                not parse_errors
                and (thought or per_candidate_thought)
                and (
                    len(unique_actions) == k
                    or (use_adaptive_policy and 1 <= len(unique_actions) <= k)
                )
                and len(actions) == len(unique_actions)
            ):
                candidates = self._build_fallback_candidates(
                    observation, thought, unique_actions, thought_by_action
                )
                self._append_fail_done_candidates(
                    candidates, observation, thought, unique_actions
                )
                return candidates, retry_candidate_actions, retry_count
            error_messages = self._single_call_k_retry_errors(
                raw_text,
                parse_errors,
                len(unique_actions),
                repetition_truncated,
                k,
                last_response_meta_ref,
                adaptive_policy=use_adaptive_policy,
            )
            retry_count += 1
        if best_partial_actions:
            return self._fallback_partial_single_call_k_candidates(
                best_partial_observation,
                best_partial_thought,
                best_partial_actions,
                retry_candidate_actions,
                max_retries,
                best_partial_thought_by_action,
            )
        self._raise_single_call_k_candidate_batch_exhausted(
            raw_text, error_messages, retry_candidate_actions
        )
