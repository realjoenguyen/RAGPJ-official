"""Step execution helpers for GTA1Agent.predict()."""

import ast
import json
import logging
import os
import random
import re
import time
from types import SimpleNamespace
from typing import Dict, List, Optional

from mm_agents.gta1.prompt_grounding import (
    GROUNDING_MISSING_DESCRIPTION_ERROR,
    GROUNDING_ELEMENT_NOT_FOUND_ERROR,
    GROUNDING_NO_COORDS_ERROR,
)
from mm_agents.gta1.prompt_policy_K_actions_retry import (
    SINGLE_CALL_K_RETRY_PROMPT,
    SINGLE_CALL_K_RETRY_PROMPT_ADAPTIVE,
)
from mm_agents.gta1.prompt_policy_vanilla_retry import RETRY_PROMPT
from mm_agents.gta1.prompt_with_answer import filter_answer_prompt
from mm_agents.gta1.utils.parsing_utils import (
    action_requires_grounding,
    extract_first_agent_function,
    fix_quotes_in_function_string,
)


MAX_RETRIES_PER_STEP = 5
MAX_GROUNDING_DESCRIPTION_REGENS = MAX_RETRIES_PER_STEP * 3
GROUNDING_ESCALATION_THRESHOLD = 3
GTA1_MODEL_NAME = os.environ.get("GTA1_MODEL_NAME", "inclusionAI/UI-Venus-1.5-8B")
GTA1_SERVICE_URL = os.environ.get("GTA1_SERVICE_URL", "http://localhost:8001/v1")

logger = logging.getLogger("desktopenv.agent")


def set_logger(logger_instance):
    global logger
    logger = (
        logger_instance
        if logger_instance is not None
        else logging.getLogger("desktopenv.agent")
    )


def _coerce_policy_timing_value(timing, key):
    try:
        return max(0.0, float(timing.get(key, 0.0)))
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _format_policy_request_completion(total_s, pre_policy_s, policy):
    timing = getattr(policy, "last_request_timing_breakdown", None)
    if not isinstance(timing, dict):
        return (
            f"Policy request completed in {total_s:.2f}s "
            "(building + sending + processing)"
        )
    building_s = max(0.0, pre_policy_s) + _coerce_policy_timing_value(
        timing, "building_s"
    )
    sending_s = _coerce_policy_timing_value(timing, "sending_s")
    processing_s = _coerce_policy_timing_value(timing, "processing_s")
    return (
        f"Policy request completed in {total_s:.2f}s "
        f"[building: {building_s:.2f}s, sending: {sending_s:.2f}s, "
        f"processing: {processing_s:.2f}s]"
    )


class _StepRetryError(Exception):
    """Retryable failure within a single predict() step attempt.

    Attributes:
        error_msg:        Fed back to the policy as the retry prompt.
        error_detail:     Logged; may differ from error_msg (e.g. raw exception).
        exhaust_detail:   Inserted into the final failure message on retry exhaustion.
        phase:            Which phase failed ("grounding", "extraction", "validation", "eval").
        allow_escalation: Whether to escalate after GROUNDING_ESCALATION_THRESHOLD attempts.
        raise_on_exhaust: If True, raise ValueError instead of returning a failure dict.
        include_timing:   Whether the failure output should include timing/token data.
    """

    __slots__ = (
        "error_msg",
        "error_detail",
        "exhaust_detail",
        "phase",
        "allow_escalation",
        "raise_on_exhaust",
        "include_timing",
    )

    def __init__(
        self,
        error_msg,
        *,
        error_detail=None,
        exhaust_detail=None,
        phase="",
        allow_escalation=False,
        raise_on_exhaust=False,
        include_timing=False,
    ):
        super().__init__(error_msg)
        self.error_msg = error_msg
        self.error_detail = error_detail or error_msg
        self.exhaust_detail = exhaust_detail or error_detail or error_msg
        self.phase = phase
        self.allow_escalation = allow_escalation
        self.raise_on_exhaust = raise_on_exhaust
        self.include_timing = include_timing


def _init_step_token_refs(self):
    """Reset per-step token counters and return mutable refs for LLMClient/Judge."""
    self._current_step_tokens = 0
    self._policy_tokens = 0
    self._grounding_tokens = 0
    self._select_tokens = 0
    self._deduplication_tokens = 0
    return {
        "current": {"value": 0},
        "policy": {"value": 0},
        "grounding": {"value": 0},
        "select": {"value": 0},
        "deduplication": {"value": 0},
    }


def _sync_token_refs(self, refs):
    """Mirror ref-dict values back onto self._*_tokens attributes."""
    self._current_step_tokens = refs["current"]["value"]
    self._policy_tokens = refs["policy"]["value"]
    self._grounding_tokens = refs["grounding"]["value"]
    self._deduplication_tokens = refs["deduplication"]["value"]
    self._select_tokens = refs["select"]["value"]


def _extract_attempt_action(self, codes: List[str]) -> Optional[str]:
    """Return the first extracted agent.*() call for logging/debug UI."""
    if not codes:
        return None
    return extract_first_agent_function("\n".join(codes))


def _apply_client_password(self, plan_code: str) -> str:
    """Substitute {CLIENT_PASSWORD} placeholders in grounded action code."""
    if "{CLIENT_PASSWORD}" not in plan_code:
        return plan_code
    password = self.client_password or ""
    password_escaped = password.replace("\\", "\\\\").replace('"', '\\"')
    return plan_code.replace("{CLIENT_PASSWORD}", password_escaped)


def _note_cell_values_truncation(self, plan_code):
    """History must show set_cell_values truncation, or the policy thinks every cell was set."""
    note = getattr(self.agent, "cell_values_truncation_note", None)
    return f"{plan_code}  # {note}" if note else plan_code


def _ground_validate_execute(
    self, policy_response, obs, refs, codes, judge_done_time, timings
):
    """Run grounding → plan extraction → validation → eval.

    On success, updates *timings* in-place and returns (plan_code, pyautogui_actions).
    On any retryable failure, raises _StepRetryError.
    """
    # GT-Rollout fast path: the winning candidate already had its action
    # grounded and successfully dispatched on the rollout VM during
    # _select_candidate. Reuse that pyautogui code verbatim instead of
    # re-calling the grounding model on the main VM. Re-grounding at
    # temperature=0 still diverges due to vLLM batching non-determinism
    # (different batch composition → different FP accumulation → argmax
    # flips on close coordinate tokens), which was causing STATE1
    # MISMATCH at the next step.
    cached_pg = getattr(self, "_selected_candidate_pyautogui", None)
    if cached_pg:
        self._selected_candidate_pyautogui = None  # consume
        plan_code = self._extract_attempt_action(codes)
        if plan_code is None:
            # Shouldn't happen — rollout already parsed & grounded this
            # candidate — but fall through to normal grounding to be safe.
            cached_pg = None
        else:
            plan_code = fix_quotes_in_function_string(plan_code)
            plan_code = self._apply_client_password(plan_code)
            pg_code = self._apply_client_password(cached_pg)
            timings["grounding_call_s"] = 0.0
            timings["judge_to_grounding_s"] = time.time() - judge_done_time
            timings["policy_to_judge_start_to_run_s"] = (
                (timings["policy_to_judge_s"] - timings["judge_call_s"])
                if timings.get("judge_call_s") is not None
                else None
            )
            timings["judge_to_grounding_start_to_run_s"] = timings[
                "judge_to_grounding_s"
            ]
            if logger:
                logger.info(
                    "GT-Rollout: reusing winning candidate's grounded pyautogui "
                    "code (skipping commit-dispatch grounding): %s",
                    pg_code.replace("\n", " ")[:200],
                )
            self._sync_token_refs(refs)
            self.agent.cell_values_truncation_note = None
            if plan_code.lstrip().startswith("agent.set_cell_values"):
                try:  # codegen only (no VM side effect); sets the truncation note
                    eval(plan_code, {"agent": self.agent})
                except Exception:
                    pass
            return _note_cell_values_truncation(self, plan_code), [pg_code]

    # Extract action before grounding so focused type can bypass the entire
    # grounding phase and avoid both the model request and stale coordinates.
    plan_code = self._extract_attempt_action(codes)
    if plan_code is None:
        raise _StepRetryError(
            "Failed to extract agent function from codes. "
            "Your response must contain a valid agent.xxx() call "
            "(e.g. agent.click(...), agent.type(...), agent.done(), etc.).",
            phase="extraction",
        )
    plan_code = fix_quotes_in_function_string(plan_code)
    plan_code = self._apply_client_password(plan_code)

    needs_grounding = action_requires_grounding(plan_code)
    preground_coords = getattr(self, "_preground_coords", None)
    self._preground_coords = None  # consume
    if needs_grounding and preground_coords is not None:
        if logger:
            logger.info("Reusing pre-grounded coordinates of the selected candidate")
        self.agent.coords1, self.agent.coords2 = preground_coords
        timings["grounding_call_s"] = getattr(self, "_preground_call_s", 0.0)
        timings["judge_to_grounding_s"] = time.time() - judge_done_time
        timings["judge_to_grounding_start_to_run_s"] = timings["judge_to_grounding_s"]
    elif needs_grounding:
        if logger:
            logger.info("Executing grounding")
        (
            grounding_ok,
            grounding_err_str,
            grounding_exc,
            grounding_call_s,
            grounding_done_time,
        ) = self._run_grounding(policy_response, obs, refs)
        if not grounding_ok:
            raise _StepRetryError(
                grounding_err_str,
                error_detail=str(grounding_exc),
                exhaust_detail=f"Grounding error: {grounding_exc}.",
                phase="grounding",
                allow_escalation=True,
                include_timing=True,
            )

        timings["grounding_call_s"] = grounding_call_s
        timings["judge_to_grounding_s"] = grounding_done_time - judge_done_time
        timings["judge_to_grounding_start_to_run_s"] = (
            timings["judge_to_grounding_s"] - grounding_call_s
        )
    else:
        self.agent.coords1 = None
        self.agent.coords2 = None
        timings["grounding_call_s"] = 0.0
        timings["judge_to_grounding_s"] = time.time() - judge_done_time
        timings["judge_to_grounding_start_to_run_s"] = timings[
            "judge_to_grounding_s"
        ]

    timings["policy_to_judge_start_to_run_s"] = (
        (timings["policy_to_judge_s"] - timings["judge_call_s"])
        if timings.get("judge_call_s") is not None
        else None
    )

    self._sync_token_refs(refs)

    # --- Validate grounded coords ---
    plan_ok, plan_err_msg, allow_escalation = self._validate_grounded_plan_code(
        plan_code
    )
    if not plan_ok:
        raise _StepRetryError(
            plan_err_msg,
            phase="validation",
            allow_escalation=allow_escalation,
            include_timing=True,
        )

    # --- Execute ---
    self.agent.cell_values_truncation_note = None
    try:
        pyautogui_actions = [eval(plan_code, {"agent": self.agent})]
    except Exception as e:
        raise _StepRetryError(
            str(e),
            phase="eval",
            raise_on_exhaust=True,
        ) from e
    return _note_cell_values_truncation(self, plan_code), pyautogui_actions


def _handle_retry_exhaustion(
    self,
    error,
    attempt_action,
    thought,
    obs,
    observation_caption,
    num_proposed_actions,
    proposed_actions,
    refs,
    explaining,
    timings,
    step_execution_attempt_actions,
    step_attempt,
):
    """Handle the case where all step retries are exhausted.

    For eval failures, raises ValueError (matching original behavior).
    All other failures now return a terminal FAIL payload after the retry
    budget is exhausted.
    """
    if error.raise_on_exhaust:
        raise ValueError(
            f"Failed to execute action code after {MAX_RETRIES_PER_STEP} "
            f"attempts. This may indicate coordinates were not set "
            f"correctly. Error: {error.error_detail}"
        ) from error.__cause__

    pred_str = f" Predicted action: {attempt_action}" if attempt_action else ""
    if error.include_timing and error.phase == "grounding_description":
        fail_msg = f"{error.exhaust_detail}{pred_str}"
    elif error.include_timing:
        fail_msg = (
            f"Failed to assign coordinates for action after "
            f"{MAX_RETRIES_PER_STEP} attempts. {error.exhaust_detail}{pred_str}"
        )
    else:
        fail_msg = error.error_msg
    if logger:
        logger.warning(fail_msg)

    fail_response = fail_msg
    self._finalize_step_state(thought, obs, observation_caption, [])

    kwargs = dict(
        response=fail_response,
        num_proposed_actions=num_proposed_actions,
        proposed_actions=proposed_actions,
    )
    if error.include_timing:
        kwargs.update(
            refs=refs,
            explaining=explaining,
            step_execution_attempt_actions=step_execution_attempt_actions,
            step_retries=step_attempt,
            include_select_decision=True,
            **timings,
        )
    return self._build_step_failure_output(**kwargs)


def _build_step_failure_output(
    self,
    *,
    response: str,
    num_proposed_actions: int,
    proposed_actions: List[Dict],
    refs: Optional[Dict] = None,
    explaining: Optional[str] = None,
    policy_to_judge_s: Optional[float] = None,
    policy_call_s: Optional[float] = None,
    judge_call_s: Optional[float] = None,
    policy_to_judge_start_to_run_s: Optional[float] = None,
    judge_to_grounding_s: Optional[float] = None,
    grounding_call_s: Optional[float] = None,
    judge_to_grounding_start_to_run_s: Optional[float] = None,
    vllm_unavailable_wait_s: Optional[float] = None,
    policy_vllm_unavailable_wait_s: Optional[float] = None,
    judge_vllm_unavailable_wait_s: Optional[float] = None,
    grounding_vllm_unavailable_wait_s: Optional[float] = None,
    policy_request_profiles: Optional[List[Dict]] = None,
    step_execution_attempt_actions: Optional[List[Optional[str]]] = None,
    step_retries: Optional[int] = None,
    include_select_decision: bool = False,
) -> Dict:
    """Build a consistent FAIL payload for retry exhaustion paths."""
    out = {
        "response": response,
        "actions": ["FAIL"],
        "num_proposed_actions": num_proposed_actions,
        "proposed_actions": proposed_actions,
    }
    if include_select_decision:
        out["select_decision"] = explaining or ""
        raw_judge_response = getattr(
            getattr(self, "judge", None), "last_raw_judge_response", ""
        )
        if raw_judge_response:
            out["raw_judge_response"] = raw_judge_response
    if refs is not None:
        out.update(
            {
                "total_tokens": refs["current"]["value"],
                "policy_tokens": refs["policy"]["value"],
                "grounding_tokens": refs["grounding"]["value"],
                "select_tokens": refs["select"]["value"],
                "deduplication_tokens": refs["deduplication"]["value"],
            }
        )
    wait_keys = {
        "vllm_unavailable_wait_s",
        "policy_vllm_unavailable_wait_s",
        "judge_vllm_unavailable_wait_s",
        "grounding_vllm_unavailable_wait_s",
    }
    for key, value in [
        ("policy_to_judge_s", policy_to_judge_s),
        ("policy_call_s", policy_call_s),
        ("judge_call_s", judge_call_s),
        ("policy_to_judge_start_to_run_s", policy_to_judge_start_to_run_s),
        ("judge_to_grounding_s", judge_to_grounding_s),
        ("grounding_call_s", grounding_call_s),
        ("judge_to_grounding_start_to_run_s", judge_to_grounding_start_to_run_s),
        ("vllm_unavailable_wait_s", vllm_unavailable_wait_s),
        ("policy_vllm_unavailable_wait_s", policy_vllm_unavailable_wait_s),
        ("judge_vllm_unavailable_wait_s", judge_vllm_unavailable_wait_s),
        ("grounding_vllm_unavailable_wait_s", grounding_vllm_unavailable_wait_s),
        ("step_execution_attempt_actions", step_execution_attempt_actions),
        ("step_retries", step_retries),
    ]:
        if key in wait_keys:
            try:
                wait_s = float(value or 0.0)
            except (TypeError, ValueError):
                continue
            if wait_s > 0.0:
                out[key] = wait_s
        elif value is not None:
            out[key] = value
    if policy_request_profiles:
        out["policy_request_profiles"] = policy_request_profiles
    return out


def _append_retry_message(
    self,
    messages,
    last_step_error,
    step_attempt,
    grounding_retry_action=None,
):
    """Append a policy-retry user message built from the last step error."""
    err = (
        last_step_error
        if isinstance(last_step_error, str)
        else str(last_step_error) or ""
    ).strip()
    if len(err) > 1200:
        err = err[:1200] + "...(truncated)"
    if grounding_retry_action:
        retry_text = f"""
GROUNDING DESCRIPTION RETRY

The judge already selected this best action:
{grounding_retry_action}

Grounding failed:
{err}

Return exactly ONE candidate. Keep the same agent method, interaction intent,
and all non-description arguments unchanged. Re-examine the screenshot and
replace grounding description arguments such as instruction or
element_description with a NEW, materially different element description that
the grounding model can locate. Use an accurate visible label, color, location,
container, or nearby visual cue. Every retry must use another new description;
do not merely paraphrase or repeat failed wording. Do not
reconsider the plan, choose another action, call done/fail, or propose
alternatives. Use the required response format.
""".strip()
    elif self.vannila:
        retry_template = filter_answer_prompt(
            RETRY_PROMPT,
            allow_answer=getattr(self, "allow_answer", False),
        )
        retry_text = retry_template.format(
            error_messages=err,
            current_step=self.current_step,
            max_steps=self.max_steps,
        )
    else:
        retry_template = (
            SINGLE_CALL_K_RETRY_PROMPT_ADAPTIVE
            if getattr(self, "adaptive_policy", False)
            else SINGLE_CALL_K_RETRY_PROMPT
        )
        retry_template = filter_answer_prompt(
            retry_template,
            allow_answer=getattr(self, "allow_answer", False),
        )
        retry_text = retry_template.format(
            K=str(self.num_needed_proposed_actions),
            DELIMITER=self._policy_candidate_delim,
            error_messages=err or "No specific errors reported",
        )
    messages.append(
        {
            "role": "user",
            "content": [{"type": "text", "text": retry_text or ""}],
        }
    )
    if logger:
        err_preview = (
            last_step_error[:200]
            if isinstance(last_step_error, str)
            else str(last_step_error)[:200]
        )
        logger.info(
            f"Step execution retry {step_attempt}/{MAX_RETRIES_PER_STEP} after error: {err_preview}"
        )


def _invoke_policy(self, messages, step_attempt, refs, num_candidates=None):
    """Run policy (with payload logging + jitter) for one attempt."""
    if logger:
        logger.info("Executing planning")
    request_start_time = time.time()

    try:
        payload_size_bytes = len(json.dumps(messages).encode("utf-8"))
        payload_size_mb = payload_size_bytes / (1024 * 1024)
        num_images = sum(
            1
            for msg in messages
            if isinstance(msg.get("content"), list)
            and any(item.get("type") == "image_url" for item in msg.get("content", []))
        )
        if logger:
            elapsed = time.time() - request_start_time
            logger.info(
                f"Policy request (1 vLLM call): {len(messages)} messages (e.g. system+user), {num_images} images, ~{payload_size_mb:.2f}MB payload ({elapsed:.2f}s)"
            )
    except Exception as e:
        if logger:
            logger.warning(f"Could not calculate payload size: {e}")

    # Per-step jitter: spread workers so they don't all hit policy at once.
    if getattr(self, "policy_jitter_seconds", 0) > 0:
        nw = getattr(self, "policy_num_workers", None)
        wi = getattr(self, "policy_worker_index", None)
        if nw is not None and wi is not None and nw > 1:
            slot = self.policy_jitter_seconds / nw
            base = wi * slot
            jitter = base + random.uniform(0, slot)
        else:
            jitter = random.uniform(0, self.policy_jitter_seconds)
        if logger:
            logger.info(f"Policy jitter: sleeping {jitter:.2f}s")
        time.sleep(jitter)

    policy_call_start = time.time()
    remaining_retries = MAX_RETRIES_PER_STEP - step_attempt
    requested_candidates = (
        self.num_needed_proposed_actions
        if num_candidates is None
        else max(1, int(num_candidates))
    )
    if self.policy_single_call_k:
        (
            valid_responses,
            single_call_k_retry_actions,
            policy_retries_used,
        ) = self.policy.generate_responses_single_call_k(
            messages,
            requested_candidates,
            current_step=self.current_step,
            current_step_tokens_ref=refs["current"],
            policy_tokens_ref=refs["policy"],
            max_retries=remaining_retries,
            final_step=getattr(self, "final_step_terminal_only", True)
            and self.current_step >= self.max_steps,
        )
    else:
        valid_responses, single_call_k_retry_actions, policy_retries_used = (
            self.policy.generate_responses(
                messages,
                requested_candidates,
                current_step=self.current_step,
                current_step_tokens_ref=refs["current"],
                policy_tokens_ref=refs["policy"],
                max_retries=remaining_retries,
            )
        )

    policy_call_s = time.time() - policy_call_start
    snapshot_profiles = getattr(
        getattr(self, "llm_client", None), "snapshot_policy_request_profiles", None
    )
    if callable(snapshot_profiles):
        self._last_policy_request_profiles = snapshot_profiles()
    request_duration = time.time() - request_start_time
    if logger:
        logger.info(
            _format_policy_request_completion(
                request_duration,
                policy_call_start - request_start_time,
                self.policy,
            )
        )
    return (
        valid_responses,
        single_call_k_retry_actions,
        policy_retries_used,
        policy_call_s,
    )


def _build_proposed_actions(self, valid_responses):
    """Parse each policy response into proposed action records and log them."""
    actions = [
        self.response_parser.parse_code_from_policy_response(response)
        for response in valid_responses
    ]
    proposed_actions = []
    for i, action_list in enumerate(actions):
        raw_action = (
            "\n".join(action_list) if action_list and len(action_list) > 0 else ""
        )
        # Extract only the agent.*() call for display — strip any
        # JSON metadata the model may have emitted in the code block.
        action_str = extract_first_agent_function(raw_action) or raw_action
        proposed_actions.append({"action": action_str})
    if self.add_fail_done:
        valid_responses, proposed_actions = self._ensure_fail_done_among_proposals(
            valid_responses, proposed_actions
        )
    if logger:
        lines = ["Proposed actions (%d):" % len(proposed_actions)]
        for i, item in enumerate(proposed_actions):
            action = item.get("action", "")
            lines.append("  [%d] Action: %s" % (i, action))
        logger.info("\n".join(lines))
    return valid_responses, proposed_actions


def _build_judge_history_entries(self):
    """Build per-step history for multi-candidate judge selection.

    Most recent max_image_history_length steps include screenshot+thought+action;
    older steps include observation caption+action only.
    """
    history_entries = []
    obs_start_idx = max(0, len(self.thoughts) - self.max_image_history_length)
    for i, (a, t, o) in enumerate(
        zip(self.actions, self.thoughts, self.observation_captions)
    ):
        if isinstance(a, list) and len(a) > 0:
            first_elem = a[0]
            if isinstance(first_elem, list) and len(first_elem) > 0:
                action_str = (
                    first_elem[0]
                    if isinstance(first_elem[0], str)
                    else str(first_elem[0])
                )
            else:
                action_str = (
                    str(first_elem) if isinstance(first_elem, str) else str(first_elem)
                )
        else:
            action_str = str(a)
        is_recent = i >= obs_start_idx
        if is_recent:
            history_entries.append(
                {
                    "recent": True,
                    "screenshot": self.observations[i]["screenshot"],
                    "observation": o,
                    "thought": t,
                    "action": action_str,
                }
            )
        else:
            history_entries.append(
                {
                    "recent": False,
                    "observation": o,
                    "action": action_str,
                }
            )
    return history_entries


_DONE_CHECK_SEGMENT_RE = re.compile(
    r"DONE_CHECK\s*:\s*(.*?)(?=\bCANDIDATE_CHECKS\b|$)",
    re.IGNORECASE | re.DOTALL,
)
_DONE_CHECK_NOT_MET_RE = re.compile(
    r"=\s*NOT[-_\s]+MET\b", re.IGNORECASE
)
_DONE_ACTION_RE = re.compile(r"^\s*agent\.done\s*\(")


def is_done_action(action: Optional[str]) -> bool:
    """Return whether an extracted action calls agent.done with any arguments."""
    return bool(action and _DONE_ACTION_RE.match(action))


def _normalize_attempt_action(action: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (action or "").strip())


def repeated_step_retry_action_error(
    prior_attempt_actions: List[Optional[str]],
    attempt_action: Optional[str],
) -> Optional[str]:
    """Return an error when a step retry repeats an earlier selected action.

    Prompt-only retry instructions are easy for the policy to ignore when the
    screenshot is unchanged and sampling is near deterministic. This helper is
    the mechanical backstop: after a failed attempt, the next selected action
    must be a different action string before we spend another grounding call.
    """
    normalized = _normalize_attempt_action(attempt_action)
    if not normalized:
        return None
    prior = {
        _normalize_attempt_action(action)
        for action in prior_attempt_actions
        if _normalize_attempt_action(action)
    }
    if normalized not in prior:
        return None
    return (
        "The retry repeated the same selected action from an earlier failed "
        f"attempt: {normalized}. Choose a different target description, "
        "different method, or a terminal fail/done action instead of retrying "
        "the same action string."
    )


_GROUNDING_DESCRIPTION_ARGUMENTS = {
    "instruction",
    "element_description",
    "starting_description",
    "ending_description",
    "starting_phrase",
    "ending_phrase",
}


def _grounding_action_parts(action: Optional[str]):
    """Return canonical action skeleton and grounding-description values."""
    if not action:
        return None, None
    try:
        expression = ast.parse(action.strip(), mode="eval")
    except (SyntaxError, ValueError):
        return None, None
    call = expression.body
    if not (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "agent"
    ):
        return None, None
    call.keywords.sort(key=lambda keyword: keyword.arg or "")
    descriptions = tuple(
        (keyword.arg, ast.dump(keyword.value, include_attributes=False))
        for keyword in call.keywords
        if keyword.arg in _GROUNDING_DESCRIPTION_ARGUMENTS
    )
    for keyword in call.keywords:
        if keyword.arg in _GROUNDING_DESCRIPTION_ARGUMENTS:
            keyword.value = ast.Constant(value="<GROUNDING_DESCRIPTION>")
    return ast.dump(expression, include_attributes=False), descriptions


def grounding_retry_action_error(
    selected_action: Optional[str],
    candidate_action: Optional[str],
    prior_attempt_actions: Optional[List[Optional[str]]] = None,
) -> Optional[str]:
    """Reject grounding retries that change action instead of its description."""
    selected = _normalize_attempt_action(selected_action)
    candidate = _normalize_attempt_action(candidate_action)
    if not candidate:
        return "Grounding retry did not contain an agent action."
    if candidate == selected:
        return (
            "Grounding retry repeated the exact selected action. Supply a new, "
            "materially different element description while keeping the same action."
        )
    prior = {
        _normalize_attempt_action(action)
        for action in (prior_attempt_actions or [])
        if _normalize_attempt_action(action)
    }
    if candidate in prior:
        return (
            "Grounding retry repeated a previously failed element description. "
            "Supply another new, materially different description while keeping "
            "the same action."
        )
    selected_skeleton, selected_descriptions = _grounding_action_parts(selected_action)
    candidate_skeleton, candidate_descriptions = _grounding_action_parts(
        candidate_action
    )
    if selected_skeleton is None or candidate_skeleton != selected_skeleton:
        return (
            "Grounding retry changed the judge-selected action. Keep the same "
            "agent method, interaction intent, and non-description arguments; "
            "change only grounding description arguments."
        )
    if candidate_descriptions == selected_descriptions:
        return (
            "Grounding retry kept the same element description. Supply a new, "
            "materially different description while keeping the same action."
        )
    prior_descriptions = {
        descriptions
        for action in (prior_attempt_actions or [])
        for _skeleton, descriptions in [_grounding_action_parts(action)]
        if descriptions is not None
    }
    if candidate_descriptions in prior_descriptions:
        return (
            "Grounding retry repeated a previously failed element description. "
            "Supply another new, materially different description while keeping "
            "the same action."
        )
    return None


def parse_done_check_failure(explaining: Optional[str]) -> Optional[str]:
    """Return the DONE_CHECK segment if it reports an explicit NOT-MET condition.

    The judge prompt (EVIDENCE_FIRST_VERIFICATION_RULES DONE paragraph) requires a
    'DONE_CHECK: <condition> = MET | NOT-MET; ...' line whenever it
    evaluates an agent.done() candidate. Ranking alone only redirects to an
    alternative candidate when one exists; with a single done() candidate
    (or when the model doesn't comply with the ranking rule) there's nothing
    to redirect to, so this is used to enforce the check as a hard gate.
    Returns None if no DONE_CHECK line is present or all conditions passed.
    """
    if not explaining:
        return None
    match = _DONE_CHECK_SEGMENT_RE.search(explaining)
    if not match:
        return None
    segment = match.group(1).strip()
    if _DONE_CHECK_NOT_MET_RE.search(segment):
        return segment
    return None


def _run_candidate_selection(
    self,
    instruction,
    obs,
    valid_responses,
    proposed_actions,
    num_proposed_actions,
    refs,
    policy_response_done_time,
):
    """Pick the final policy response via judge.

    Runs the judge only when policy-judge mode produced multiple candidates.
    A sole candidate has no ranking decision to make and follows the direct
    response path.
    """
    if logger:
        logger.info("Executing selection")
    preground_coords = None
    if getattr(self, "preground_candidates", False):
        preground = _preground_candidates(
            self, obs, valid_responses, proposed_actions, refs
        )
        if preground["eligible"] is None:
            # Every candidate failed grounding: predict() regenerates with
            # this feedback instead of ending the task.
            self._preground_coords = None
            return None, preground["feedback"], 0.0, 0.0, time.time()
        # In place: predict() snapshots these lists for the step metadata,
        # so judge indices must line up with what it saves.
        valid_responses[:] = [valid_responses[i] for i in preground["eligible"]]
        proposed_actions[:] = [proposed_actions[i] for i in preground["eligible"]]
        num_proposed_actions = len(proposed_actions)
        preground_coords = [preground["coords"].get(i) for i in preground["eligible"]]
        # Judge timings start after pre-grounding (reported as grounding_call_s).
        policy_response_done_time = time.time()
    should_run_judge = num_proposed_actions > 1 and not getattr(self, "vannila", False)
    if should_run_judge:
        history_entries = self._build_judge_history_entries()
        selected_idx, explaining, judge_call_s = self._select_candidate(
            instruction,
            obs,
            valid_responses,
            proposed_actions,
            history_entries,
            current_step_tokens_ref=refs["current"],
            select_tokens_ref=refs["select"],
            policy_tokens_ref=refs["policy"],
            grounding_tokens_ref=refs["grounding"],
            policy_response_done_time=policy_response_done_time,
        )
        judge_done_time = policy_response_done_time + judge_call_s
        policy_to_judge_s = judge_call_s
        if not (0 <= selected_idx < len(valid_responses)):
            if logger:
                logger.warning(
                    "Judge returned invalid index %d (have %d candidates) — falling back to index 0",
                    selected_idx,
                    len(valid_responses),
                )
            selected_idx = 0
        policy_response = valid_responses[selected_idx]
    else:
        selected_idx = 0
        policy_response, explaining = (
            valid_responses[0] if valid_responses else "",
            "",
        )
        policy_to_judge_s = 0.0
        judge_call_s = 0.0
        judge_done_time = time.time()
    if preground_coords is not None:
        # The commit reuses these coordinates instead of grounding again.
        self._preground_coords = preground_coords[selected_idx]
    return (
        policy_response,
        explaining,
        policy_to_judge_s,
        judge_call_s,
        judge_done_time,
    )


def _run_grounding(self, policy_response, obs, refs):
    """Run the grounding model. Returns (ok, err_str, exc, call_s, done_time).

    On success: (True, None, None, call_s, done_time).
    On failure: (False, transformed_err_str, original_exception, None, None).
    The transformed err_str is what gets fed back to the policy as the retry message;
    the original exception is what appears in logs and the final fail message.
    """
    if GTA1_SERVICE_URL is None and logger:
        logger.warning("GTA1_SERVICE_URL not set - grounding model may not work")
    if GTA1_MODEL_NAME is None and logger:
        logger.warning("GTA1_MODEL_NAME not set - grounding model may not work")
    request_vllm = self.llm_client.create_grounding_request_fn(
        current_step_tokens_ref=refs["current"],
        grounding_tokens_ref=refs["grounding"],
    )
    grounding_start = time.time()
    try:
        self.agent.assign_coordinates(policy_response, obs, request_vllm)
    except Exception as e:
        return False, _grounding_feedback(str(e)), e, None, None
    grounding_done_time = time.time()
    grounding_call_s = grounding_done_time - grounding_start
    return True, None, None, grounding_call_s, grounding_done_time


def _grounding_feedback(err_str):
    """Turn a grounding exception into retry feedback for the policy."""
    # When the error is about a missing description argument for
    # grounding, prepend an actionable hint so the policy model
    # understands *what* to change instead of reproducing the same
    # action verbatim.
    if "requires a description argument for grounding" in err_str:
        return GROUNDING_MISSING_DESCRIPTION_ERROR.format(original_error=err_str)
    if "Element not found:" in err_str or "not visible on the current screen" in err_str:
        return GROUNDING_ELEMENT_NOT_FOUND_ERROR.format(original_error=err_str)
    return err_str


def _preground_candidates(self, obs, valid_responses, proposed_actions, refs):
    """Ground every candidate before the judge, like GT-rollout does.

    Returns {"eligible": indices that grounded (or need no grounding), or None
    when none did; "coords": {index: (coords1, coords2)}; "feedback": retry
    message listing each grounding failure}.
    """
    from concurrent.futures import ThreadPoolExecutor

    def _ground(i):
        request_vllm = self.llm_client.create_grounding_request_fn(
            current_step_tokens_ref=refs["current"],
            grounding_tokens_ref=refs["grounding"],
        )
        try:
            coords = self.agent.compute_coordinates(valid_responses[i], obs, request_vllm)
        except Exception as e:
            return i, None, e
        # Apply the commit-time check now, so a candidate that would fail it
        # cannot win the judge.
        ok, err_msg, _ = _validate_grounded_plan_code(
            SimpleNamespace(agent=SimpleNamespace(coords1=coords[0], coords2=coords[1])),
            proposed_actions[i].get("action", ""),
        )
        return (i, coords, None) if ok else (i, None, RuntimeError(err_msg))

    to_ground = [
        i
        for i, item in enumerate(proposed_actions)
        if action_requires_grounding(item.get("action", ""))
    ]
    started = time.time()
    results = []
    if to_ground:
        with ThreadPoolExecutor(max_workers=len(to_ground)) as pool:
            results = list(pool.map(_ground, to_ground))
    self._preground_call_s = time.time() - started
    self._sync_token_refs(refs)

    coords = {i: c for i, c, err in results if err is None}
    failures = [(i, err) for i, _c, err in results if err is not None]
    eligible = [i for i in range(len(proposed_actions)) if i not in dict(failures)]
    if failures and getattr(self, "add_fail_done", False) and all(
        proposed_actions[i].get("action", "").replace(" ", "") in ("agent.fail()", "agent.done()")
        for i in eligible
    ):
        # Only the synthetic --add_fail_done options survived; picking one
        # would end the task on a grounding miss.
        eligible = []
    for i, err in failures:
        if logger:
            logger.warning(
                "Pre-grounding dropped candidate %d %s: %s",
                i,
                proposed_actions[i].get("action", "")[:160],
                err,
            )
    # The retry prompt truncates at 1200 chars: list each candidate's short
    # error first, then each distinct guidance text once.
    guidance = dict.fromkeys(
        _grounding_feedback(str(err)).replace(str(err), "see above")
        for _i, err in failures
        if _grounding_feedback(str(err)) != str(err)
    )
    feedback = "\n".join(
        ["Every proposed action failed grounding, so none was executed:"]
        + [
            f"- {proposed_actions[i].get('action', '')[:160]}: {str(err)[:200]}"
            for i, err in failures
        ]
        + list(guidance)
    )
    return {"eligible": eligible or None, "coords": coords, "feedback": feedback}


def _validate_grounded_plan_code(self, plan_code):
    """Check grounded coords are present for the action type.

    Returns (ok, err_msg, allow_escalation). allow_escalation mirrors the
    original predict loop: click/type/scroll no-coords failures can be
    escalated to GROUNDING_IMPOSSIBLE_ESCALATION after a few attempts;
    drag_and_drop failures do not escalate.
    """
    stripped = plan_code.strip()
    requires_single_coordinate = stripped.startswith(
        ("agent.click(", "agent.hover(", "agent.scroll(")
    ) or (stripped.startswith("agent.type(") and action_requires_grounding(stripped))
    if requires_single_coordinate and self.agent.coords1 is None:
        err_msg = GROUNDING_NO_COORDS_ERROR.format(
            action_preview=plan_code.strip()[:200]
        )
        return False, err_msg, True
    if "agent.drag_and_drop(" in plan_code and (
        self.agent.coords1 is None or self.agent.coords2 is None
    ):
        return (
            False,
            "Policy produced a drag_and_drop action but grounding did not set both coordinates.",
            False,
        )
    return True, None, False


def _finalize_step_state(self, thought, obs, observation_caption, action_entry):
    """Append a single step's state to the agent history and advance current_step."""
    self.thoughts.append(thought)
    self.observations.append(obs)
    self.actions.append(action_entry)
    self.observation_captions.append(observation_caption)
    self.current_step += 1


def _build_step_success_output(
    self,
    *,
    policy_response,
    valid_responses,
    pyautogui_actions,
    num_proposed_actions,
    proposed_actions,
    explaining,
    policy_to_judge_s,
    policy_call_s,
    judge_call_s,
    policy_to_judge_start_to_run_s,
    judge_to_grounding_s,
    grounding_call_s,
    judge_to_grounding_start_to_run_s,
    step_retries,
    single_call_k_retry_actions,
    step_execution_attempt_actions,
    vllm_unavailable_wait_s=0.0,
    policy_vllm_unavailable_wait_s=0.0,
    judge_vllm_unavailable_wait_s=0.0,
    grounding_vllm_unavailable_wait_s=0.0,
    policy_request_profiles=None,
):
    """Build the return dict for a successful step, attaching optional debug fields."""
    out = {
        "response": policy_response,
        "policy_responses": list(valid_responses) if valid_responses else [],
        "actions": pyautogui_actions,
        "num_proposed_actions": num_proposed_actions,
        "proposed_actions": proposed_actions,
        "select_decision": explaining,
        "total_tokens": self._current_step_tokens,
        "policy_tokens": self._policy_tokens,
        "grounding_tokens": self._grounding_tokens,
        "select_tokens": self._select_tokens,
        "deduplication_tokens": self._deduplication_tokens,
        "policy_to_judge_s": policy_to_judge_s,
        "policy_call_s": policy_call_s,
        "judge_call_s": judge_call_s,
        "policy_to_judge_start_to_run_s": policy_to_judge_start_to_run_s,
        "judge_to_grounding_s": judge_to_grounding_s,
        "grounding_call_s": grounding_call_s,
        "judge_to_grounding_start_to_run_s": judge_to_grounding_start_to_run_s,
        "step_retries": step_retries,
    }
    raw_policy_responses = getattr(self.policy, "last_raw_policy_responses", None)
    if raw_policy_responses:
        out["raw_policy_responses"] = list(raw_policy_responses)
    if policy_request_profiles:
        out["policy_request_profiles"] = policy_request_profiles
    raw_judge_response = getattr(
        getattr(self, "judge", None), "last_raw_judge_response", ""
    )
    if raw_judge_response:
        out["raw_judge_response"] = raw_judge_response
    for key, value in [
        ("vllm_unavailable_wait_s", vllm_unavailable_wait_s),
        ("policy_vllm_unavailable_wait_s", policy_vllm_unavailable_wait_s),
        ("judge_vllm_unavailable_wait_s", judge_vllm_unavailable_wait_s),
        ("grounding_vllm_unavailable_wait_s", grounding_vllm_unavailable_wait_s),
    ]:
        try:
            wait_s = float(value or 0.0)
        except (TypeError, ValueError):
            continue
        if wait_s > 0.0:
            out[key] = wait_s
    # Single-call-K: record per-attempt candidate action previews for monitor debugging.
    if single_call_k_retry_actions is not None:
        out["single_call_k_retry_actions"] = single_call_k_retry_actions
    # Step execution retries (e.g. grounding error): show each attempt's predicted action.
    out["step_execution_attempt_actions"] = step_execution_attempt_actions
    # R-WoM: include rollout text per candidate for monitor (click proposed action → show rollout)
    rwom_rollouts = getattr(self, "_rwom_rollouts_last", None)
    if rwom_rollouts is not None:
        out["rwom_rollouts"] = rwom_rollouts
        delattr(self, "_rwom_rollouts_last")
    # GT-Rollout: include saved rollout screenshot paths per candidate
    gt_rollouts = getattr(self, "_gt_rollouts_last", None)
    if gt_rollouts is not None:
        out["gt_rollouts"] = gt_rollouts
        delattr(self, "_gt_rollouts_last")
    gt_rollouts_state0 = getattr(self, "_gt_rollouts_state0_last", None)
    if gt_rollouts_state0 is not None:
        out["gt_rollouts_state0"] = gt_rollouts_state0
        delattr(self, "_gt_rollouts_state0_last")
    gt_rollouts_grounding_failed = getattr(
        self, "_gt_rollouts_grounding_failed_last", None
    )
    if gt_rollouts_grounding_failed is not None:
        out["gt_rollouts_grounding_failed"] = gt_rollouts_grounding_failed
        delattr(self, "_gt_rollouts_grounding_failed_last")
    # GT-Rollout: per-candidate grounded pyautogui code (list per horizon step)
    gt_rollouts_grounded = getattr(self, "_gt_rollouts_grounded_last", None)
    if gt_rollouts_grounded is not None:
        out["gt_rollouts_grounded"] = gt_rollouts_grounded
        delattr(self, "_gt_rollouts_grounded_last")
    gt_rollouts_actions = getattr(self, "_gt_rollouts_actions_last", None)
    if gt_rollouts_actions is not None:
        out["gt_rollouts_actions"] = gt_rollouts_actions
        delattr(self, "_gt_rollouts_actions_last")
    gt_rollouts_thoughts = getattr(self, "_gt_rollouts_thoughts_last", None)
    if gt_rollouts_thoughts is not None:
        out["gt_rollouts_thoughts"] = gt_rollouts_thoughts
        delattr(self, "_gt_rollouts_thoughts_last")
    gt_horizon_raw_responses = getattr(self, "_gt_horizon_raw_responses_last", None)
    if gt_horizon_raw_responses is not None:
        out["gt_horizon_raw_responses"] = gt_horizon_raw_responses
        delattr(self, "_gt_horizon_raw_responses_last")
    return out
