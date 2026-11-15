"""
WebDreamer agent (Gu et al., 2024; github.com/OSU-NLP-Group/WebDreamer).
Reuses GTA1 policy and execution; replaces judge selection with WebDreamer's
pointwise simulation scoring: per candidate, NUM_OF_SIM world-model
imaginations of up to H predicted states each (paper's planning horizon H: upstream
``multiple_step_change_prediction`` with k = H - 1), each scored by the
value function with --webdreamer_value_samples samples (default N_VALUE_SAMPLES); pick the argmax mean score.
Prompts live in mm_agents/gta1/webdreamer/ (desktop overlay of the submodule).
"""

import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

from openai import APIConnectionError, APITimeoutError

from mm_agents.gta1.gta1_agent import GTA1Agent
from mm_agents.gta1.webdreamer.simulation_scoring import evaluate_simulation_inner
from mm_agents.gta1.webdreamer.world_model import DesktopWorldModel

logger = logging.getLogger("desktopenv.agent")

# Upstream evaluate_simulation defaults (num_of_sim=3, n=10).
NUM_OF_SIM = 3
N_VALUE_SAMPLES = 10
DEFAULT_HORIZON = 1  # paper's main setting
NUM_WORKERS = 15  # upstream evaluate_simulation num_workers
SIM_CONNECT_ATTEMPTS = 5  # per simulation, on refused/reset connections


def _is_context_overflow(exc: Exception) -> bool:
    err = str(exc)
    return "maximum context length" in err or "context_length_exceeded" in err


class GTA1AgentWebDreamer(GTA1Agent):
    def __init__(
        self,
        horizon: Optional[int] = None,
        value_samples: Optional[int] = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.horizon = int(horizon if horizon is not None else DEFAULT_HORIZON)
        if self.horizon < 1:
            raise ValueError(f"WebDreamer horizon must be >= 1, got {self.horizon}")
        self.value_samples = int(
            value_samples if value_samples is not None else N_VALUE_SAMPLES
        )
        if self.value_samples < 1:
            raise ValueError(
                f"WebDreamer value samples must be >= 1, got {self.value_samples}"
            )

    def _select_candidate(
        self,
        instruction: str,
        obs: Dict,
        valid_responses: List[str],
        proposed_actions: List[Dict],
        history_entries: List[Dict],
        *,
        current_step_tokens_ref: Optional[Dict] = None,
        select_tokens_ref: Optional[Dict] = None,
        **_,
    ) -> Tuple[int, str, float]:
        if not valid_responses or not proposed_actions:
            return (0, "", 0.0)
        t0 = time.time()
        client = self.vllm_judge_client or self.vllm_policy_client
        model = self.judge_model if self.vllm_judge_client else self.policy_model
        parts, _ = self.message_builder.build_current_screenshot_content_parts(obs)
        screenshot = next(
            (p["image_url"]["url"] for p in parts if p.get("type") == "image_url"),
            None,
        )
        if screenshot is None:  # --debug_no_images
            return (0, "WebDreamer: no screenshot; using first candidate.", 0.0)
        # Value function sees the policy+judge judge's history context
        # (judge.py): recent steps with screenshots, older as text, then the
        # current screenshot. Upstream passes the trajectory's screenshots.
        history_parts, _ = self._build_history_content(
            instruction, {"screenshot": obs["screenshot"]}
        )
        # World model gets the R-WoM rollout's text-only step history.
        wm_history_parts, _ = self.message_builder.build_step_history_parts(
            self.thoughts, self.actions
        )
        n_candidates = len(proposed_actions)

        def simulate(j: int, sim_idx: int):
            # Log prompts for the first simulation only; the rest repeat it.
            log_fn = self._log_prompts_if_debug if sim_idx == 0 else None
            world_model = DesktopWorldModel(client, model, log_fn, wm_history_parts)
            imagination = world_model.multiple_step_change_prediction(
                screenshot,
                None,
                instruction,
                proposed_actions[j].get("action", ""),
                k=self.horizon - 1,
            )
            score, value_tokens, samples = evaluate_simulation_inner(
                client,
                model,
                history_parts,
                imagination,
                instruction,
                n=self.value_samples,
                log_prompts_fn=log_fn,
            )
            value_text = f"Value samples: {[s for s, _ in samples]}"
            if sim_idx == 0:  # full responses for the logged simulation only
                value_text += "".join(
                    f"\n--- value sample {i} ---\n{t}"
                    for i, (_, t) in enumerate(samples)
                )
            return j, imagination, score, value_text, world_model.tokens + value_tokens

        def simulate_retrying(j: int, sim_idx: int):
            # A run's first steps open ~100 envs x 9 simulations at once
            # through one ssh tunnel; its accept queue overflows and connections
            # fail for a minute or two. Retry those with jittered backoff
            # instead of failing the task. A timeout is final: the server got
            # the request and was too slow.
            for attempt in range(SIM_CONNECT_ATTEMPTS):
                try:
                    return simulate(j, sim_idx)
                except APIConnectionError as e:
                    if (
                        isinstance(e, APITimeoutError)
                        or attempt == SIM_CONNECT_ATTEMPTS - 1
                    ):
                        raise
                    time.sleep(random.uniform(5, 15) * (attempt + 1))

        scores: List[List[float]] = [[] for _ in range(n_candidates)]
        simulations = [""] * n_candidates
        tokens = 0
        jobs = [(j, s) for j in range(n_candidates) for s in range(NUM_OF_SIM)]
        with ThreadPoolExecutor(max_workers=min(len(jobs), NUM_WORKERS)) as executor:
            futures = {
                executor.submit(simulate_retrying, j, s): (j, s) for j, s in jobs
            }
            for future in as_completed(futures):
                try:
                    j, imagination, score, value_text, tok = future.result()
                except Exception as e:
                    if _is_context_overflow(e):
                        raise
                    # Upstream single_action_simulation drops a failed simulation.
                    logger.warning(
                        "WebDreamer simulation %s failed: %s", futures[future], e
                    )
                    continue
                scores[j].append(score)
                tokens += tok
                simulations[j] += (
                    f"Simulation for action {proposed_actions[j].get('action', '')}:\n"
                    f"{imagination}\nScore: {score}\n{value_text}\n\n"
                )

        n_ok = sum(len(s) for s in scores)
        if n_ok == 0:
            raise RuntimeError(
                f"WebDreamer: all {len(jobs)} simulations failed; see warnings above."
            )
        avg = [sum(s) / len(s) if s else 0.0 for s in scores]
        selected_idx = max(range(n_candidates), key=lambda j: avg[j])
        explanation = (
            f"WebDreamer scores {[round(a, 3) for a in avg]} "
            f"({n_ok}/{len(jobs)} sims ok, {self.value_samples} value samples each, "
            f"H={self.horizon}); "
            f"chosen candidate {selected_idx}."
        )
        logger.info(explanation)
        # Shown per proposed action in the monitor (same field as R-WoM rollouts).
        self._rwom_rollouts_last = [
            f"Average score: {avg[j]:.3f}\n\n{simulations[j]}"
            for j in range(n_candidates)
        ]
        for ref in (current_step_tokens_ref, select_tokens_ref):
            if ref is not None:
                ref["value"] = ref.get("value", 0) + tokens
        return (selected_idx, explanation, time.time() - t0)
