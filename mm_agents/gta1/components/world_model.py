"""
World model component for R-WoM: LongCoT rollout simulation.
Prompt order: [ROLLOUT_prefix][tutorial][history][current_step].
Rollout history may include prior-step text history plus current-step screenshot.
"""

import logging
import re
from typing import Callable, List, Optional

from mm_agents.gta1.components.llm_client import call_with_unavailable_retry
from mm_agents.gta1.components.message_builder import (
    build_instruction_header_parts,
    _fill_prompt_template,
)
from mm_agents.gta1.rwom.prompt_rwom_rollout import (
    RWOM_ROLLOUT_USER_TEMPLATE,
    RWOM_ROLLOUT_CURRENT_STEP_TEMPLATE,
    build_rollout_prefix,
    build_rollout_example,
)
from mm_agents.gta1.prompt_with_answer import filter_answer_prompt
from mm_agents.gta1.sampling_params import (
    apply_enable_thinking,
    DEFAULT_ROLLOUT_TEMPERATURE,
    DEFAULT_ROLLOUT_MAX_TOKENS,
)
from mm_agents.gta1.utils.prompt_screenshot_dedupe import (
    deduplicate_prompt_screenshots,
)
from mm_agents.gta1.utils.remote_media import create_with_remote_media

logger = logging.getLogger("desktopenv.agent")

_ROLLOUT_TERMINAL_MARKER_RE = re.compile(
    r"(?m)^\s*(?:(ACTION)\s+(\d+)|(STATE)\s+(\d+))\b"
)


def _normalize_rollout_text(content: str, k_steps: int) -> str:
    """Normalize a rollout so it always ends on a STATE line within the horizon.

    Two kinds of trailing content are removed:
    - Anything beyond the allowed horizon (``ACTION i`` with ``i >= k`` or
      ``STATE i`` with ``i > k``).
    - A dangling final ``ACTION`` line with no resulting STATE (e.g. a rollout
      truncated mid-step, or the model emitting ``ACTION k-1`` but stopping
      before ``STATE k``). The rollout must end with ``STATE <x>``, never
      ``ACTION <x>``.
    """
    text = (content or "").strip()
    if not text:
        return ""
    final_state = max(1, int(k_steps))
    # Cut anything past the allowed horizon.
    for match in _ROLLOUT_TERMINAL_MARKER_RE.finditer(text):
        action_idx = match.group(2)
        state_idx = match.group(4)
        if action_idx is not None and int(action_idx) >= final_state:
            text = text[: match.start()].rstrip()
            break
        if state_idx is not None and int(state_idx) > final_state:
            text = text[: match.start()].rstrip()
            break
    # Drop a dangling trailing ACTION so the rollout ends on a STATE.
    last_marker = None
    for last_marker in _ROLLOUT_TERMINAL_MARKER_RE.finditer(text):
        pass
    if last_marker is not None and last_marker.group(1) == "ACTION":
        text = text[: last_marker.start()].rstrip()
    return text


def _build_rollout_user_content(
    instruction: str,
    current_obs_caption: str,
    thought: str,
    action_code: str,
    evidence_text: str,
    history_content_parts: Optional[list],
    tutorial_content_parts: Optional[List[dict]],
    current_step: int,
    max_steps: int,
    step_history: str,
):
    if history_content_parts is not None:
        instruction_block = build_instruction_header_parts(instruction)
        current_step_block = [
            {
                "type": "text",
                "text": "\n"
                + _fill_prompt_template(
                    RWOM_ROLLOUT_CURRENT_STEP_TEMPLATE,
                    {
                        "current_step": current_step,
                        "max_steps": max_steps,
                        "thought": thought or "",
                        "action_code": action_code or "",
                    },
                ),
            }
        ]
        return (
            instruction_block
            + list(tutorial_content_parts or [])
            + list(history_content_parts)
            + current_step_block
        )
    history_text = (step_history or "").strip() or "No previous steps."
    return _fill_prompt_template(
        RWOM_ROLLOUT_USER_TEMPLATE,
        {
            "instruction": instruction,
            "step_history": history_text,
            "current_step": current_step,
            "max_steps": max_steps,
            "current_obs_caption": current_obs_caption or "(No observation.)",
            "thought": thought or "",
            "action_code": action_code or "",
            "evidence_text": evidence_text,
        },
    )


def _build_model_create_kwargs(
    model: str,
    messages,
    max_tokens: int,
    temperature: float,
    **kwargs,
):
    extra_body = {}
    for key in ("top_k", "repetition_penalty", "presence_penalty"):
        value = kwargs.get(key)
        if value is not None:
            extra_body[key] = value
    apply_enable_thinking(extra_body, kwargs.get("enable_thinking"))
    create_kwargs = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if kwargs.get("top_p") is not None:
        create_kwargs["top_p"] = kwargs["top_p"]
    if extra_body:
        create_kwargs["extra_body"] = extra_body
    return create_kwargs


def _track_usage_tokens(response, tokens_ref: Optional[dict]) -> None:
    if tokens_ref is None or not hasattr(response, "usage") or response.usage is None:
        return
    tokens_ref["value"] = tokens_ref.get("value", 0) + response.usage.total_tokens


def rollout(
    instruction: str,
    current_obs_caption: str,
    thought: str,
    action_code: str,
    evidence_text: str,
    k_steps: int,
    llm_client,
    model: str,
    max_tokens: int = DEFAULT_ROLLOUT_MAX_TOKENS,
    temperature: float = DEFAULT_ROLLOUT_TEMPERATURE,
    log_prompts_fn: Optional[Callable] = None,
    tokens_ref: Optional[dict] = None,
    logger_instance: Optional[logging.Logger] = None,
    step_history: str = "",
    history_content_parts: Optional[list] = None,
    tutorial_content_parts: Optional[List[dict]] = None,
    current_step: int = 1,
    max_steps: int = 100,
    allow_answer: bool = False,
    **kwargs,
) -> str:
    """Run one LongCoT world-model rollout: simulate k-step future from candidate action.

    Args:
        instruction: Task objective.
        current_obs_caption: Description of current screen state.
        thought: Candidate thought string.
        action_code: Candidate action code (e.g. one agent.*(...) line).
        evidence_text: Tutorial / RAG evidence (can be empty).
        k_steps: Max number of future states to predict (1..k).
        llm_client: OpenAI-compatible client (e.g. vLLM planner client) with chat.completions.create.
        model: Model name for the request.
        max_tokens: Max completion tokens.
        temperature: Sampling temperature.
        log_prompts_fn: Optional (role, messages) logger.
        tokens_ref: Optional dict with "value" key to accumulate token count.
        logger_instance: Optional logger.

    Returns:
        Raw trajectory text (ACTION 0 ... STATE n).
    """
    log = logger_instance or logger
    has_tutorial_evidence = bool((evidence_text or "").strip()) or bool(
        tutorial_content_parts
    )
    evidence_text = (evidence_text or "").strip() or "(No tutorial evidence provided.)"
    system_prompt = _fill_prompt_template(
        build_rollout_prefix(include_tutorial_guideline=has_tutorial_evidence),
        {
            "k_steps": k_steps,
            "rollout_example": build_rollout_example(k_steps),
        },
    )
    system_content = filter_answer_prompt(
        system_prompt,
        allow_answer=allow_answer,
    )
    user_content = _build_rollout_user_content(
        instruction,
        current_obs_caption,
        thought,
        action_code,
        evidence_text,
        history_content_parts,
        tutorial_content_parts,
        current_step,
        max_steps,
        step_history,
    )
    messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]
    messages, duplicate_screenshots = deduplicate_prompt_screenshots(messages)
    if duplicate_screenshots and log:
        log.info(
            "R-WoM rollout prompt replaced %d duplicate screenshot(s) "
            "with text references",
            duplicate_screenshots,
        )
    if log_prompts_fn:
        log_prompts_fn("rwom_rollout", messages)
    try:
        response = call_with_unavailable_retry(
            lambda: create_with_remote_media(
                llm_client,
                **_build_model_create_kwargs(
                    model,
                    messages,
                    max_tokens,
                    temperature,
                    **kwargs,
                )
            ),
            "rollout",
            log,
        )
    except Exception as exc:
        err_str = str(exc)
        if "maximum context length" in err_str or "context_length_exceeded" in err_str:
            if log:
                log.error(
                    "World model rollout context length exceeded (non-retryable): %s",
                    exc,
                )
        raise
    if not response.choices or len(response.choices) == 0:
        if log:
            log.warning("World model rollout returned empty choices.")
        return "ROLLOUT UNAVAILABLE. No rollout generated."
    _track_usage_tokens(response, tokens_ref)
    content = response.choices[0].message.content
    return _normalize_rollout_text(content or "", k_steps) or (
        "ROLLOUT UNAVAILABLE. Empty rollout."
    )
