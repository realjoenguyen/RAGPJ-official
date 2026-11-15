"""
Legacy GTA1 action deduplication helpers.

This module intentionally keeps all deduplication-specific prompt text and runtime
logic in one place. The active GTA1 policy flow no longer calls into this module,
but we keep it available for compatibility and possible future experiments.
"""

import json
import logging
import re
from typing import Dict, List, Optional

logger = logging.getLogger("desktopenv.agent")


GTA1_DEDUPLICATION_PROMPT = """You are an expert at evaluating UI agent actions. Given multiple actions, identify and keep only UNIQUE and DIVERSE actions.

**Same action** = targets the same UI element OR performs the same operation (even if worded differently) OR has the same functional outcome.
**Different action** = targets different elements OR performs different operations OR has different outcomes.

**Examples:**
- "Click the Settings button" and "Click on the Settings option" -> SAME
- "Click Settings" and "Type 'settings' in search" -> DIFFERENT

Here are the actions:
{actions_text}

Return a JSON array of indices (1-based) of unique actions. For example: [1, 3, 5].
Only return the JSON array, nothing else."""


def build_deduplication_prompt(actions: List[List[str]]) -> str:
    """Build the legacy deduplication prompt for a list of actions."""
    actions_text = ""
    for idx, action in enumerate(actions, 1):
        actions_text += f"Action {idx}:\n{action}\n"
    return GTA1_DEDUPLICATION_PROMPT.replace("{actions_text}", actions_text)


def extract_unique_action_indices(raw_response: str, num_actions: int) -> List[int]:
    """Parse a legacy deduplication response into zero-based action indices."""
    if not raw_response or num_actions <= 0:
        return []
    json_match = re.search(r"\[[\d,\s]+\]", raw_response)
    if not json_match:
        return []
    try:
        indices = json.loads(json_match.group())
    except Exception:
        return []
    return [i - 1 for i in indices if 1 <= i <= num_actions]


def deduplicate_actions_with_llm(
    llm_client,
    policy_model: str,
    max_tokens: int,
    actions: List[List[str]],
    current_step_tokens_ref: Optional[Dict] = None,
    policy_tokens_ref: Optional[Dict] = None,
    logger_instance: Optional[logging.Logger] = None,
) -> List[int]:
    """Run legacy LLM-based action deduplication and return zero-based indices."""
    log = logger_instance or logger
    if len(actions) <= 1:
        return list(range(len(actions)))
    if log:
        log.info("Legacy deduplication over %d actions", len(actions))
    try:
        response = llm_client.call_llm(
            {
                "model": policy_model,
                "messages": [
                    {"role": "user", "content": build_deduplication_prompt(actions)}
                ],
                "n": 1,
                "max_completion_tokens": max_tokens,
                "temperature": 0.0,
            },
            model=policy_model,
            current_step_tokens_ref=current_step_tokens_ref,
            policy_tokens_ref=policy_tokens_ref,
        )
        unique_indices = extract_unique_action_indices(
            response[0] if response else "",
            len(actions),
        )
        if unique_indices:
            return unique_indices
    except Exception as exc:
        if log:
            log.warning("Legacy deduplication failed: %s", exc)
    return list(range(len(actions)))
