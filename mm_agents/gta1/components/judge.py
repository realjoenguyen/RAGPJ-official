"""
Judge component for GTA1 Agent.
Selects the best action from multiple policy responses using an LLM (OpenAI or vLLM).
"""

import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from mm_agents.gta1.prompt_gta1_judge import JUDGE_ROLE_PROMPT, JUDGE_ROLE_SELECTOR
from mm_agents.gta1.prompt_gta1_judge_common import SCORED_LAST_STEP_NOTE
from mm_agents.gta1.prompt_with_answer import (
    compact_action_space,
    filter_answer_prompt,
    shared_system_prompt,
)
from mm_agents.gta1.sampling_params import (
    apply_enable_thinking,
    DEFAULT_JUDGE_TEMPERATURE,
    DEFAULT_JUDGE_MAX_TOKENS,
)
from mm_agents.gta1.components.llm_client import (
    VLLM_UNAVAILABLE_RETRY_INTERVAL,
    VLLM_UNAVAILABLE_TIMEOUT,
)
from mm_agents.gta1.components.vllm_context_restart import (
    parse_context_length_error,
    restart_vllm_for_context_length,
)
from mm_agents.gta1.utils.prompt_screenshot_dedupe import (
    deduplicate_prompt_screenshots,
)
from mm_agents.gta1.components.judge_rag import _rag_parts_to_content
from mm_agents.gta1.components.judge_messages import (
    _split_judge_context_parts,
    _build_judge_user_content,
)
from mm_agents.gta1.components.response_parser import (
    is_done_selection_candidate,
)
from mm_agents.gta1.utils.errors import VLLMUnavailableError
from mm_agents.gta1.utils.remote_media import create_with_remote_media

logger = logging.getLogger("desktopenv.agent")

OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_SELECTION_MODEL = "o3"
MAX_RETRY_TIMES = 5
proxies = None


class Judge:
    """Selects best action from multiple planner responses using OpenAI or vLLM."""

    def __init__(
        self,
        build_history_content_fn: Callable[[str, Dict], Tuple[List[Any], int]],
        judge_model: str,
        policy_model: str,
        use_vllm_policy: bool,
        vllm_judge_client: Optional[Any] = None,
        vllm_judge_base_url: Optional[str] = None,
        vllm_policy_client: Optional[Any] = None,
        vllm_policy_base_url: Optional[str] = None,
        temperature: float = DEFAULT_JUDGE_TEMPERATURE,
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        repetition_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        enable_thinking: Optional[bool] = None,
        extract_answer_fn: Optional[Callable[[str, int], Dict]] = None,
        log_prompts_fn: Optional[Callable] = None,
        logger_instance: Optional[logging.Logger] = None,
        max_rag_image_pixels: Optional[int] = None,
        allow_answer: bool = False,
    ):
        self.build_history_content_fn = build_history_content_fn
        self.judge_model = judge_model
        self.policy_model = policy_model
        self.use_vllm_policy = use_vllm_policy
        self.vllm_judge_client = vllm_judge_client
        self.vllm_judge_base_url = vllm_judge_base_url
        self.vllm_policy_client = vllm_policy_client
        self.vllm_policy_base_url = vllm_policy_base_url
        self.temperature = temperature
        self.top_p = top_p
        self.top_k = top_k
        self.repetition_penalty = repetition_penalty
        self.presence_penalty = presence_penalty
        self.enable_thinking = enable_thinking
        self.extract_answer_fn = extract_answer_fn
        self.log_prompts_fn = log_prompts_fn
        self.logger = logger_instance or logger
        self.max_rag_image_pixels = max_rag_image_pixels
        self.allow_answer = allow_answer
        self.last_raw_judge_response = ""
        self._vllm_wait_lock = threading.Lock()
        self._vllm_unavailable_wait_s = 0.0
        self._vllm_context_restart_attempts = 0

    def snapshot_vllm_unavailable_waits(self) -> Dict[str, float]:
        """Return cumulative judge vLLM retry sleep."""
        with self._vllm_wait_lock:
            return {"judge": self._vllm_unavailable_wait_s}

    def _record_vllm_unavailable_wait(self, seconds: float) -> None:
        try:
            wait_s = float(seconds)
        except (TypeError, ValueError):
            return
        if wait_s <= 0.0:
            return
        with self._vllm_wait_lock:
            self._vllm_unavailable_wait_s += wait_s

    def _build_selection_messages(
        self,
        instruction: str,
        screenshot_bytes: bytes,
        response: List[str],
        current_step: int,
        max_steps: int,
        rag_context: Optional[str],
        rag_image_paths: Optional[List[str]],
        rag_parts: Optional[List[Dict]],
        final_step_terminal_only: bool = True,
    ) -> Tuple[List[Dict], int]:
        obs_for_history = {"screenshot": screenshot_bytes}
        content_parts, num_images_encoded = self.build_history_content_fn(
            instruction,
            obs_for_history,
        )
        tutorial_parts = _rag_parts_to_content(
            rag_parts=rag_parts,
            rag_context=rag_context,
            rag_image_paths=rag_image_paths,
            max_rag_image_pixels=self.max_rag_image_pixels,
        )
        if tutorial_parts:
            num_images_encoded += sum(
                1 for part in tutorial_parts if part.get("type") == "image_url"
            )
        history_parts, current_screenshot_parts = _split_judge_context_parts(
            content_parts,
            current_step=current_step,
        )
        plans_text = "\n".join(
            f"### INDEX {idx}:\n{plan}" for idx, plan in enumerate(response)
        )
        user_content = _build_judge_user_content(
            instruction=instruction,
            tutorial_parts=tutorial_parts,
            history_parts=history_parts,
            current_screenshot_parts=current_screenshot_parts,
            role_text=(
                JUDGE_ROLE_SELECTOR
                if final_step_terminal_only or current_step < max_steps
                else JUDGE_ROLE_SELECTOR + "\n\n" + SCORED_LAST_STEP_NOTE
            ),
            candidate_actions=plans_text,
            current_step=current_step,
            max_steps=max_steps,
        )
        # Judge-only system message with the compact action space
        # (AGENT_METHODS_LIST) instead of the policy's AGENT_CLASS.
        system_text = shared_system_prompt(
            allow_answer=self.allow_answer,
            role_text=filter_answer_prompt(
                JUDGE_ROLE_PROMPT, allow_answer=self.allow_answer
            ),
        )
        messages = [
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": compact_action_space(system_text)}
                ],
            },
            {"role": "user", "content": user_content},
        ]
        messages, duplicate_screenshots = deduplicate_prompt_screenshots(messages)
        if duplicate_screenshots:
            num_images_encoded = max(0, num_images_encoded - duplicate_screenshots)
            if self.logger:
                self.logger.info(
                    "Judge prompt replaced %d duplicate screenshot(s) "
                    "with text references",
                    duplicate_screenshots,
                )
        self._last_selection_log_messages = messages
        self._last_selection_log_num_images_encoded = num_images_encoded
        return messages, num_images_encoded

    def _log_selection_messages(
        self,
        build_start: float,
        messages: List[Dict],
        num_images_encoded: int,
    ) -> None:
        if self.log_prompts_fn:
            self.log_prompts_fn("judge", messages)
        if not self.logger:
            return
        build_duration = time.time() - build_start
        self.logger.info(
            "Message building completed in %.3fs (2 messages: system=prefix, user=judge_user_prompt, %s images)",
            build_duration,
            num_images_encoded,
        )

    def _should_use_openai_for_selection(self) -> Tuple[bool, Optional[str]]:
        openai_api_key = os.environ.get("OPENAI_API_KEY")
        use_openai = (
            bool(openai_api_key)
            and not self.use_vllm_policy
            and (
                self.policy_model.startswith("gpt") or "o3" in self.policy_model.lower()
            )
        )
        return use_openai, openai_api_key

    def _get_vllm_selection_backend(self) -> Tuple[Optional[Any], str]:
        judge_client = self.vllm_judge_client or self.vllm_policy_client
        judge_model = self.judge_model if self.vllm_judge_client else self.policy_model
        return judge_client, judge_model

    def _get_vllm_selection_base_url(self) -> Optional[str]:
        if self.vllm_judge_client:
            return self.vllm_judge_base_url
        return self.vllm_policy_base_url

    def _maybe_restart_vllm_for_context_length(self, exc: Exception) -> bool:
        context_error = parse_context_length_error(str(exc))
        if context_error is None:
            return False
        base_url = self._get_vllm_selection_base_url()
        if not base_url:
            if self.logger:
                self.logger.error(
                    "Judge context length exceeded, but vLLM base URL is unknown: %s",
                    exc,
                )
            return False

        max_attempts = int(
            os.environ.get("OSWORLD_VLLM_CONTEXT_RESTART_MAX_ATTEMPTS", "2")
        )
        if self._vllm_context_restart_attempts >= max_attempts:
            if self.logger:
                self.logger.error(
                    "Judge context length exceeded after %d vLLM context restart attempt(s): %s",
                    self._vllm_context_restart_attempts,
                    exc,
                )
            return False

        self._vllm_context_restart_attempts += 1
        try:
            return restart_vllm_for_context_length(
                base_url,
                context_error,
                logger=self.logger,
            )
        except Exception as restart_exc:
            if self.logger:
                self.logger.error(
                    "Judge context-length vLLM restart failed: %s",
                    restart_exc,
                )
            return False

    def _flush_logger_handlers(self) -> None:
        if not self.logger or not hasattr(self.logger, "handlers"):
            return
        for handler in self.logger.handlers:
            if hasattr(handler, "flush"):
                handler.flush()

    def _log_vllm_selection_request(
        self,
        messages: List[Dict],
        build_start: float,
        num_images_encoded: int,
    ) -> None:
        try:
            payload_size_bytes = len(json.dumps(messages).encode("utf-8"))
            payload_size_mb = payload_size_bytes / (1024 * 1024)
            elapsed = time.time() - build_start
            if self.logger:
                self.logger.info(
                    "Judge request: 2 messages, %s images, ~%.2fMB payload (%.2fs)",
                    num_images_encoded,
                    payload_size_mb,
                    elapsed,
                )
                self._flush_logger_handlers()
        except Exception:
            return

    def _build_vllm_create_kwargs(
        self, judge_model: str, messages: List[Dict]
    ) -> Dict[str, Any]:
        extra_body = {}
        if self.top_k is not None:
            extra_body["top_k"] = self.top_k
        if self.repetition_penalty is not None:
            extra_body["repetition_penalty"] = self.repetition_penalty
        if self.presence_penalty is not None:
            extra_body["presence_penalty"] = self.presence_penalty
        apply_enable_thinking(extra_body, self.enable_thinking)
        create_kwargs: Dict[str, Any] = {
            "model": judge_model,
            "messages": messages,
            "max_tokens": DEFAULT_JUDGE_MAX_TOKENS,
            "temperature": self.temperature,
            "extra_body": extra_body,
        }
        if self.top_p is not None:
            create_kwargs["top_p"] = self.top_p
        return create_kwargs

    def _build_selection_retry_instruction(
        self,
        response: List[str],
        exc: Exception,
    ) -> str:
        valid_indices = ", ".join(str(idx) for idx in range(len(response)))
        if not valid_indices:
            valid_indices = "none"
        done_indices = [
            str(idx)
            for idx, candidate in enumerate(response)
            if is_done_selection_candidate(candidate)
        ]
        output_format = (
            "Return only valid JSON in this exact format:\n"
            f'{{"ranking": [{valid_indices}], "thought": "..."}}\n'
        )
        done_rule = ""
        if done_indices:
            done_rule = (
                "Candidates "
                + ", ".join(done_indices)
                + " are agent.done() actions. If you rank one first, `thought` "
                'must begin with "DONE_CHECK:".\n'
            )
        return (
            "# INVALID JUDGE RANKING\n"
            f"Your previous response was invalid: {exc}\n\n"
            "You MUST rank every provided candidate action, most promising first.\n"
            f"Valid candidate indices are: {valid_indices}.\n\n"
            f"{output_format}\n"
            "Rules:\n"
            "- `ranking` must list each valid candidate index exactly once.\n"
            "- Do not include Markdown fences or extra text outside the JSON.\n"
            f"{done_rule}"
        )

    def _messages_with_selection_retry_instruction(
        self,
        messages: List[Dict],
        retry_instruction: Optional[str],
    ) -> List[Dict]:
        if not retry_instruction:
            return messages
        retry_part = {"type": "text", "text": "\n\n" + retry_instruction}
        last_user_idx = None
        for idx, message in enumerate(messages):
            if message.get("role") == "user":
                last_user_idx = idx

        updated_messages: List[Dict] = []
        for idx, message in enumerate(messages):
            updated = dict(message)
            if idx == last_user_idx:
                content = message.get("content")
                if isinstance(content, list):
                    updated["content"] = list(content) + [retry_part]
                elif isinstance(content, str):
                    updated["content"] = content + retry_part["text"]
                else:
                    updated["content"] = [retry_part]
            updated_messages.append(updated)
        if last_user_idx is None:
            updated_messages.append({"role": "user", "content": [retry_part]})
        return updated_messages

    def _track_selection_tokens(
        self,
        response_obj: Any,
        current_step_tokens_ref: Optional[Dict],
        select_tokens_ref: Optional[Dict],
    ) -> None:
        if not hasattr(response_obj, "usage") or response_obj.usage is None:
            return
        usage = response_obj.usage
        if current_step_tokens_ref is not None:
            current_step_tokens_ref["value"] += usage.total_tokens
        if select_tokens_ref is not None:
            select_tokens_ref["value"] += usage.total_tokens

    def _extract_selection_result(
        self,
        prediction: Optional[str],
        response: List[str],
    ) -> Optional[Tuple[str, str, int]]:
        if not prediction or not self.extract_answer_fn:
            return None
        pred = self.extract_answer_fn(prediction, len(response))
        idx = pred["index"]
        if type(idx) is not int or idx < 0 or idx >= len(response):
            raise ValueError(
                "Judge returned invalid candidate index "
                f"{idx!r} (num_candidates={len(response)})"
            )
        explaining = pred["explaining"]
        return response[idx], explaining, idx

    def select(
        self,
        instruction: str,
        screenshot_bytes: bytes,
        response: List[str],
        history_entries: Any,  # Unused; kept for API compatibility with GTA1Agent
        current_step: int = 1,
        max_steps: int = 100,
        current_step_tokens_ref: Optional[Dict] = None,
        select_tokens_ref: Optional[Dict] = None,
        rag_context: Optional[str] = None,
        rag_image_paths: Optional[List[str]] = None,
        rag_parts: Optional[List[Dict]] = None,
        final_step_terminal_only: bool = True,
    ) -> Tuple[str, str, int]:
        """Select best action from multiple plans.
        Will delegate to _select_openai or _select_vllm based on the model and configuration.

        Returns: (selected_action, rationale, index).
        History comes from build_history_content_fn (policy-style history in GTA1Agent):
        recent steps include screenshot+thought+action; older steps include observation caption+action.
        With --rag: <system> [prefix][tail]; <user> [tutorial][history][cur_step].
        Without --rag: <system> [prefix]; <user> [history][tail][cur_step].
        """
        self.last_raw_judge_response = ""
        build_start = time.time()
        messages, num_images_encoded = self._build_selection_messages(
            instruction,
            screenshot_bytes,
            response,
            current_step,
            max_steps,
            rag_context,
            rag_image_paths,
            rag_parts,
            final_step_terminal_only,
        )
        log_messages = getattr(self, "_last_selection_log_messages", messages)
        log_num_images_encoded = getattr(
            self,
            "_last_selection_log_num_images_encoded",
            num_images_encoded,
        )
        self._log_selection_messages(build_start, log_messages, log_num_images_encoded)
        use_openai_for_selection, openai_api_key = (
            self._should_use_openai_for_selection()
        )
        if use_openai_for_selection and openai_api_key:
            return self._select_openai(
                messages,
                response,
                openai_api_key,
                current_step_tokens_ref=current_step_tokens_ref,
                select_tokens_ref=select_tokens_ref,
            )
        return self._select_vllm(
            messages,
            response,
            build_start,
            num_images_encoded=num_images_encoded,
            current_step_tokens_ref=current_step_tokens_ref,
            select_tokens_ref=select_tokens_ref,
        )

    def _select_openai(
        self,
        messages: List[Dict],
        response: List[str],
        openai_api_key: str,
        current_step_tokens_ref: Optional[Dict] = None,
        select_tokens_ref: Optional[Dict] = None,
    ) -> Tuple[str, str, int]:
        if self.logger:
            self.logger.info("Using OpenAI for selection")
        headers = {
            "Authorization": f"Bearer {openai_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": DEFAULT_SELECTION_MODEL,
            "messages": messages,
            "max_completion_tokens": 2500,
        }
        wait = 1
        selection_retry_instruction = None
        last_exc = None
        for _ in range(MAX_RETRY_TIMES):
            prediction_content = None
            response_succeeded = False
            try:
                request_messages = self._messages_with_selection_retry_instruction(
                    messages,
                    selection_retry_instruction,
                )
                payload["messages"] = request_messages
                prediction = requests.post(
                    OPENAI_API_URL,
                    headers=headers,
                    json=payload,
                    proxies=proxies,
                    timeout=180,
                )
                if prediction.status_code != 200:
                    last_exc = RuntimeError(
                        f"OpenAI judge returned HTTP {prediction.status_code}"
                    )
                    continue
                response_succeeded = True
                prediction_json = prediction.json()
                if "usage" in prediction_json:
                    usage = prediction_json["usage"]
                    token_count = usage.get("total_tokens", 0)
                    if current_step_tokens_ref is not None:
                        current_step_tokens_ref["value"] += token_count
                    if select_tokens_ref is not None:
                        select_tokens_ref["value"] += token_count
                prediction_content = prediction_json["choices"][0]["message"]["content"]
                if self.logger:
                    self.logger.info(
                        "OpenAI-select: Prediction: %s", prediction_content
                    )
                self.last_raw_judge_response = prediction_content or ""
                if self.extract_answer_fn is None:
                    raise ValueError("extract_answer_fn is required for Judge")
                result = self._extract_selection_result(prediction_content, response)
                if result is None:
                    raise ValueError("OpenAI judge returned empty selection")
                return result
            except Exception as exc:
                last_exc = exc
                err_str = str(exc)
                if (
                    "maximum context length" in err_str
                    or "context_length_exceeded" in err_str
                ):
                    if self.logger:
                        self.logger.error(
                            "Judge context length exceeded (non-retryable): %s", exc
                        )
                    raise
                if response_succeeded:
                    selection_retry_instruction = (
                        self._build_selection_retry_instruction(response, exc)
                    )
                time.sleep(wait)
                wait = min(wait * 2, 32)
                continue
        raise last_exc or RuntimeError("OpenAI judge selection exhausted retries")

    def _select_vllm(
        self,
        messages: List[Dict],
        response: List[str],
        build_start: float,
        num_images_encoded: int = 0,
        current_step_tokens_ref: Optional[Dict] = None,
        select_tokens_ref: Optional[Dict] = None,
    ) -> Tuple[str, str, int]:
        judge_client, judge_model = self._get_vllm_selection_backend()
        if not self.use_vllm_policy or not judge_client:
            if self.logger:
                self.logger.warning(
                    "vLLM policy not available for selection, using first response"
                )
            selected = response[0] if response else ""
            return selected, "", 0
        self._log_vllm_selection_request(messages, build_start, num_images_encoded)
        selection_wait = 1
        selection_failures = 0
        last_exc = None
        selection_retry_instruction = None
        retry_start = time.time()
        while True:
            raw_content = None
            request_succeeded = False
            try:
                request_messages = self._messages_with_selection_retry_instruction(
                    messages,
                    selection_retry_instruction,
                )
                if self.logger:
                    self.logger.info("Judge calling vLLM (waiting for response)...")
                    self._flush_logger_handlers()
                send_start = time.time()
                response_obj = create_with_remote_media(
                    judge_client,
                    **self._build_vllm_create_kwargs(judge_model, request_messages)
                )
                request_succeeded = True
                send_duration = time.time() - send_start
                if self.logger:
                    try:
                        payload_size_mb = len(
                            json.dumps(request_messages).encode("utf-8")
                        ) / (1024 * 1024)
                        self.logger.info(
                            "Judge vLLM request completed in %.3fs round-trip (~%.2fMB payload)",
                            send_duration,
                            payload_size_mb,
                        )
                    except Exception:
                        self.logger.info(
                            "Judge vLLM request completed in %.3fs round-trip",
                            send_duration,
                        )
                if self.logger:
                    self.logger.info(
                        "Judge request completed in %.2fs (building + sending + processing)",
                        time.time() - build_start,
                    )
                self._track_selection_tokens(
                    response_obj,
                    current_step_tokens_ref,
                    select_tokens_ref,
                )
                raw_content = response_obj.choices[0].message.content
                self.last_raw_judge_response = raw_content or ""
                finish_reason = getattr(response_obj.choices[0], "finish_reason", None)
                if finish_reason == "length" and self.logger:
                    self.logger.warning(
                        "Judge response hit max_tokens=%d (finish_reason=length); "
                        "answer likely truncated. Raw length=%d chars.",
                        DEFAULT_JUDGE_MAX_TOKENS,
                        len(raw_content or ""),
                    )
                result = self._extract_selection_result(raw_content, response)
                if result is not None:
                    return result
                raise ValueError("Judge vLLM returned empty or unparsable selection")
            except Exception as exc:
                last_exc = exc
                err_str = str(exc)
                if self._maybe_restart_vllm_for_context_length(exc):
                    continue
                if parse_context_length_error(err_str) is not None:
                    if self.logger:
                        self.logger.error(
                            "Judge context length exceeded (non-retryable): %s", exc
                        )
                    raise
                if self.logger:
                    self.logger.error("vLLM selection error: %s", exc)
                    if raw_content is not None:
                        self.logger.error(
                            "vLLM raw response (first 500 chars): %s",
                            raw_content[:500],
                        )
                if request_succeeded:
                    selection_failures += 1
                    selection_retry_instruction = (
                        self._build_selection_retry_instruction(response, exc)
                    )
                    if selection_failures >= MAX_RETRY_TIMES:
                        raise last_exc
                    sleep_start = time.time()
                    time.sleep(selection_wait)
                    self._record_vllm_unavailable_wait(time.time() - sleep_start)
                    selection_wait = min(selection_wait * 2, 32)
                    continue

                elapsed = time.time() - retry_start
                remaining = VLLM_UNAVAILABLE_TIMEOUT - elapsed
                if remaining <= 0:
                    if self.logger:
                        self.logger.error(
                            "Judge vLLM selection failed after %.0fs of retries: %s",
                            elapsed,
                            exc,
                        )
                    raise VLLMUnavailableError(
                        "Judge vLLM selection failed after "
                        f"{elapsed:.0f}s of retries: {exc}",
                        role="judge",
                        elapsed_s=elapsed,
                        original_error=str(exc),
                    ) from exc
                wait = min(VLLM_UNAVAILABLE_RETRY_INTERVAL, remaining)
                if self.logger:
                    self.logger.warning(
                        "Judge vLLM unavailable (%s). Retrying in %.0fs "
                        "(%.0fs/%.0fs elapsed)...",
                        exc,
                        wait,
                        elapsed,
                        VLLM_UNAVAILABLE_TIMEOUT,
                    )
                sleep_start = time.time()
                time.sleep(wait)
                self._record_vllm_unavailable_wait(time.time() - sleep_start)
                continue
