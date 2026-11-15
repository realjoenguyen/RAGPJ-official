"""Judge prompt message assembly utilities."""

import re
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.prompt_gta1_judge import JUDGE_USER_PROMPT


_LEGACY_HISTORY_HEADER_RE = re.compile(
    r"^HERE\s+IS\s+THE\s+HISTORY\s+UNTIL\s+NOW:$",
    flags=re.I,
)


def _split_judge_context_parts(
    content_parts: List[Dict],
    current_step: int,
) -> Tuple[List[Dict], List[Dict]]:
    """Split old judge context parts into history and current-screenshot sections."""
    relevant_parts: List[Dict] = []
    for part in content_parts:
        if not isinstance(part, dict) or part.get("type") != "text":
            relevant_parts.append(part)
            continue
        text = part.get("text", "")
        stripped = text.strip()
        if stripped.startswith("# TASK INSTRUCTION") or stripped.startswith(
            "TASK INSTRUCTION:"
        ):
            continue
        if stripped == "# HISTORY" or _LEGACY_HISTORY_HEADER_RE.match(stripped):
            continue
        relevant_parts.append(part)

    current_idx: Optional[int] = None
    for idx, part in enumerate(relevant_parts):
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        stripped = str(part.get("text", "")).strip()
        if "Screenshot:" not in stripped:
            continue
        if stripped.startswith(f"Step {current_step}:") or stripped.startswith(
            "CURRENT STEP:"
        ):
            current_idx = idx

    if current_idx is None:
        for idx in range(len(relevant_parts) - 1, -1, -1):
            part = relevant_parts[idx]
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and "Screenshot:" in str(part.get("text", ""))
            ):
                current_idx = idx
                break

    if current_idx is None:
        return relevant_parts, [{"type": "text", "text": "None\n"}]
    return relevant_parts[:current_idx], relevant_parts[current_idx:]


def _build_judge_user_content(
    *,
    instruction: str,
    tutorial_parts: List[Dict],
    history_parts: List[Dict],
    current_screenshot_parts: List[Dict],
    role_text: str,
    candidate_actions: str,
    current_step: int,
    max_steps: int,
) -> List[Dict]:
    tutorial_marker = "{tutorial}"
    history_marker = "{history}"
    current_screenshot_marker = "{current_screenshot}"
    rendered = JUDGE_USER_PROMPT.format(
        tutorial=tutorial_marker,
        instruction=instruction,
        history=history_marker,
        current_screenshot=current_screenshot_marker,
        role=role_text,
        candidate_actions=candidate_actions,
        current_step=current_step,
        max_steps=max_steps,
    )
    tutorial_prefix, rest = rendered.split(tutorial_marker, 1)
    tutorial_suffix, rest = rest.split(history_marker, 1)
    history_suffix, current_screenshot_suffix = rest.split(
        current_screenshot_marker,
        1,
    )
    tutorial_block = (
        tutorial_parts if tutorial_parts else [{"type": "text", "text": "None"}]
    )
    return (
        [{"type": "text", "text": tutorial_prefix}]
        + tutorial_block
        + [{"type": "text", "text": tutorial_suffix}]
        + history_parts
        + [{"type": "text", "text": history_suffix}]
        + current_screenshot_parts
        + [{"type": "text", "text": current_screenshot_suffix}]
    )
