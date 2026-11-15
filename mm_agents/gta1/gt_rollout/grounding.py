"""Candidate grounding helpers for serial and parallel GT-rollout."""

from __future__ import annotations

import logging
import inspect
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.utils.parsing_utils import action_requires_grounding

logger = logging.getLogger("desktopenv.agent")

GROUNDING_FNS = (
    "agent.click(",
    "agent.hover(",
    "agent.scroll(",
    "agent.drag_and_drop(",
    "agent.highlight_text_span(",
)


def _needs_grounding(action_code: str) -> bool:
    return action_requires_grounding(action_code)


def _reset_aci_coordinates(agent) -> None:
    """Prevent coordinates from a prior candidate leaking into focused type."""
    aci = getattr(agent, "agent", None)
    if aci is None:
        return
    if hasattr(aci, "coords1"):
        aci.coords1 = None
    if hasattr(aci, "coords2"):
        aci.coords2 = None


def _assign_aci_coordinates(agent, coords: Optional[Tuple]) -> None:
    """Assign a computed coordinate pair to the agent's ACI object."""
    aci = getattr(agent, "agent", None)
    coords1, coords2 = coords or (None, None)
    if aci is not None:
        if hasattr(aci, "coords1"):
            aci.coords1 = coords1
        if hasattr(aci, "coords2"):
            aci.coords2 = coords2


def _eval_grounded_action(
    agent,
    action_code: str,
    coords: Optional[Tuple] = None,
):
    """Assign optional coordinates and evaluate an ACI action locally."""
    if coords is not None:
        _assign_aci_coordinates(agent, coords)
    return eval(action_code, {"agent": agent.agent})


def _is_terminal_or_passthrough(action_code: str) -> bool:
    return (
        not action_code
        or action_code.strip() in ("WAIT", "FAIL", "DONE")
        or "agent.done(" in action_code
        or "agent.fail(" in action_code
        or "agent.answer(" in action_code
    )


def _parallel_dispatch_action(action_code: str, source_action: str) -> Dict:
    dispatch = {"action": action_code}
    if "agent.open(" in (source_action or ""):
        dispatch["is_app_launch"] = True
    return dispatch


def _add_candidate_timing(agent, idx: int, values: Dict) -> None:
    timings = getattr(agent, "_rollout_candidate_timings", None)
    if not isinstance(timings, list):
        return
    while len(timings) <= idx:
        timings.append(None)
    existing = timings[idx]
    if not isinstance(existing, dict):
        existing = {}
        timings[idx] = existing
    for key, value in values.items():
        if isinstance(value, bool):
            existing[key] = value
        elif isinstance(value, (int, float)):
            existing[key] = float(existing.get(key, 0.0) or 0.0) + float(value)
        elif value and not existing.get(key):
            existing[key] = value


def _create_grounding_request_fn(
    agent,
    *,
    current_step_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
):
    factory = agent.llm_client.create_grounding_request_fn
    accepts_grounding_ref = False
    try:
        params = inspect.signature(factory).parameters
        accepts_grounding_ref = "grounding_tokens_ref" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_grounding_ref = True
    if accepts_grounding_ref:
        return factory(
            current_step_tokens_ref=current_step_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )
    return factory(current_step_tokens_ref=current_step_tokens_ref)


def ground_candidate(
    agent,
    valid_response: str,
    obs: Dict,
    current_step_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
) -> bool:
    """Ground a candidate action so agent.type/click/etc. resolves to coords."""
    try:
        request_vllm = _create_grounding_request_fn(
            agent,
            current_step_tokens_ref=current_step_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )
        agent.agent.assign_coordinates(valid_response, obs, request_vllm)
        return True
    except Exception as e:
        logger.warning("GT-Rollout: grounding failed for candidate: %s", e)
        return False


def pre_ground_candidates(
    agent,
    proposed_actions: List[Dict],
    valid_responses: Optional[List[str]],
    obs: Optional[Dict],
    current_step_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
) -> None:
    """Ground all K candidates in parallel and inject ``pre_grounded`` strings."""
    n = len(proposed_actions)
    if not n:
        return

    def _classify(j: int):
        pa = proposed_actions[j]
        action_code = pa.get("action", "")
        if pa.get("pre_grounded"):
            return ("pre_grounded", None)
        if _is_terminal_or_passthrough(action_code):
            return ("passthrough", action_code)
        if not _needs_grounding(action_code):
            return ("eval_only", action_code)
        vr = (
            valid_responses[j] if valid_responses and j < len(valid_responses) else None
        )
        if vr is None or obs is None:
            return ("skip", action_code)
        return ("llm_ground", (action_code, vr))

    classifications = [_classify(j) for j in range(n)]

    coords_results: Dict[int, tuple] = {}
    coords_errors: Dict[int, Exception] = {}

    def _compute_for(j: int):
        _, (_, vr) = classifications[j]
        request_vllm = _create_grounding_request_fn(
            agent,
            current_step_tokens_ref=current_step_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )
        started = time.time()
        try:
            return (
                True,
                agent.agent.compute_coordinates(vr, obs, request_vllm),
                (time.time() - started),
            )
        except Exception as exc:
            return False, exc, time.time() - started

    ground_indices = [j for j, c in enumerate(classifications) if c[0] == "llm_ground"]
    if ground_indices:
        with ThreadPoolExecutor(max_workers=len(ground_indices)) as ex:
            futures = {ex.submit(_compute_for, j): j for j in ground_indices}
            for fut in futures:
                j = futures[fut]
                ok, payload, elapsed = fut.result()
                _add_candidate_timing(
                    agent, j, {"grounding_s": elapsed, "skipped": False}
                )
                if ok:
                    coords_results[j] = payload
                else:
                    coords_errors[j] = payload

    for j, (kind, payload) in enumerate(classifications):
        if kind in ("pre_grounded", "passthrough", "skip"):
            continue

        if kind == "llm_ground":
            if j in coords_errors:
                logger.warning(
                    "GT-Rollout: pre-grounding candidate %d failed: %s",
                    j,
                    coords_errors[j],
                )
                continue
            c1, c2 = coords_results[j]
            agent.agent.coords1 = c1
            agent.agent.coords2 = c2
            action_code = payload[0]
        else:
            _reset_aci_coordinates(agent)
            action_code = payload

        try:
            evaluated = eval(action_code, {"agent": agent.agent})
        except Exception as e:
            logger.warning(
                "GT-Rollout: pre-grounding eval failed for candidate %d: %s (%s)",
                j,
                action_code[:120],
                e,
            )
            continue

        if (
            isinstance(evaluated, str)
            and evaluated.strip()
            and evaluated.strip() not in ("WAIT", "FAIL", "DONE")
            and not evaluated.startswith("CALL_HUMAN:")
            and "pyautogui" in evaluated
        ):
            proposed_actions[j]["pre_grounded"] = evaluated
            logger.info(
                "GT-Rollout: pre-grounded candidate %d: %s",
                j,
                evaluated[:80],
            )


def prepare_parallel_grounded_actions(
    agent,
    proposed_actions: List[Dict],
    valid_responses: Optional[List[str]],
    obs: Optional[Dict],
    current_step_tokens_ref: Optional[Dict] = None,
    grounding_tokens_ref: Optional[Dict] = None,
) -> List[Dict]:
    """Ground/eval candidates for ``ParallelRolloutManager.rollout``.

    Returns VM-dispatchable action dicts and preserves the side effects the
    old inline block had on ``agent._candidate_grounding_failed`` and
    ``agent._gt_grounded_actions_last``.
    """
    n_candidates = len(proposed_actions)

    def _classify(j: int):
        action_dict = proposed_actions[j]
        action_code = action_dict.get("action", "")
        pg = action_dict.get("pre_grounded")
        if pg:
            return ("pre_grounded", (action_code, pg))
        if _is_terminal_or_passthrough(action_code):
            return ("passthrough", action_code)
        if not _needs_grounding(action_code):
            return ("ground", action_code)
        vr = (
            valid_responses[j] if valid_responses and j < len(valid_responses) else None
        )
        if vr is None or obs is None:
            return ("skip", action_code)
        return ("llm_ground", (action_code, vr))

    classifications = [_classify(j) for j in range(n_candidates)]

    coords_results: Dict[int, Tuple] = {}
    coords_errors: Dict[int, Exception] = {}

    def _compute_for(j: int):
        _, (_, vr) = classifications[j]
        request_vllm = _create_grounding_request_fn(
            agent,
            current_step_tokens_ref=current_step_tokens_ref,
            grounding_tokens_ref=grounding_tokens_ref,
        )
        started = time.time()
        try:
            return (
                True,
                agent.agent.compute_coordinates(vr, obs, request_vllm),
                (time.time() - started),
            )
        except Exception as exc:
            return False, exc, time.time() - started

    ground_indices = [j for j, c in enumerate(classifications) if c[0] == "llm_ground"]
    if ground_indices:
        with ThreadPoolExecutor(max_workers=len(ground_indices)) as ex:
            futures = {ex.submit(_compute_for, j): j for j in ground_indices}
            for fut in futures:
                j = futures[fut]
                ok, payload, elapsed = fut.result()
                _add_candidate_timing(
                    agent, j, {"grounding_s": elapsed, "skipped": False}
                )
                if ok:
                    coords_results[j] = payload
                else:
                    coords_errors[j] = payload

    grounded_actions: List[Dict] = []
    for j, (kind, payload) in enumerate(classifications):
        if kind == "pre_grounded":
            _action_code_pg, pg_code = payload
            logger.info(
                "GT-Rollout: parallel candidate %d using pre-grounded action", j
            )
            grounded_actions.append(_parallel_dispatch_action(pg_code, _action_code_pg))
            agent._gt_grounded_actions_last[j] = [pg_code]
            continue
        if kind == "passthrough":
            grounded_actions.append(_parallel_dispatch_action(payload, payload))
            agent._gt_grounded_actions_last[j] = [payload]
            continue
        if kind == "skip":
            logger.warning(
                "GT-Rollout: parallel candidate %d has no valid_response/obs; "
                "dispatching empty action",
                j,
            )
            agent._candidate_grounding_failed[j] = True
            grounded_actions.append({"action": ""})
            agent._gt_grounded_actions_last[j] = [payload]
            continue
        if kind == "llm_ground":
            if j in coords_errors:
                logger.warning(
                    "GT-Rollout: parallel candidate %d grounding failed: %s",
                    j,
                    coords_errors[j],
                )
                agent._candidate_grounding_failed[j] = True
                grounded_actions.append({"action": ""})
                agent._gt_grounded_actions_last[j] = [payload[0]]
                continue
            c1, c2 = coords_results[j]
            agent.agent.coords1 = c1
            agent.agent.coords2 = c2
            action_code = payload[0]
        else:
            _reset_aci_coordinates(agent)
            action_code = payload

        eval_started = time.time()
        try:
            evaluated = eval(action_code, {"agent": agent.agent})
        except Exception as e:
            _add_candidate_timing(
                agent,
                j,
                {"eval_s": time.time() - eval_started, "skipped": False},
            )
            logger.warning(
                "GT-Rollout: parallel candidate %d eval failed: %s (%s)",
                j,
                action_code[:120],
                e,
            )
            agent._candidate_grounding_failed[j] = True
            grounded_actions.append({"action": ""})
            agent._gt_grounded_actions_last[j] = [action_code]
            continue
        _add_candidate_timing(
            agent,
            j,
            {"eval_s": time.time() - eval_started, "skipped": False},
        )

        if (
            isinstance(evaluated, str)
            and evaluated.strip()
            and not (
                evaluated.strip() in ("WAIT", "FAIL", "DONE")
                or evaluated.startswith("CALL_HUMAN:")
            )
        ):
            grounded_actions.append(_parallel_dispatch_action(evaluated, action_code))
            agent._gt_grounded_actions_last[j] = [evaluated]
        else:
            agent._candidate_grounding_failed[j] = True
            grounded_actions.append({"action": ""})
            agent._gt_grounded_actions_last[j] = [action_code]

    return grounded_actions
