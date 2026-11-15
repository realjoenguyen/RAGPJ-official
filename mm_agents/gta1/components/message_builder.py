"""
Message builder for GTA1 agent.
Handles building message history for policy and judge.

Policy: full history (instruction + prior steps + current screenshot).
Judge (normal and --rag): policy-style history; tutorial/RAG added by Judge.
R-WoM rollout/judge: same policy-style history as judge/policy; tutorial passed separately.
"""

import os
import re
import time
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.prompt_policy_K_actions import (
    POLICY_K_ROLE,
    POLICY_FINAL_STEP_NOTE,
    POLICY_ROLE_SELECTOR,
    POLICY_K_ROLE_ADAPTIVE,
    POLICY_K_ROLE_WITH_TUTORIAL,
    POLICY_K_ROLE_WITH_TUTORIAL_ADAPTIVE,
    POLICY_K_USER,
    to_rwom_policy_format,
)
from mm_agents.gta1.prompt_gta1_judge_common import SCORED_LAST_STEP_NOTE
from mm_agents.gta1.prompt_policy_vanilla import (
    POLICY_VANILLA_SYSTEM,
    POLICY_VANILLA_SYSTEM_WITH_TUTORIAL,
    POLICY_VANILLA_USER_PROMPT,
)
from mm_agents.gta1.prompt_with_answer import (
    filter_answer_prompt,
    shared_system_prompt,
)
from mm_agents.gta1.utils.image_utils import history_screenshot_changed

INSTRUCTION_HEADER = "# TASK INSTRUCTION"
HISTORY_HEADER = "# HISTORY"
CURRENT_STEP_HEADER = "CURRENT STEP:"  # for R-WoM rollout
DEFAULT_NUM_RECENT_THOUGHTS = 5
# Step-history text budget. Long code actions (e.g. LibreOffice uno scripts)
# grow the prompt past the 30000-token vLLM context; once the history text
# exceeds this many characters the oldest steps are dropped. Measured ~2.7
# chars/token on calc history: 40000 chars ~= 15K tokens, ~17K-token prompt.
# ponytail: char proxy, not a tokenizer count; switch to vLLM prompt_tokens if it misfires.
MAX_HISTORY_TEXT_CHARS = int(os.environ.get("OSWORLD_MAX_HISTORY_TEXT_CHARS", "40000"))
STEP_COUNTER_RE = re.compile(
    r"\n*You are on step (?P<current_step>\d+) of "
    r"(?:maximum )?(?P<max_steps>\d+) steps\.\n*"
)


def resolve_num_recent_thoughts(
    num_recent_thoughts: Optional[int],
    *,
    include_old_thought: bool = False,
) -> int:
    """Resolve legacy all-thought history into the numeric history window."""
    if num_recent_thoughts is None:
        value = -1 if include_old_thought else DEFAULT_NUM_RECENT_THOUGHTS
    else:
        value = int(num_recent_thoughts)
    if value < -1:
        raise ValueError(f"num_recent_thoughts must be -1 or greater, got {value}")
    return value


def _fill_prompt_template(template: str, fmt: Dict[str, object]) -> str:
    """Replace only known prompt placeholders, leaving literal braces intact."""
    text = template
    for key, value in fmt.items():
        text = text.replace(f"{{{key}}}", str(value))
    return text


def build_instruction_header_parts(instruction: str) -> List[Dict]:
    """Build the instruction + history header content parts (reused by policy, rollout, judge)."""
    return [
        {"type": "text", "text": f"\n{INSTRUCTION_HEADER}\n{instruction}\n"},
        {"type": "text", "text": f"\n{HISTORY_HEADER}\n"},
    ]


def build_policy_step_reminder(current_step: int, max_steps: int) -> str:
    return f"You are on step {current_step} of maximum {max_steps} steps.\n"


def _split_policy_context_parts(
    content_parts: List[Dict],
    current_step: int,
) -> Tuple[List[Dict], List[Dict]]:
    """Split legacy policy content into history and current screenshot sections."""
    relevant_parts: List[Dict] = []
    for part in content_parts:
        if not isinstance(part, dict) or part.get("type") != "text":
            relevant_parts.append(part)
            continue
        text = part.get("text", "")
        stripped = text.strip()
        if stripped.startswith(INSTRUCTION_HEADER):
            continue
        if stripped == HISTORY_HEADER:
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
            CURRENT_STEP_HEADER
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


def _build_policy_k_user_content(
    *,
    instruction: str,
    tutorial_parts: Optional[List[Dict]],
    history_parts: List[Dict],
    current_screenshot_parts: List[Dict],
    role_text: str,
    current_step: int,
    max_steps: int,
    k: int,
    delimiter: str,
) -> List[Dict]:
    tutorial_marker = "{tutorial}"
    instruction_marker = "{instruction}"
    history_marker = "{history}"
    current_screenshot_marker = "{current_screenshot}"
    rendered = POLICY_K_USER
    for placeholder, value in (
        ("{tutorial}", tutorial_marker),
        ("{instruction}", instruction_marker),
        ("{history}", history_marker),
        ("{current_screenshot}", current_screenshot_marker),
        ("{current_step}", str(current_step)),
        ("{max_steps}", str(max_steps)),
        ("{K}", str(k)),
        ("{DELIMITER}", delimiter),
        # Last: role text is already filled and may hold literal braces.
        ("{role}", role_text),
    ):
        rendered = rendered.replace(placeholder, value)
    tutorial_prefix, rest = rendered.split(tutorial_marker, 1)
    tutorial_suffix, rest = rest.split(instruction_marker, 1)
    instruction_suffix, rest = rest.split(history_marker, 1)
    history_suffix, current_screenshot_suffix = rest.split(
        current_screenshot_marker,
        1,
    )
    tutorial_block = (
        list(tutorial_parts) if tutorial_parts else [{"type": "text", "text": "None"}]
    )
    return (
        [{"type": "text", "text": tutorial_prefix}]
        + tutorial_block
        + [
            {
                "type": "text",
                "text": tutorial_suffix + instruction + instruction_suffix,
            }
        ]
        + history_parts
        + [{"type": "text", "text": history_suffix}]
        + current_screenshot_parts
        + [{"type": "text", "text": current_screenshot_suffix}]
    )


def _build_policy_vanilla_user_content(
    *,
    instruction: str,
    tutorial_parts: Optional[List[Dict]],
    history_parts: List[Dict],
    current_screenshot_parts: List[Dict],
    current_step: int,
    max_steps: int,
) -> List[Dict]:
    tutorial_marker = "{tutorial}"
    instruction_marker = "{instruction}"
    history_marker = "{history}"
    current_screenshot_marker = "{current_screenshot}"
    rendered = POLICY_VANILLA_USER_PROMPT
    for placeholder, value in (
        ("{tutorial}", tutorial_marker),
        ("{instruction}", instruction_marker),
        ("{history}", history_marker),
        ("{current_screenshot}", current_screenshot_marker),
        ("{current_step}", str(current_step)),
        ("{max_steps}", str(max_steps)),
    ):
        rendered = rendered.replace(placeholder, value)
    tutorial_prefix, rest = rendered.split(tutorial_marker, 1)
    tutorial_suffix, rest = rest.split(instruction_marker, 1)
    instruction_suffix, rest = rest.split(history_marker, 1)
    history_suffix, current_screenshot_suffix = rest.split(
        current_screenshot_marker,
        1,
    )
    tutorial_block = (
        list(tutorial_parts) if tutorial_parts else [{"type": "text", "text": "None"}]
    )
    return (
        [{"type": "text", "text": tutorial_prefix}]
        + tutorial_block
        + [
            {
                "type": "text",
                "text": tutorial_suffix + instruction + instruction_suffix,
            }
        ]
        + history_parts
        + [{"type": "text", "text": history_suffix}]
        + current_screenshot_parts
        + [{"type": "text", "text": current_screenshot_suffix}]
    )


def move_step_counter_to_prompt_end(messages: List[Dict]) -> List[Dict]:
    """Return messages with the dynamic step counter as the final text part."""
    final_step_line: Optional[str] = None
    moved_messages: List[Dict] = []

    def _strip_step_counter(text: str) -> str:
        nonlocal final_step_line
        for match in STEP_COUNTER_RE.finditer(text):
            final_step_line = (
                "You are on step "
                f"{match.group('current_step')} of maximum "
                f"{match.group('max_steps')} steps."
            )
        return STEP_COUNTER_RE.sub("\n", text)

    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            new_text = _strip_step_counter(content)
            if not new_text.strip() and new_text != content:
                continue
            new_message = dict(message)
            new_message["content"] = new_text
            moved_messages.append(new_message)
            continue

        if isinstance(content, list):
            new_content = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    text = part.get("text", "")
                    if not isinstance(text, str):
                        new_content.append(part)
                        continue
                    new_text = _strip_step_counter(text)
                    if not new_text.strip() and new_text != text:
                        continue
                    new_part = dict(part)
                    new_part["text"] = new_text
                    new_content.append(new_part)
                else:
                    new_content.append(part)
            if not new_content and new_content != content:
                continue
            new_message = dict(message)
            new_message["content"] = new_content
            moved_messages.append(new_message)
            continue

        moved_messages.append(message)

    if final_step_line:
        moved_messages.append(
            {
                "role": "user",
                "content": [{"type": "text", "text": "\n" + final_step_line}],
            }
        )
    return moved_messages


def _execution_error_parts(obs: Dict) -> List[Dict]:
    """Surface a failed guest-side execution of the previous action so the
    policy/judge can recover instead of assuming the action took effect."""
    last_exec_error = (
        obs.get("last_action_execution_error") if isinstance(obs, dict) else None
    )
    if not last_exec_error:
        return []
    return [
        {
            "type": "text",
            "text": (
                "\nNOTE: The previous action FAILED to execute in the VM:\n"
                f"{last_exec_error}\n"
                "The screen may be unchanged. Diagnose and correct the "
                "action instead of assuming it succeeded.\n"
            ),
        }
    ]


def _action_text(step_actions: List) -> str:
    """``Action:`` block for one history step."""
    lines = [
        str(action[0]) if isinstance(action, list) and action else str(action)
        for action in step_actions
    ]
    return "Action:\n" + "\n".join(lines)


def _folded_window_start(num_steps: int, window: int, fold: int) -> int:
    """First history step inside a ``window``-step window.

    ``fold`` 0 slides the window one step per step. ``fold`` > 0 drops the oldest
    steps ``fold`` at a time, so between folds each prompt is an exact prefix of
    the next one (vLLM prefix caching only reuses exact prefixes).
    """
    if not fold:
        return max(0, num_steps - window)
    start = 0
    while num_steps - start > window:
        start += fold
    return min(start, num_steps)


def _history_start_idx(
    thoughts: List[str],
    actions: List,
    thought_start_idx: int,
    screenshot_start_idx: int,
) -> int:
    """First step to keep so history text fits MAX_HISTORY_TEXT_CHARS.

    Drops the oldest steps; steps inside the screenshot window are never dropped.
    """
    text_chars = 0
    for i in range(len(thoughts) - 1, -1, -1):
        text_chars += sum(len(str(a)) for a in actions[i])
        if i >= thought_start_idx and thoughts[i]:
            text_chars += len(thoughts[i])
        if text_chars > MAX_HISTORY_TEXT_CHARS and i < screenshot_start_idx:
            return i + 1
    return 0


class MessageBuilder:
    """Builds message history for policy and judge."""

    # R-WoM per-candidate thought policy format; set by GTA1AgentRWoM.
    per_candidate_thought = False

    def __init__(
        self,
        max_image_history_length: int,
        debug_no_images: bool = False,
        use_webp: bool = False,
        max_image_pixels: Optional[int] = None,
        max_image_history_pixels: Optional[int] = 200_000,
        adaptive_history_pixels: bool = False,
        max_image_history_pixels_static: Optional[int] = None,
        policy_single_call_k: bool = True,
        adaptive_policy: bool = False,
        num_needed_proposed_actions: int = 3,
        client_password: str = "password",
        current_step: int = 1,
        max_steps: int = 100,
        policy_candidate_delim: str = "===CANDIDATE===",
        screenshot_mime: str = "image/png",
        encode_screenshot_fn=None,
        resize_factor: int = 28,
        logger=None,
        use_rag: bool = True,
        thought_in_history: bool = True,
        include_old_thought: bool = False,
        num_recent_thoughts: Optional[int] = None,
        allow_answer: bool = False,
        history_fold_size: int = 0,
    ):
        self.max_image_history_length = max_image_history_length
        # 0 = slide history windows one step per step; >0 = drop in chunks.
        self.history_fold_size = max(0, int(history_fold_size or 0))
        self.debug_no_images = debug_no_images
        self.use_webp = use_webp
        self.max_image_pixels = max_image_pixels
        self.max_image_history_pixels = (
            int(max_image_history_pixels)
            if max_image_history_pixels is not None
            else max_image_pixels
        )
        self.adaptive_history_pixels = bool(adaptive_history_pixels)
        self.max_image_history_pixels_static = (
            int(max_image_history_pixels_static)
            if max_image_history_pixels_static is not None
            # Default: half of the (possibly model-tuned) changed-tier budget,
            # so an unchanged step never gets *more* pixels than a changed one.
            else max(1, self.max_image_history_pixels // 2)
        )
        self.policy_single_call_k = policy_single_call_k
        self.adaptive_policy = bool(adaptive_policy)
        self.num_needed_proposed_actions = num_needed_proposed_actions
        self.client_password = client_password
        self.current_step = current_step
        self.max_steps = max_steps
        self.final_step_terminal_only = True
        self._policy_candidate_delim = policy_candidate_delim
        self._screenshot_mime = screenshot_mime
        self.encode_screenshot_fn = encode_screenshot_fn
        self.resize_factor = resize_factor
        self.logger = logger
        self.thought_in_history = thought_in_history
        self.num_recent_thoughts = resolve_num_recent_thoughts(
            num_recent_thoughts,
            include_old_thought=include_old_thought,
        )
        self.include_old_thought = self.num_recent_thoughts == -1
        self.use_rag = use_rag
        self.allow_answer = allow_answer

    def _screenshot_cache_key(self, max_pixels: Optional[int] = None) -> str:
        if max_pixels is None:
            max_pixels = self.max_image_pixels
        return (
            f"{self._screenshot_mime}|webp={int(bool(self.use_webp))}|"
            f"max={max_pixels}|factor={self.resize_factor}"
        )

    def _cached_encoded_screenshot(
        self,
        obs: Dict,
        max_pixels: Optional[int] = None,
    ) -> Optional[str]:
        if max_pixels is None:
            max_pixels = self.max_image_pixels
        key = self._screenshot_cache_key(max_pixels)
        cache = obs.get("_policy_screenshot_cache")
        if isinstance(cache, dict):
            cached = cache.get(key)
            if isinstance(cached, str):
                return cached
        if (
            max_pixels == self.max_image_pixels
            and obs.get("_policy_screenshot_cache_key") == key
        ):
            cached = obs.get("policy_screenshot")
            if isinstance(cached, str):
                return cached
        return None

    def _store_encoded_screenshot(
        self,
        obs: Dict,
        encoded: Optional[str],
        max_pixels: Optional[int] = None,
    ) -> None:
        if encoded is None:
            return
        if max_pixels is None:
            max_pixels = self.max_image_pixels
        key = self._screenshot_cache_key(max_pixels)
        cache = obs.get("_policy_screenshot_cache")
        if not isinstance(cache, dict):
            cache = {}
            obs["_policy_screenshot_cache"] = cache
        cache[key] = encoded
        # Keep the legacy policy_screenshot alias bound to the current-step cap.
        # Historical re-encoding must not downgrade a cached current screenshot.
        if max_pixels == self.max_image_pixels:
            obs["_policy_screenshot_cache_key"] = key
            obs["policy_screenshot"] = encoded

    def _encode_observation_screenshot(
        self,
        obs: Dict,
        max_pixels: Optional[int] = None,
    ) -> Optional[str]:
        if max_pixels is None:
            max_pixels = self.max_image_pixels
        cached = self._cached_encoded_screenshot(obs, max_pixels=max_pixels)
        if cached is not None:
            return cached
        if self.encode_screenshot_fn is None:
            return None
        encoded = self.encode_screenshot_fn(
            obs["screenshot"],
            use_webp=self.use_webp,
            max_pixels=max_pixels,
            resize_factor=self.resize_factor,
        )
        self._store_encoded_screenshot(obs, encoded, max_pixels=max_pixels)
        return encoded

    def _resolve_history_max_pixels(
        self,
        observations: List[Dict],
        idx: int,
    ) -> Optional[int]:
        """Pick the pixel budget for one history screenshot.

        Off by default: returns the flat ``max_image_history_pixels`` cap
        unchanged. When ``adaptive_history_pixels`` is on, compares this
        step's screenshot against the prior step's — an unchanged screen
        gets the smaller ``max_image_history_pixels_static`` budget, a
        changed one keeps the full ``max_image_history_pixels`` budget. The
        first shown history step has no prior frame to diff against, so it
        always keeps the full budget.
        """
        if not self.adaptive_history_pixels:
            return self.max_image_history_pixels
        if idx <= 0:
            return self.max_image_history_pixels
        prev_obs = observations[idx - 1]
        cur_obs = observations[idx]
        prev_screenshot = (
            prev_obs.get("screenshot") if isinstance(prev_obs, dict) else None
        )
        cur_screenshot = (
            cur_obs.get("screenshot") if isinstance(cur_obs, dict) else None
        )
        changed = history_screenshot_changed(prev_screenshot, cur_screenshot)
        return (
            self.max_image_history_pixels
            if changed
            else self.max_image_history_pixels_static
        )

    def _image_url_part(self, encoded: str) -> Dict:
        return {
            "type": "image_url",
            "image_url": {
                "url": f"data:{self._screenshot_mime};base64,{encoded}",
                "detail": "high",
            },
        }

    def _history_window(
        self,
        thoughts: List[str],
        actions: List,
        include_thoughts: bool,
        observations: Optional[List[Dict]],
    ) -> Tuple[int, int, int]:
        """First step index with a thought, with a screenshot, and shown at all."""
        num_steps = len(thoughts)
        if not include_thoughts:
            thought_start_idx = num_steps
        elif self.num_recent_thoughts == -1:
            thought_start_idx = 0
        elif self.num_recent_thoughts == 0:
            thought_start_idx = num_steps
        else:
            thought_start_idx = max(0, num_steps - self.num_recent_thoughts)
        fold = self.history_fold_size
        if self.max_image_history_length > 0:
            window_start_idx = _folded_window_start(
                num_steps, self.max_image_history_length, fold
            )
        else:
            window_start_idx = num_steps
        # Text-only callers (R-WoM rollout) get no screenshots but keep the window.
        screenshot_start_idx = (
            window_start_idx if observations is not None else num_steps
        )
        if fold and include_thoughts and self.num_recent_thoughts > 0:
            # Thoughts fold with the screenshot window so both break the prefix
            # together; text-only callers keep thoughts for the same steps.
            thought_start_idx = window_start_idx

        # Fold keeps window steps (and their thoughts) out of the text trim.
        protect_start_idx = window_start_idx if fold else screenshot_start_idx
        history_start_idx = _history_start_idx(
            thoughts, actions, thought_start_idx, protect_start_idx
        )
        if fold and history_start_idx:
            # Trim old steps in fold-size chunks so the omitted line rarely changes.
            history_start_idx = min(
                -(-history_start_idx // fold) * fold, window_start_idx
            )
        return thought_start_idx, screenshot_start_idx, history_start_idx

    def build_step_history_parts(
        self,
        thoughts: List[str],
        actions: List,
        include_thoughts: Optional[bool] = None,
        observations: Optional[List[Dict]] = None,
    ) -> Tuple[List[Dict], int]:
        """Build content parts for step history (Screenshot + Thought + Action per step).

        Screenshots are interleaved for the most recent ``max_image_history_length``
        steps so the model sees each screenshot next to its thought/action context.
        Thought text uses ``num_recent_thoughts`` independently from screenshot
        history. ``-1`` keeps all thoughts, ``0`` omits them, and positive
        values keep that many recent steps. Older steps keep only actions.

        Prefix-cache note: the sliding window means one step loses its screenshot
        each iteration, breaking the prefix at that point. With finite thought
        history, steps before the window become action-only text and never change
        after their screenshot has aged out → stable prefix.

        Args:
            thoughts: list of thought strings per step.
            actions: list of action entries per step.
            include_thoughts: whether to include thoughts. Defaults to self.thought_in_history.
            observations: optional list of observation dicts (with "screenshot" key).

        Returns:
            (parts, num_images_encoded).
        """
        if include_thoughts is None:
            include_thoughts = self.thought_in_history

        num_steps = len(thoughts)
        thought_start_idx, screenshot_start_idx, history_start_idx = (
            self._history_window(thoughts, actions, include_thoughts, observations)
        )
        parts: List[Dict] = []
        num_images_encoded = 0
        if history_start_idx > 0:
            parts.append(
                {
                    "type": "text",
                    "text": f"[Steps 1-{history_start_idx} omitted: history too long.]\n",
                }
            )
        for i in range(history_start_idx, num_steps):
            step_header = f"Step {i + 1}:\n"
            thought_part = ""
            if i >= thought_start_idx and i < len(thoughts) and thoughts[i]:
                thought_part = f"Thought:\n{thoughts[i]}\n"

            action_messages = _action_text(actions[i])

            if i >= screenshot_start_idx and observations is not None:
                # Step with screenshot: Screenshot → Thought → Action. The
                # current step renders as "Step N:\nScreenshot:\n<img>", so
                # this entry extends it and the image stays prefix-cached.
                parts.append(
                    {
                        "type": "text",
                        "text": step_header + "Screenshot:\n",
                    }
                )
                if not self.debug_no_images and self.encode_screenshot_fn is not None:
                    encoded = self._encode_observation_screenshot(
                        observations[i],
                        max_pixels=self._resolve_history_max_pixels(observations, i),
                    )
                    if encoded is not None:
                        num_images_encoded += 1
                        parts.append(self._image_url_part(encoded))
                parts.append(
                    {"type": "text", "text": thought_part + action_messages + "\n"}
                )
            else:
                # Text-only step (outside screenshot window)
                parts.append(
                    {
                        "type": "text",
                        "text": step_header + thought_part + action_messages + "\n",
                    }
                )
        return parts, num_images_encoded

    def build_history_content(
        self,
        instruction: str,
        obs: Dict,
        thoughts: List[str],
        actions: List,
        current_step_thought: Optional[str] = None,
        observations: Optional[List[Dict]] = None,
        include_instruction_header: bool = True,
        **_kwargs,
    ) -> Tuple[List[Dict], int]:
        """Build shared history content (instruction + step history + current screenshot).

        Step history interleaves screenshots for the most recent
        ``max_image_history_length`` steps (Screenshot → Thought → Action).
        Older steps are text-only and never change → stable prefix for KV cache.

        Returns (content_parts, num_images_encoded).
        """
        build_start = time.time()
        content_parts: List[Dict] = (
            build_instruction_header_parts(instruction)
            if include_instruction_header
            else []
        )
        num_images_encoded = 0
        encode_start = time.time()

        # Step history (text-only for old steps, with screenshot for recent steps)
        step_parts, history_images = self.build_step_history_parts(
            thoughts,
            actions,
            observations=observations,
        )
        content_parts.extend(step_parts)
        num_images_encoded += history_images

        # Current step screenshot
        content_parts.append(
            {"type": "text", "text": f"Step {self.current_step}:\nScreenshot:\n"}
        )
        if self.debug_no_images:
            content_parts.append(
                {
                    "type": "text",
                    "text": "[Image omitted for debug (GTA1_DEBUG_IMAGES=0).]\n",
                }
            )
        else:
            assert self.encode_screenshot_fn is not None, (
                "encode_screenshot_fn required when not debug_no_images"
            )
            current_encoded_img = self._encode_observation_screenshot(obs)
            # Store the policy-compressed version so callers can distinguish
            # the raw VM screenshot (obs["screenshot"], 1920x1080 PNG bytes)
            # from what the policy actually sees (base64 of resized image).
            obs["policy_screenshot"] = current_encoded_img
            if current_encoded_img is not None:
                num_images_encoded += 1
                content_parts.append(self._image_url_part(current_encoded_img))
            else:
                content_parts.append(
                    {
                        "type": "text",
                        "text": "[Screenshot unavailable (corrupt image).]\n",
                    }
                )

        content_parts.extend(_execution_error_parts(obs))

        # Add current step thought only when provided (judge/R-WoM). Planner does not pass it.
        if current_step_thought is not None:
            thought_text = (current_step_thought or "").strip()
            content_parts.append(
                {
                    "type": "text",
                    "text": f"Thought:\n{thought_text}",
                }
            )

        if self.logger:
            total_encode_time = time.time() - encode_start
            self.logger.info(
                f"History content: {num_images_encoded} images encoded in {total_encode_time:.3f}s"
            )
        build_duration = time.time() - build_start
        if self.logger:
            self.logger.info(
                f"_build_history_content completed in {build_duration:.3f}s"
            )

        return content_parts, num_images_encoded

    def build_policy_vanilla_user_content(
        self,
        instruction: str,
        obs: Dict,
        thoughts: List[str],
        actions: List,
        policy_tutorial_parts: Optional[List[Dict]] = None,
        observations: Optional[List[Dict]] = None,
    ) -> Tuple[List[Dict], int]:
        content_parts, num_images_encoded = self.build_history_content(
            instruction,
            obs,
            thoughts,
            actions,
            observations=observations,
            include_instruction_header=False,
        )
        history_parts, current_screenshot_parts = _split_policy_context_parts(
            content_parts,
            self.current_step,
        )
        user_content = _build_policy_vanilla_user_content(
            instruction=instruction,
            tutorial_parts=policy_tutorial_parts,
            history_parts=history_parts,
            current_screenshot_parts=current_screenshot_parts,
            current_step=self.current_step,
            max_steps=self.max_steps,
        )
        if not self.final_step_terminal_only and self.current_step >= self.max_steps:
            user_content.append(
                {"type": "text", "text": "\n\n" + SCORED_LAST_STEP_NOTE}
            )
        return user_content, num_images_encoded

    def build_current_screenshot_content_parts(
        self, obs: Dict
    ) -> Tuple[List[Dict], int]:
        """Build content parts for current step screenshot only (no instruction, no prior steps).
        Used by R-WoM rollout so history input is only current screenshot + current thought.
        Returns (content_parts, num_images_encoded).
        Also sets obs["policy_screenshot"] to the encoded base64 string.
        """
        num_images_encoded = 0
        content_parts: List[Dict] = [
            {
                "type": "text",
                "text": f"{CURRENT_STEP_HEADER} Step {self.current_step} Screenshot:\n",
            }
        ]
        if self.debug_no_images:
            content_parts.append(
                {
                    "type": "text",
                    "text": "[Image omitted for debug (GTA1_DEBUG_IMAGES=0).]\n",
                }
            )
        else:
            assert self.encode_screenshot_fn is not None, (
                "encode_screenshot_fn required when not debug_no_images"
            )
            current_encoded_img = self._encode_observation_screenshot(obs)
            obs["policy_screenshot"] = current_encoded_img
            if current_encoded_img is not None:
                num_images_encoded = 1
                content_parts.append(self._image_url_part(current_encoded_img))
            else:
                content_parts.append(
                    {
                        "type": "text",
                        "text": "[Screenshot unavailable (corrupt image).]\n",
                    }
                )
        return content_parts, num_images_encoded

    def build_policy_messages(
        self,
        instruction: str,
        obs: Dict,
        thoughts: List[str],
        actions: List,
        policy_tutorial_parts: Optional[List[Dict]] = None,
        observations: Optional[List[Dict]] = None,
        **_kwargs,
    ) -> List[Dict]:
        """Build the message history for the policy.
        When policy_tutorial_parts is set (--rag: put tutorial to policy), prepend tutorial to user content and use WITH_TUTORIAL role tail.
        """
        build_start = time.time()
        cur_step_prompt = build_policy_step_reminder(
            self.current_step,
            self.max_steps,
        )

        fmt = {
            "CLIENT_PASSWORD": self.client_password or "",
            "current_step": self.current_step,
            "max_steps": self.max_steps,
        }
        if self.policy_single_call_k:
            action_count = str(int(self.num_needed_proposed_actions))
            fmt["K"] = action_count
            fmt["ACTION N"] = action_count
            fmt["DELIMITER"] = self._policy_candidate_delim

        content_parts, num_images_encoded = self.build_history_content(
            instruction,
            obs,
            thoughts,
            actions,
            observations=observations,
            include_instruction_header=not self.policy_single_call_k,
        )
        # Role text: use WITH_TUTORIAL variant when tutorial is in user message (--rag for policy).
        use_tutorial_tail = bool(policy_tutorial_parts)
        role_text = ""
        scored_last_step = (
            not self.final_step_terminal_only and self.current_step >= self.max_steps
        )
        if self.policy_single_call_k:
            if self.adaptive_policy:
                role_prompt = (
                    POLICY_K_ROLE_WITH_TUTORIAL_ADAPTIVE
                    if use_tutorial_tail
                    else POLICY_K_ROLE_ADAPTIVE
                )
            else:
                role_prompt = (
                    POLICY_K_ROLE_WITH_TUTORIAL
                    if use_tutorial_tail
                    else POLICY_K_ROLE
                )
            if self.per_candidate_thought:
                role_prompt = to_rwom_policy_format(role_prompt)
            system_text = shared_system_prompt(
                allow_answer=self.allow_answer,
                role_text=filter_answer_prompt(
                    _fill_prompt_template(role_prompt, fmt),
                    allow_answer=self.allow_answer,
                ),
            )
            role_text = POLICY_ROLE_SELECTOR
            if (
                not self.adaptive_policy
                and self.final_step_terminal_only
                and self.current_step >= self.max_steps
            ):
                # Fixed-K terminal-only output is impossible when K > the two
                # unique terminal actions; allow 1-2 items via the user tail so
                # the system message (and its prefix cache) stays unchanged.
                role_text += "\n\n" + _fill_prompt_template(POLICY_FINAL_STEP_NOTE, fmt)
            elif scored_last_step:
                role_text += "\n\n" + SCORED_LAST_STEP_NOTE
        else:
            system_text = filter_answer_prompt(
                _fill_prompt_template(
                    POLICY_VANILLA_SYSTEM_WITH_TUTORIAL
                    if use_tutorial_tail
                    else POLICY_VANILLA_SYSTEM,
                    fmt,
                ),
                allow_answer=self.allow_answer,
            )

        if self.policy_single_call_k:
            history_parts, current_screenshot_parts = _split_policy_context_parts(
                content_parts,
                self.current_step,
            )
            user_content = _build_policy_k_user_content(
                instruction=instruction,
                tutorial_parts=policy_tutorial_parts,
                history_parts=history_parts,
                current_screenshot_parts=current_screenshot_parts,
                role_text=role_text,
                current_step=self.current_step,
                max_steps=self.max_steps,
                k=int(self.num_needed_proposed_actions),
                delimiter=self._policy_candidate_delim,
            )
        else:
            if policy_tutorial_parts:
                content_parts = list(policy_tutorial_parts) + content_parts
            user_content = content_parts + [
                {"type": "text", "text": "\n" + cur_step_prompt}
            ]
            if scored_last_step:
                user_content.append(
                    {"type": "text", "text": "\n\n" + SCORED_LAST_STEP_NOTE}
                )

        system_content = [{"type": "text", "text": system_text}]
        messages = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": user_content},
        ]

        build_duration = time.time() - build_start
        if self.logger:
            if self.policy_single_call_k:
                order_desc = "user=policy_k_user_prompt"
            else:
                order_desc = (
                    "user=history+step"
                    if self.use_rag
                    else "user=user+history+tail+cur_step"
                )
            self.logger.info(
                f"Message building completed in {build_duration:.3f}s (2 messages: system=%s, %s, {num_images_encoded} images)",
                "prefix+tail" if self.use_rag else "prefix",
                order_desc,
            )
        return messages

    @staticmethod
    def unfold_messages_to_prompt(messages: List[Dict]) -> str:
        """Unfold policy messages (list of role/content dicts) into a single readable string for inspection.
        Image parts are omitted (no image URLs or base64); only text and a [screenshot] placeholder.
        """
        chunks = []

        def append_text(text: str) -> None:
            if not text:
                return
            if chunks and not chunks[-1].endswith("\n") and not text.startswith("\n"):
                chunks.append("\n")
            chunks.append(text)

        for i, msg in enumerate(messages):
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            append_text(f"--- message {i + 1} [{role}] ---\n")
            if isinstance(content, str):
                append_text(content)
            else:
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "text":
                            append_text(part.get("text", ""))
                        elif part.get("type") == "image_url":
                            append_text("[screenshot]")
                        else:
                            append_text(f"[{part.get('type', 'unknown')}]")
                    else:
                        append_text(str(part))
            append_text("\n")
        return "".join(chunks)
