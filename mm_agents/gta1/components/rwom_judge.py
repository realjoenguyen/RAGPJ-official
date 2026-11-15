"""
Listwise R-WoM judge: ranks rollout trajectories and returns best action index.
Uses retrieval-augmented reward estimation prompt from the paper.
"""

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from mm_agents.gta1.prompt_gta1_judge_common import SCORED_LAST_STEP_NOTE
from mm_agents.gta1.components.judge_messages import (
    _split_judge_context_parts,
)
from mm_agents.gta1.components.llm_client import call_with_unavailable_retry
from mm_agents.gta1.components.message_builder import (
    _fill_prompt_template,
)
from mm_agents.gta1.rwom.prompt_rwom_judge import (
    RWOM_JUDGE_SYSTEM,
    RWOM_JUDGE_USER_TEMPLATE,
)
from mm_agents.gta1.prompt_with_answer import filter_answer_prompt
from mm_agents.gta1.components.response_parser import extract_ranking_from_response
from mm_agents.gta1.sampling_params import (
    apply_enable_thinking,
    DEFAULT_RWOM_JUDGE_TEMPERATURE,
    DEFAULT_RWOM_JUDGE_MAX_TOKENS,
)
from mm_agents.gta1.utils.prompt_screenshot_dedupe import (
    deduplicate_prompt_screenshots,
)
from mm_agents.gta1.utils.remote_media import create_with_remote_media

logger = logging.getLogger("desktopenv.agent")

_TUTORIAL_CONTENT_MARKER = "__RWOM_TUTORIAL_CONTENT_PARTS__"
_HISTORY_CONTENT_MARKER = "__RWOM_HISTORY_CONTENT_PARTS__"
_CURRENT_SCREENSHOT_CONTENT_MARKER = "__RWOM_CURRENT_SCREENSHOT_CONTENT_PARTS__"


def _build_rollouts_block(
    rollout_texts: List[str], candidate_thoughts: Optional[List[str]] = None
) -> str:
    thoughts = [t for t in (candidate_thoughts or []) if t]
    # Single-call K policy writes one thought for all candidates: show it once.
    # Separate per-candidate thoughts (K independent policy calls) stay per block.
    shared = thoughts[0] if thoughts and len(set(thoughts)) == 1 else ""
    per_candidate = candidate_thoughts if thoughts and not shared else None
    blocks = "\n\n".join(
        f"--- Candidate {idx} ---\n"
        + (
            f"Thought: {per_candidate[idx]}\n"
            if per_candidate and per_candidate[idx]
            else ""
        )
        + text
        for idx, text in enumerate(rollout_texts)
    )
    return (
        f"Policy thought (shared by all candidates): {shared}\n\n{blocks}"
        if shared
        else blocks
    )


def _insert_content_parts(
    rendered_template: str,
    replacements: List[Tuple[str, List[Dict[str, Any]]]],
) -> List[Dict[str, Any]]:
    content_parts: List[Dict[str, Any]] = []
    remaining = rendered_template
    for marker, parts in replacements:
        before, found, after = remaining.partition(marker)
        if before:
            content_parts.append({"type": "text", "text": before})
        if found:
            content_parts.extend(parts)
            remaining = after
    if remaining:
        content_parts.append({"type": "text", "text": remaining})
    return content_parts


def _build_rwom_judge_user_content(
    instruction: str,
    evidence_text: str,
    rollouts_block: str,
    num_candidates: int,
    step_history: str,
    history_content_parts: Optional[List[Dict[str, Any]]],
    tutorial_content_parts: Optional[List[dict]],
    current_step: int,
    max_steps: int,
):
    # Same split the policy+judge judge applies (judge_messages._split_judge_context_parts):
    # it drops the duplicate "# TASK INSTRUCTION" / "# HISTORY" headers that
    # build_history_content emits, and separates the current screenshot so it
    # lands under its own "# CURRENT SCREENSHOT" heading instead of inside the history.
    current_screenshot_parts: Optional[List[Dict[str, Any]]] = None
    if history_content_parts is not None:
        history_content_parts, current_screenshot_parts = _split_judge_context_parts(
            list(history_content_parts),
            current_step=current_step,
        )
    # An empty split result (step 1: nothing but the current screenshot) must fall
    # back to the text form, otherwise "# STEP HISTORY" renders as a blank section.
    if history_content_parts is not None and not history_content_parts:
        history_content_parts = None
    history_text = (step_history or "").strip() or "No previous steps."
    evidence_value = (
        _TUTORIAL_CONTENT_MARKER if tutorial_content_parts else evidence_text
    )
    history_value = (
        _HISTORY_CONTENT_MARKER if history_content_parts is not None else history_text
    )
    current_screenshot_value = (
        _CURRENT_SCREENSHOT_CONTENT_MARKER if current_screenshot_parts else "None\n"
    )
    rendered = _fill_prompt_template(
        RWOM_JUDGE_USER_TEMPLATE,
        {
            "instruction": instruction,
            "step_history": history_value,
            "current_screenshot": current_screenshot_value,
            "evidence_text": evidence_value,
            "rollouts_block": rollouts_block,
            "num_candidates": num_candidates,
            "num_candidates_minus_one": num_candidates - 1,
            "current_step": current_step,
            "max_steps": max_steps,
        },
    )
    replacements: List[Tuple[str, List[Dict[str, Any]]]] = []
    if tutorial_content_parts:
        replacements.append((_TUTORIAL_CONTENT_MARKER, list(tutorial_content_parts)))
    if history_content_parts is not None:
        replacements.append((_HISTORY_CONTENT_MARKER, list(history_content_parts)))
    if current_screenshot_parts:
        replacements.append(
            (_CURRENT_SCREENSHOT_CONTENT_MARKER, list(current_screenshot_parts))
        )
    if replacements:
        return _insert_content_parts(rendered, replacements)
    return rendered


def _build_create_kwargs(
    model: str,
    messages: List[Dict[str, Any]],
    max_tokens: int,
    temperature: float,
    **kwargs,
) -> Dict[str, Any]:
    extra_body = {}
    for key in ("top_k", "repetition_penalty", "presence_penalty"):
        value = kwargs.get(key)
        if value is not None:
            extra_body[key] = value
    apply_enable_thinking(extra_body, kwargs.get("enable_thinking"))
    create_kwargs: Dict[str, Any] = {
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


def _track_tokens(response, tokens_ref: Optional[dict]) -> None:
    if tokens_ref is None or not hasattr(response, "usage") or response.usage is None:
        return
    tokens_ref["value"] = tokens_ref.get("value", 0) + response.usage.total_tokens


def rank(
    instruction: str,
    evidence_text: str,
    rollout_texts: List[str],
    llm_client,
    model: str,
    max_tokens: int = DEFAULT_RWOM_JUDGE_MAX_TOKENS,
    temperature: float = DEFAULT_RWOM_JUDGE_TEMPERATURE,
    log_prompts_fn: Optional[Callable] = None,
    tokens_ref: Optional[dict] = None,
    raw_response_ref: Optional[dict] = None,
    logger_instance: Optional[logging.Logger] = None,
    step_history: str = "",
    history_content_parts: Optional[List[Dict[str, Any]]] = None,
    tutorial_content_parts: Optional[List[dict]] = None,
    current_step: int = 1,
    max_steps: int = 15,
    allow_answer: bool = False,
    candidate_thoughts: Optional[List[str]] = None,
    final_step_terminal_only: bool = True,
    **kwargs,
) -> Tuple[List[int], str]:
    """Rank candidate rollouts by promise; return (ranking, thought).

    Args:
        instruction: Task objective.
        evidence_text: Tutorial / RAG evidence (can be empty).
        rollout_texts: One trajectory string per candidate (same order as candidates).
        candidate_thoughts: Policy thought per candidate (same order); shown above
            each rollout so the ranker sees the (thought, action) pair, as in R-WoM.
        llm_client: OpenAI-compatible client with chat.completions.create.
        model: Model name.
        max_tokens: Max completion tokens.
        temperature: Sampling temperature.
        log_prompts_fn: Optional (role, messages) logger.
        tokens_ref: Optional dict with "value" for token count.
        raw_response_ref: Optional dict that receives the raw LLM response text.
        logger_instance: Optional logger.

    Returns:
        (ranking, thought): ranking is list of indices 0..M-1 (most promising first).

    Raises:
        ValueError: when the R-WoM judge response cannot be parsed into a valid ranking.
    """
    log = logger_instance or logger
    num_candidates = len(rollout_texts)
    if num_candidates == 0:
        return ([], "")
    evidence_text = (evidence_text or "").strip() or "(No tutorial evidence provided.)"
    rollouts_block = _build_rollouts_block(rollout_texts, candidate_thoughts)
    user_content = _build_rwom_judge_user_content(
        instruction,
        evidence_text,
        rollouts_block,
        num_candidates,
        step_history,
        history_content_parts,
        tutorial_content_parts,
        current_step,
        max_steps,
    )
    if not final_step_terminal_only and current_step >= max_steps:
        note = "\n\n" + SCORED_LAST_STEP_NOTE
        if isinstance(user_content, str):
            user_content += note
        else:
            user_content = list(user_content) + [{"type": "text", "text": note}]
    messages = [
        {
            "role": "system",
            "content": _fill_prompt_template(
                filter_answer_prompt(
                    RWOM_JUDGE_SYSTEM,
                    allow_answer=allow_answer,
                ),
                {
                    "num_candidates": num_candidates,
                    "num_candidates_minus_one": num_candidates - 1,
                },
            ),
        },
        {"role": "user", "content": user_content},
    ]
    messages, duplicate_screenshots = deduplicate_prompt_screenshots(messages)
    if duplicate_screenshots and log:
        log.info(
            "R-WoM judge prompt replaced %d duplicate screenshot(s) "
            "with text references",
            duplicate_screenshots,
        )
    if log_prompts_fn:
        log_prompts_fn("rwom_judge", messages)
    try:
        response = call_with_unavailable_retry(
            lambda: create_with_remote_media(
                llm_client,
                **_build_create_kwargs(
                    model,
                    messages,
                    max_tokens,
                    temperature,
                    **kwargs,
                )
            ),
            "rwom_judge",
            log,
        )
    except Exception as exc:
        err_str = str(exc)
        if "maximum context length" in err_str or "context_length_exceeded" in err_str:
            if log:
                log.error(
                    "Listwise R-WoM judge context length exceeded (non-retryable): %s",
                    exc,
                )
        raise
    if not response.choices or len(response.choices) == 0:
        msg = "Error: listwise R-WoM judge returned empty choices."
        if log:
            log.warning(msg)
        raise ValueError(msg)
    content = (response.choices[0].message.content or "").strip()
    if raw_response_ref is not None:
        raw_response_ref["value"] = content
    _track_tokens(response, tokens_ref)
    return extract_ranking_from_response(content, num_candidates, "R-WoM judge")
