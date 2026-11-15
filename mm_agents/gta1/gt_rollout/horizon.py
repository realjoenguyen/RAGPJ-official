"""Horizon-policy helper for GT-Rollout depth > 1.

When ``_rollout_depth > 1``, each candidate trajectory needs follow-up
actions chosen from the intermediate screenshots. This module builds those
single-action policy calls in the same vanilla policy format used by the
main agent, with local rollout history folded into the prompt.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.agent_helpers import extract_thought
from mm_agents.gta1.action_schema import (
    append_structured_policy_instruction,
    parse_structured_policy_response,
    structured_policy_enabled,
    structured_policy_extra_body,
)
from mm_agents.gta1.sampling_params import (
    DEFAULT_ROLLOUT_TEMPERATURE,
    apply_enable_thinking,
)
from mm_agents.gta1.prompt_policy_vanilla import (
    POLICY_VANILLA_SYSTEM,
    POLICY_VANILLA_SYSTEM_WITH_TUTORIAL,
)
from mm_agents.gta1.prompt_policy_vanilla_retry import RETRY_PROMPT
from mm_agents.gta1.prompt_gta1_judge_common import SCORED_LAST_STEP_NOTE
from mm_agents.gta1.prompt_with_answer import filter_answer_prompt
from mm_agents.gta1.gt_rollout.image_prompt import build_preprocessed_screenshot_part
from mm_agents.gta1.components.message_builder import move_step_counter_to_prompt_end
from mm_agents.gta1.utils.parsing_utils import extract_first_agent_function
from mm_agents.gta1.utils.prompt_screenshot_dedupe import (
    deduplicate_prompt_screenshots,
)
from mm_agents.gta1.utils.remote_media import create_with_remote_media

logger = logging.getLogger("desktopenv.agent")
_MISSING = object()
_DEFAULT_HORIZON_POLICY_MAX_TOKENS = 512
_HORIZON_PROMPT_LOCK = threading.Lock()


def _resolve_policy_client_and_model(agent):
    policy_client = getattr(
        agent, "vllm_policy_client", getattr(agent, "vllm_planner_client", None)
    )
    policy_model = getattr(agent, "policy_model", getattr(agent, "planner_model", None))
    return policy_client, policy_model


def _rollout_sampling_kwargs(agent) -> Tuple[float, dict]:
    """Mirror RWoM's rollout sampling: read agent._sampling_params['rollout'].

    Returns (temperature, extra_body) so the GT-rollout horizon policy uses the
    same decoding scheme as RWoM's world-model rollout. Falls back to
    DEFAULT_ROLLOUT_TEMPERATURE (0.7) and no extras when no profile is set,
    matching RWoM's fallback behavior.
    """
    sampling = getattr(agent, "_sampling_params", {}) or {}
    sp = sampling.get("rollout")
    if sp is None:
        return DEFAULT_ROLLOUT_TEMPERATURE, {}
    extra: dict = {}
    if sp.top_p is not None:
        extra["top_p"] = sp.top_p
    if sp.top_k is not None:
        extra["top_k"] = sp.top_k
    if sp.repetition_penalty is not None and sp.repetition_penalty != 1.0:
        extra["repetition_penalty"] = sp.repetition_penalty
    if sp.presence_penalty is not None and sp.presence_penalty != 0.0:
        extra["presence_penalty"] = sp.presence_penalty
    apply_enable_thinking(extra, sp.enable_thinking)
    return sp.temperature, extra


def _append_horizon_raw_response(
    agent,
    *,
    horizon_index: int,
    candidate_idx: Optional[int],
    retry: bool,
    response_text: str,
    action: str = "",
    parse_errors: Optional[List[str]] = None,
) -> None:
    entries = getattr(agent, "_gt_horizon_raw_responses_last", None)
    if not isinstance(entries, list):
        entries = []
        setattr(agent, "_gt_horizon_raw_responses_last", entries)

    current_step = int(getattr(agent, "current_step", 0) or 0)
    entry = {
        "step_num": current_step,
        "prompt_step": current_step + int(horizon_index),
        "horizon_index": int(horizon_index),
        "candidate_idx": candidate_idx,
        "retry": bool(retry),
        "response": response_text,
    }
    if action:
        entry["action"] = action
    if parse_errors:
        entry["parse_errors"] = list(parse_errors)
    entries.append(entry)


def _history_screenshots_for_horizon(
    *,
    initial_screenshot: Optional[bytes],
    rollout_screenshots: List[bytes],
    horizon_index: int,
) -> List[bytes]:
    if initial_screenshot is None:
        return list(rollout_screenshots[:horizon_index])
    return [initial_screenshot] + list(rollout_screenshots[: max(0, horizon_index - 1)])


def _horizon_policy_max_tokens() -> int:
    raw = os.environ.get("GT_HORIZON_POLICY_MAX_TOKENS", "")
    if not raw:
        return _DEFAULT_HORIZON_POLICY_MAX_TOKENS
    try:
        return max(32, int(raw))
    except ValueError:
        logger.warning(
            "Invalid GT_HORIZON_POLICY_MAX_TOKENS=%r; using %d",
            raw,
            _DEFAULT_HORIZON_POLICY_MAX_TOKENS,
        )
        return _DEFAULT_HORIZON_POLICY_MAX_TOKENS


def _step_footer(agent, horizon_index: int) -> str:
    step = int(getattr(agent, "current_step", 0) or 0) + int(horizon_index)
    max_steps = getattr(agent, "max_steps", "")
    footer = f"\nYou are on step {step} of maximum {max_steps} steps."
    if not getattr(agent, "final_step_terminal_only", True) and step >= int(
        max_steps or 0
    ):
        footer += "\n\n" + SCORED_LAST_STEP_NOTE
    return footer


def _legacy_single_screenshot_messages(
    agent,
    latest_screenshot: bytes,
    *,
    horizon_index: int,
) -> List[dict]:
    """Fallback for malformed agent instances without a MessageBuilder."""
    instruction = getattr(agent, "_current_instruction", "") or "Continue the task."
    system_prompt = POLICY_VANILLA_SYSTEM.replace(
        "{CLIENT_PASSWORD}",
        getattr(agent, "client_password", "password") or "password",
    )
    system_prompt = filter_answer_prompt(
        system_prompt,
        allow_answer=bool(getattr(agent, "allow_answer", False)),
    )
    return [
        {"role": "system", "content": [{"type": "text", "text": system_prompt}]},
        {
            "role": "user",
            "content": [
                build_preprocessed_screenshot_part(agent, latest_screenshot),
                {
                    "type": "text",
                    "text": (
                        f"Task: {instruction}\n\n{_step_footer(agent, horizon_index)}"
                    ),
                },
            ],
        },
    ]


def _build_vanilla_horizon_messages(
    agent,
    *,
    latest_screenshot: bytes,
    initial_screenshot: Optional[bytes],
    rollout_actions: List[str],
    rollout_thoughts: List[str],
    rollout_screenshots: List[bytes],
    horizon_index: int,
) -> Optional[List[dict]]:
    message_builder = getattr(agent, "message_builder", None)
    if message_builder is None or not hasattr(message_builder, "build_history_content"):
        logger.warning(
            "GT-Rollout horizon policy: missing message_builder; using single-screenshot fallback"
        )
        return None

    rollout_actions_slice = list(rollout_actions[:horizon_index])
    rollout_thoughts_slice = list(rollout_thoughts[:horizon_index])
    rollout_screenshots_slice = _history_screenshots_for_horizon(
        initial_screenshot=initial_screenshot,
        rollout_screenshots=rollout_screenshots,
        horizon_index=horizon_index,
    )
    if not (
        len(rollout_actions_slice)
        == len(rollout_thoughts_slice)
        == len(rollout_screenshots_slice)
        == horizon_index
    ):
        logger.warning(
            "GT-Rollout horizon policy: rollout history length mismatch "
            "(actions=%d thoughts=%d screenshots=%d horizon=%d)",
            len(rollout_actions_slice),
            len(rollout_thoughts_slice),
            len(rollout_screenshots_slice),
            horizon_index,
        )
        return None

    instruction = getattr(agent, "_current_instruction", "") or "Continue the task."
    extended_thoughts = list(getattr(agent, "thoughts", [])) + rollout_thoughts_slice
    extended_actions = list(getattr(agent, "actions", [])) + [
        [action] for action in rollout_actions_slice
    ]
    extended_observations = list(getattr(agent, "observations", [])) + [
        {"screenshot": screenshot} for screenshot in rollout_screenshots_slice
    ]
    fake_obs = {"screenshot": latest_screenshot}

    original_step = getattr(message_builder, "current_step", _MISSING)
    message_builder.current_step = int(getattr(agent, "current_step", 0) or 0) + int(
        horizon_index
    )
    try:
        content_parts, _ = message_builder.build_history_content(
            instruction=instruction,
            obs=fake_obs,
            thoughts=extended_thoughts,
            actions=extended_actions,
            observations=extended_observations,
        )
    finally:
        if original_step is _MISSING:
            try:
                delattr(message_builder, "current_step")
            except AttributeError:
                pass
        else:
            message_builder.current_step = original_step

    tutorial_builder = getattr(agent, "_build_policy_tutorial_parts", None)
    try:
        policy_tutorial_parts = tutorial_builder() if tutorial_builder else []
    except Exception as exc:
        logger.warning("GT-Rollout horizon policy: tutorial build failed: %s", exc)
        policy_tutorial_parts = []
    policy_tutorial_parts = policy_tutorial_parts or []
    if policy_tutorial_parts:
        content_parts = list(policy_tutorial_parts) + content_parts
    content_parts.append({"type": "text", "text": _step_footer(agent, horizon_index)})

    base_prompt = (
        POLICY_VANILLA_SYSTEM_WITH_TUTORIAL
        if policy_tutorial_parts
        else POLICY_VANILLA_SYSTEM
    )
    system_prompt = base_prompt.replace(
        "{CLIENT_PASSWORD}",
        getattr(agent, "client_password", "") or "",
    )
    system_prompt = filter_answer_prompt(
        system_prompt,
        allow_answer=bool(getattr(agent, "allow_answer", False)),
    )
    return [
        {"role": "system", "content": [{"type": "text", "text": system_prompt}]},
        {"role": "user", "content": content_parts},
    ]


def policy_single_action(
    agent,
    *,
    latest_screenshot: bytes,
    initial_screenshot: Optional[bytes] = None,
    rollout_actions: List[str],
    rollout_thoughts: List[str],
    rollout_screenshots: List[bytes],
    horizon_index: int,
    candidate_idx: Optional[int] = None,
    retry_error: Optional[str] = None,
    current_step_tokens_ref: Optional[Dict] = None,
    policy_tokens_ref: Optional[Dict] = None,
) -> Optional[Tuple[str, str]]:
    """Call the policy LLM for one follow-up rollout action.

    Returns ``(action_code, thought)`` or ``None`` if the policy response does
    not contain a parseable ``agent.*(...)`` action.
    """
    policy_client, policy_model = _resolve_policy_client_and_model(agent)
    if not policy_client:
        logger.warning("GT-Rollout: no policy client for horizon extension")
        return None

    with _HORIZON_PROMPT_LOCK:
        messages = _build_vanilla_horizon_messages(
            agent,
            latest_screenshot=latest_screenshot,
            initial_screenshot=initial_screenshot,
            rollout_actions=rollout_actions,
            rollout_thoughts=rollout_thoughts,
            rollout_screenshots=rollout_screenshots,
            horizon_index=horizon_index,
        )
        if messages is None:
            messages = _legacy_single_screenshot_messages(
                agent, latest_screenshot, horizon_index=horizon_index
            )
        if retry_error:
            retry_template = filter_answer_prompt(
                RETRY_PROMPT,
                allow_answer=bool(getattr(agent, "allow_answer", False)),
            )
            retry_prompt = retry_template.format(error_messages=retry_error)
            messages = list(messages)
            messages.append(
                {"role": "user", "content": [{"type": "text", "text": retry_prompt}]}
            )

        use_structured_policy = structured_policy_enabled()
        allow_answer = bool(getattr(agent, "allow_answer", False))
        if use_structured_policy:
            messages = append_structured_policy_instruction(
                messages,
                1,
                allow_answer=allow_answer,
            )
        messages = move_step_counter_to_prompt_end(messages)
        messages, duplicate_screenshots = deduplicate_prompt_screenshots(messages)
        if duplicate_screenshots:
            logger.info(
                "GT-Rollout horizon policy prompt replaced %d duplicate screenshot(s) "
                "with text references",
                duplicate_screenshots,
            )

        log_fn = getattr(agent, "_log_prompts_if_debug", None)
        if log_fn:
            try:
                step = int(getattr(agent, "current_step", 0) or 0) + int(horizon_index)
                log_fn(
                    "gt_horizon_policy",
                    messages,
                    step=step,
                )
            except Exception as exc:
                logger.debug(
                    "GT-Rollout horizon policy: prompt logging failed: %s", exc
                )

    try:
        rollout_temperature, rollout_extra_body = _rollout_sampling_kwargs(agent)
        create_kwargs = {
            "model": policy_model,
            "messages": messages,
            "max_tokens": _horizon_policy_max_tokens(),
            "temperature": rollout_temperature,
        }
        # vLLM's structured_outputs and the sampling extras (top_k,
        # repetition_penalty, presence_penalty, enable_thinking) all live in
        # extra_body, so merge rather than overwrite.
        extra_body = dict(rollout_extra_body)
        if "top_p" in extra_body:
            create_kwargs["top_p"] = extra_body.pop("top_p")
        if use_structured_policy:
            extra_body.update(
                structured_policy_extra_body(
                    1,
                    allow_answer=allow_answer,
                )
            )
        if extra_body:
            create_kwargs["extra_body"] = extra_body
        response = create_with_remote_media(policy_client, **create_kwargs)
        usage = getattr(response, "usage", None)
        total_tokens = (
            getattr(usage, "total_tokens", None) if usage is not None else None
        )
        if total_tokens is not None:
            usage_tracker = getattr(
                getattr(agent, "llm_client", None), "_track_llm_usage", None
            )
            if callable(usage_tracker):
                # Share LLMClient's accounting lock with candidate grounding;
                # different horizon candidates can finish these calls together.
                usage_tracker(response, current_step_tokens_ref, policy_tokens_ref)
            else:
                if current_step_tokens_ref is not None:
                    current_step_tokens_ref["value"] = (
                        current_step_tokens_ref.get("value", 0) + total_tokens
                    )
                if policy_tokens_ref is not None:
                    policy_tokens_ref["value"] = (
                        policy_tokens_ref.get("value", 0) + total_tokens
                    )
        response_text = (response.choices[0].message.content or "").strip()
    except Exception as exc:
        logger.error("GT-Rollout horizon policy call failed: %s", exc)
        return None

    if use_structured_policy:
        _, thought, actions, parse_errors = parse_structured_policy_response(
            response_text,
            k=1,
            allow_answer=allow_answer,
        )
        if parse_errors or not actions:
            _append_horizon_raw_response(
                agent,
                horizon_index=horizon_index,
                candidate_idx=candidate_idx,
                retry=bool(retry_error),
                response_text=response_text,
                parse_errors=parse_errors or ["no action found"],
            )
            logger.warning(
                "GT-Rollout horizon policy: structured response invalid: %s; response=%s",
                parse_errors,
                response_text[:200],
            )
            return None
        action = actions[0]
    else:
        action = extract_first_agent_function(response_text)
        if not action:
            _append_horizon_raw_response(
                agent,
                horizon_index=horizon_index,
                candidate_idx=candidate_idx,
                retry=bool(retry_error),
                response_text=response_text,
                parse_errors=["no agent action found"],
            )
            logger.warning(
                "GT-Rollout horizon policy: no action found in: %s",
                response_text[:200],
            )
            return None
        thought = extract_thought(response_text)
    _append_horizon_raw_response(
        agent,
        horizon_index=horizon_index,
        candidate_idx=candidate_idx,
        retry=bool(retry_error),
        response_text=response_text,
        action=action,
    )
    logger.info("GT-Rollout horizon policy: %s", action[:100])
    return action, thought
