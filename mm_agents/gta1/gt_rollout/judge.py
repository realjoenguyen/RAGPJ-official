"""Judge-side helpers for GT-Rollout.

These were extracted from ``gta1_agent_gt_rollout.py`` to keep the agent
file focused on orchestration. They are free functions that take the agent
as their first argument and only read attributes the agent already exposes
(``judge_rag_*``, ``max_image_pixels``, ``current_step``, ``max_steps``,
``vllm_*`` clients, ``policy_model``/``planner_model``/``judge_model``).
"""

from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.components.llm_client import (
    VLLM_UNAVAILABLE_RETRY_INTERVAL,
    VLLM_UNAVAILABLE_TIMEOUT,
)
from mm_agents.gta1.sampling_params import (
    apply_enable_thinking,
    DEFAULT_JUDGE_MAX_TOKENS,
    DEFAULT_JUDGE_TEMPERATURE,
)
from mm_agents.gta1.gt_rollout.image_prompt import (
    build_preprocessed_observation_screenshot_part,
    build_preprocessed_screenshot_part,
)
from mm_agents.gta1.prompt_GT_judge import (
    GT_JUDGE_MULTI_HORIZON_NOTICE,
    GT_JUDGE_SYSTEM,
    GT_JUDGE_USER,
)
from mm_agents.gta1.prompt_with_answer import filter_answer_prompt
from mm_agents.gta1.prompt_gta1_judge_common import SCORED_LAST_STEP_NOTE
from mm_agents.gta1.components.response_parser import (
    extract_ranking_from_response,
    is_done_selection_candidate,
)
from mm_agents.gta1.utils.errors import VLLMUnavailableError
from mm_agents.gta1.utils.prompt_screenshot_dedupe import (
    deduplicate_prompt_screenshots,
)
from mm_agents.gta1.utils.remote_media import create_with_remote_media

logger = logging.getLogger("desktopenv.agent")


def _judge_sampling_kwargs(
    agent,
) -> Tuple[float, Optional[float], dict, int]:
    """Read agent._sampling_params['judge'] for the GT-rollout judge call.

    Returns (temperature, top_p, extra_body, max_tokens) so the GT judge uses the same
    decoding scheme as the RAG/policy judge. Falls back to greedy
    (DEFAULT_JUDGE_TEMPERATURE), DEFAULT_JUDGE_MAX_TOKENS, with no extras when no
    profile is set.
    """
    sampling = getattr(agent, "_sampling_params", {}) or {}
    sp = sampling.get("judge")
    if sp is None:
        return DEFAULT_JUDGE_TEMPERATURE, None, {}, DEFAULT_JUDGE_MAX_TOKENS
    extra: dict = {}
    if sp.top_k is not None:
        extra["top_k"] = sp.top_k
    if sp.repetition_penalty is not None and sp.repetition_penalty != 1.0:
        extra["repetition_penalty"] = sp.repetition_penalty
    if sp.presence_penalty is not None and sp.presence_penalty != 0.0:
        extra["presence_penalty"] = sp.presence_penalty
    apply_enable_thinking(extra, sp.enable_thinking)
    return sp.temperature, sp.top_p, extra, sp.max_tokens


def _record_judge_unavailable_wait(agent, seconds: float) -> None:
    """Record GT judge retry sleep in the existing judge wait counters."""
    judge = getattr(agent, "judge", None)
    record_fn = getattr(judge, "_record_vllm_unavailable_wait", None)
    if record_fn is None:
        llm_client = getattr(agent, "llm_client", None)
        record_fn = getattr(llm_client, "_record_vllm_unavailable_wait", None)
        if record_fn is not None:
            try:
                record_fn("judge", seconds)
            except Exception:
                pass
            return
    if record_fn is None:
        return
    try:
        record_fn(seconds)
    except Exception:
        pass


def _is_context_length_error(exc: Exception) -> bool:
    err_str = str(exc)
    return (
        "400" in err_str and "maximum context length" in err_str
    ) or "context_length_exceeded" in err_str


def _messages_with_selection_retry_instruction(
    messages: List[Dict],
    n_candidates: int,
    candidate_actions: Optional[List[str]] = None,
) -> List[Dict]:
    """Copy messages and append a compact JSON-only correction to the user."""
    valid_indices = ", ".join(str(index) for index in range(n_candidates)) or "none"
    done_indices = [
        str(index)
        for index, action in enumerate(candidate_actions or [])
        if is_done_selection_candidate(action)
    ]
    output_format = (
        "Return exactly one JSON object with no Markdown or extra text, in this "
        f'shape: {{"ranking":[{valid_indices}],"thought":"..."}}.'
    )
    done_rule = (
        " Candidates "
        + ", ".join(done_indices)
        + " are agent.done() actions; ranking one first requires a "
        'thought beginning with "DONE_CHECK:".'
        if done_indices
        else ""
    )
    retry_part = {
        "type": "text",
        "text": (
            "\n\nPrevious response was invalid or truncated. "
            f"{output_format} "
            f"Valid candidate indices are: {valid_indices}. List each valid "
            "candidate index exactly once, most promising first."
            f"{done_rule}"
        ),
    }
    last_user_index = next(
        (
            index
            for index in range(len(messages) - 1, -1, -1)
            if messages[index].get("role") == "user"
        ),
        None,
    )
    copied_messages = []
    for index, message in enumerate(messages):
        copied = dict(message)
        if index == last_user_index:
            content = message.get("content")
            if isinstance(content, list):
                copied["content"] = list(content) + [retry_part]
            elif isinstance(content, str):
                copied["content"] = content + retry_part["text"]
            else:
                copied["content"] = [retry_part]
        copied_messages.append(copied)
    if last_user_index is None:
        copied_messages.append({"role": "user", "content": [retry_part]})
    return copied_messages


def _parse_gt_judge_json(response_text: str, n_candidates: int) -> Tuple[int, str]:
    """Return the top-ranked candidate and thought from a ranking response."""
    ranking, thought = extract_ranking_from_response(
        response_text, n_candidates, "GT-Rollout judge"
    )
    return ranking[0], thought


def build_judge_messages(
    agent,
    instruction: str,
    obs: Dict,
    proposed_actions: List[Dict],
    trajectories: List[List[Tuple[str, Optional[bytes]]]],
) -> Tuple[str, List[Dict]]:
    """Build system prompt + user content parts for the GT judge prompt.

    Returns:
        (system_text, user_content_parts)

    System message: evaluation criteria + rules (static, cacheable).
    User message:   [tutorial] → task instruction → step history →
                    current screenshot → candidates × K → selection.
    """
    from mm_agents.gta1.components.judge_rag import _rag_parts_to_content

    tutorial_content_parts = _rag_parts_to_content(
        rag_parts=agent.judge_rag_parts,
        rag_context=agent.judge_rag_context,
        rag_image_paths=agent.judge_rag_image_paths or None,
        max_rag_image_pixels=agent.max_image_pixels,
    )

    n_candidates = len(proposed_actions)
    max_depth = max((len(t) for t in trajectories), default=1)

    # System prompt (criteria + trajectory rules; static except for rollout depth notice)
    depth_notice = (
        GT_JUDGE_MULTI_HORIZON_NOTICE.format(depth=max_depth) if max_depth > 1 else ""
    )
    system_text = GT_JUDGE_SYSTEM.format(
        depth_notice=depth_notice,
    )
    system_text = filter_answer_prompt(
        system_text,
        allow_answer=bool(getattr(agent, "allow_answer", False)),
    )

    before_history, after_history = GT_JUDGE_USER.split("{step_history}", 1)
    between_history_current, after_current = after_history.split(
        "{current_screenshot}",
        1,
    )
    between_current_candidates, after_candidates = after_current.split(
        "{candidate_actions}",
        1,
    )

    content_parts: List[Dict] = [
        {"type": "text", "text": before_history.format(instruction=instruction)}
    ]

    # Use the same history window as the normal/RAG/R-WoM judges: recent steps
    # include screenshots, while older steps remain text-only. With the default
    # max_image_history_length=2, this gives every judge two prior screenshots
    # plus the current screenshot below.
    step_parts, _ = agent.message_builder.build_step_history_parts(
        agent.thoughts,
        agent.actions,
        include_thoughts=getattr(agent, "thought_in_history", True),
        observations=getattr(agent, "observations", None),
    )
    content_parts.extend(step_parts)
    content_parts.append({"type": "text", "text": between_history_current})

    # Current state screenshot
    if obs.get("screenshot"):
        screenshot_data = obs["screenshot"]
        if isinstance(screenshot_data, bytes):
            content_parts.append(
                {
                    "type": "text",
                    "text": "--- Current state (before any action) ---",
                }
            )
            content_parts.append(
                build_preprocessed_observation_screenshot_part(agent, obs)
            )
    content_parts.append({"type": "text", "text": between_current_candidates})

    # Each candidate followed by its trajectory
    for j in range(n_candidates):
        rationale = proposed_actions[j].get("rationale", "")
        trajectory = trajectories[j] if j < len(trajectories) else []

        if max_depth == 1:
            action_code = proposed_actions[j].get("action", "")
            desc = f"\nCandidate {j}:\nAction: {action_code}"
            if rationale:
                desc += f"\nRationale: {rationale}"
            content_parts.append({"type": "text", "text": desc})

            screenshot = trajectory[0][1] if trajectory else None
            is_terminal = (
                "agent.done(" in action_code
                or "agent.fail(" in action_code
                or "agent.answer(" in action_code
            )
            if screenshot:
                content_parts.append(
                    {
                        "type": "text",
                        "text": f"--- Screenshot after executing Candidate {j} ---",
                    }
                )
                content_parts.append(
                    build_preprocessed_screenshot_part(agent, screenshot)
                )
            elif is_terminal:
                # Terminal actions (done/fail) do not change the screen — no
                # post-execution screenshot is available. Evaluate whether to
                # select this candidate based on the CURRENT STATE screenshot
                # above and the action history, not on any screen change.
                content_parts.append(
                    {
                        "type": "text",
                        "text": (
                            f"--- Candidate {j} is a terminal action "
                            f"({action_code.split('(')[0]}) that does NOT change "
                            "the screen. No post-execution screenshot is shown. "
                            "Do NOT use screenshots or outcomes from other "
                            f"candidates as evidence for Candidate {j}. "
                            "To evaluate this candidate, look at the current "
                            "state screenshot above and judge it only from the "
                            "current state screenshot and history. Judge whether "
                            "the task appears fully complete (for done) or truly "
                            "impossible (for fail). ---"
                        ),
                    }
                )
        else:
            desc = f"\nCandidate {j}:"
            if rationale:
                desc += f"\nInitial rationale: {rationale}"
            desc += f"\nTrajectory ({len(trajectory)} step{'s' if len(trajectory) != 1 else ''}):"
            content_parts.append({"type": "text", "text": desc})

            for h, (act, scr) in enumerate(trajectory):
                step_label = f"Step {h + 1}" if h > 0 else "Initial action"
                content_parts.append(
                    {"type": "text", "text": f"\n  {step_label}: {act}"}
                )
                act_is_terminal = (
                    "agent.done(" in act
                    or "agent.fail(" in act
                    or "agent.answer(" in act
                )
                if scr:
                    content_parts.append(
                        {
                            "type": "text",
                            "text": f"--- Screenshot after {step_label} of Candidate {j} ---",
                        }
                    )
                    content_parts.append(build_preprocessed_screenshot_part(agent, scr))
                elif act_is_terminal:
                    content_parts.append(
                        {
                            "type": "text",
                            "text": (
                                f"--- {step_label} of Candidate {j} is a terminal "
                                f"action ({act.split('(')[0]}) that does NOT "
                                "change the screen. Do NOT use screenshots or "
                                "outcomes from other candidates as evidence for "
                                f"Candidate {j}. Evaluate completion from the "
                                "prior screenshot in this trajectory and the "
                                "action history, not from any other candidate "
                                "trajectory. ---"
                            ),
                        }
                    )

    content_parts.append(
        {
            "type": "text",
            "text": after_candidates.format(
                n_candidates_minus_one=n_candidates - 1,
                current_step=agent.current_step,
                max_steps=agent.max_steps,
            ).strip(),
        }
    )
    if (
        not getattr(agent, "final_step_terminal_only", True)
        and agent.current_step >= agent.max_steps
    ):
        content_parts.append({"type": "text", "text": "\n\n" + SCORED_LAST_STEP_NOTE})

    if tutorial_content_parts:
        content_parts = (
            [{"type": "text", "text": "TUTORIAL/REFERENCE:\n"}]
            + tutorial_content_parts
            + content_parts
        )

    return system_text, content_parts


def call_judge_llm(
    agent,
    system_text: str,
    content_parts: List[Dict],
    n_candidates: int,
    *,
    candidate_actions: Optional[List[str]] = None,
    current_step_tokens_ref: Optional[Dict] = None,
    select_tokens_ref: Optional[Dict] = None,
) -> Tuple[int, str]:
    """Send the judge prompt to the LLM and parse the selected candidate."""
    agent._gt_judge_raw_response_last = ""
    policy_client = getattr(
        agent, "vllm_policy_client", getattr(agent, "vllm_planner_client", None)
    )
    policy_model = getattr(agent, "policy_model", getattr(agent, "planner_model", None))
    client = agent.vllm_judge_client or policy_client
    model = agent.judge_model if agent.vllm_judge_client else policy_model

    if not client:
        logger.warning("GT-Rollout: no LLM client for judge, using first candidate")
        rationale = "No LLM client available"
        return (0, rationale)

    messages, duplicate_screenshots = deduplicate_prompt_screenshots(
        [
            {"role": "system", "content": system_text},
            {"role": "user", "content": content_parts},
        ]
    )
    if duplicate_screenshots:
        logger.info(
            "GT-Rollout judge prompt replaced %d duplicate screenshot(s) "
            "with text references",
            duplicate_screenshots,
        )

    (
        judge_temperature,
        judge_top_p,
        judge_extra_body,
        judge_max_tokens,
    ) = _judge_sampling_kwargs(agent)
    retry_start = time.time()
    selection_retry_used = False
    while True:
        parse_failure = None
        try:
            request_messages = (
                _messages_with_selection_retry_instruction(
                    messages,
                    n_candidates,
                    candidate_actions,
                )
                if selection_retry_used
                else messages
            )
            create_kwargs = {
                "model": model,
                "messages": request_messages,
                "max_tokens": judge_max_tokens,
                "temperature": judge_temperature,
            }
            if judge_top_p is not None:
                create_kwargs["top_p"] = judge_top_p
            if judge_extra_body:
                create_kwargs["extra_body"] = judge_extra_body
            response = create_with_remote_media(client, **create_kwargs)
            raw_content = response.choices[0].message.content
            response_text = (raw_content or "").strip()
            agent._gt_judge_raw_response_last = response_text
            tokens_used = getattr(response.usage, "total_tokens", 0)

            if current_step_tokens_ref is not None:
                current_step_tokens_ref["value"] = (
                    current_step_tokens_ref.get("value", 0) + tokens_used
                )
            if select_tokens_ref is not None:
                select_tokens_ref["value"] = (
                    select_tokens_ref.get("value", 0) + tokens_used
                )

            finish_reason = getattr(response.choices[0], "finish_reason", None)
            selected: Optional[int] = None
            parsed_rationale = response_text
            parse_error = None
            try:
                selected, parsed_rationale = _parse_gt_judge_json(
                    response_text,
                    n_candidates,
                )
            except Exception as exc:
                parse_error = exc

            valid_selection = (
                type(selected) is int and 0 <= selected < n_candidates
            )
            if valid_selection and finish_reason == "length":
                # A complete ranking was parsed; only the thought was cut off.
                # Regex fallback returns an empty thought, so keep the raw text
                # for DONE_CHECK NOT-MET detection downstream.
                parsed_rationale = parsed_rationale or response_text
                logger.warning(
                    "GT-Rollout judge response truncated (finish_reason=length) "
                    "after a complete ranking; accepting candidate %d",
                    selected,
                )
            if valid_selection:
                logger.info(
                    "GT-Rollout judge selected candidate %d: %s",
                    selected,
                    response_text[:300],
                )
                return (
                    selected,
                    f"GT-Rollout judge: {parsed_rationale[:1000]}",
                )

            parse_reason = str(
                parse_error
                or (
                    "valid JSON selection"
                    if valid_selection
                    else f"invalid candidate index: {selected}"
                )
            )
            invalid_reason = (
                f"{parse_reason}; finish_reason=length"
                if finish_reason == "length"
                else parse_reason
            )
            if not selection_retry_used:
                selection_retry_used = True
                logger.warning(
                    "GT-Rollout judge response invalid (%s); retrying once with compact JSON instruction",
                    invalid_reason,
                )
                continue

            logger.warning(
                "GT-Rollout judge: could not parse selection after retry; "
                "response=%r; parse_reason=%s; finish_reason=%s",
                response_text,
                parse_reason,
                finish_reason,
            )
            parse_failure = RuntimeError(
                "GT-Rollout judge parse error after retry: "
                f"response={response_text!r}; parse_reason={parse_reason}; "
                f"finish_reason={finish_reason}"
            )

        except Exception as e:
            if _is_context_length_error(e):
                logger.error(
                    "GT-Rollout judge context length exceeded (non-retryable): %s", e
                )
                raise
            elapsed = time.time() - retry_start
            remaining = VLLM_UNAVAILABLE_TIMEOUT - elapsed
            if remaining <= 0:
                logger.error(
                    "GT-Rollout judge call failed after %.0fs of retries: %s",
                    elapsed,
                    e,
                )
                raise VLLMUnavailableError(
                    "GT-Rollout judge call failed after "
                    f"{elapsed:.0f}s of retries: {e}",
                    role="judge",
                    elapsed_s=elapsed,
                    original_error=str(e),
                ) from e
            wait = min(VLLM_UNAVAILABLE_RETRY_INTERVAL, remaining)
            logger.warning(
                "GT-Rollout judge vLLM unavailable (%s). Retrying in %.0fs (%.0fs/%.0fs elapsed)...",
                e,
                wait,
                elapsed,
                VLLM_UNAVAILABLE_TIMEOUT,
            )
            sleep_start = time.time()
            time.sleep(wait)
            _record_judge_unavailable_wait(agent, time.time() - sleep_start)

        if parse_failure is not None:
            raise parse_failure


def judge_with_next_gt_states(
    agent,
    instruction: str,
    obs: Dict,
    proposed_actions: List[Dict],
    trajectories: List[List[Tuple[str, Optional[bytes]]]],
    *,
    current_step_tokens_ref: Optional[Dict] = None,
    select_tokens_ref: Optional[Dict] = None,
) -> Tuple[int, str]:
    """Call the judge with actual next-state screenshots/trajectories."""
    system_text, content_parts = build_judge_messages(
        agent, instruction, obs, proposed_actions, trajectories
    )
    messages = [
        {"role": "system", "content": system_text},
        {"role": "user", "content": content_parts},
    ]
    # Log the GT judge prompt so the monitor can display it alongside
    # policy/grounding prompts in "Worker 0 Prompts".
    log_fn = getattr(agent, "_log_prompts_if_debug", None)
    if log_fn:
        log_messages, _duplicate_screenshots = deduplicate_prompt_screenshots(messages)
        log_fn("gt_judge", log_messages, step=getattr(agent, "current_step", None))
    return call_judge_llm(
        agent,
        system_text,
        content_parts,
        n_candidates=len(proposed_actions),
        candidate_actions=[
            proposed_action.get("action", "") for proposed_action in proposed_actions
        ],
        current_step_tokens_ref=current_step_tokens_ref,
        select_tokens_ref=select_tokens_ref,
    )
