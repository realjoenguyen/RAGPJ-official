from __future__ import annotations

import time
from typing import Callable, Dict, List, Optional

from .post_task import _do_post_task
from .step_loop import _run_step_loop, _setup_task


def run_single_example(
    agent: "GTA1Agent",
    env,
    example,
    max_steps,
    instruction,
    args,
    example_result_dir,
    scores,
    defer_post_task: bool = False,
    on_post_task_done: Optional[Callable[[], None]] = None,
    on_post_task_start: Optional[Callable[[], None]] = None,
    judge_rag_context: Optional[str] = None,
    judge_rag_image_paths: Optional[List[str]] = None,
    judge_rag_parts: Optional[List[Dict]] = None,
    policy_rag_context: Optional[str] = None,
    policy_rag_image_paths: Optional[List[str]] = None,
    policy_rag_parts: Optional[List[Dict]] = None,
    close_env: bool = True,
):
    task_start_time = time.time()

    runtime_logger, obs, traj_path, setup_timing_s = _setup_task(
        agent,
        env,
        example,
        instruction,
        example_result_dir,
        args,
        judge_rag_context,
        judge_rag_image_paths,
        judge_rag_parts,
        policy_rag_context,
        policy_rag_image_paths,
        policy_rag_parts,
    )

    obs, done, _call_human_unresolved, step_idx = _run_step_loop(
        agent,
        env,
        example,
        instruction,
        args,
        example_result_dir,
        max_steps,
        traj_path,
        obs,
        task_start_time,
        setup_timing_s=setup_timing_s,
    )

    if callable(on_post_task_start):
        try:
            on_post_task_start()
        except Exception:
            pass

    _do_post_task(
        env=env,
        example=example,
        example_result_dir=example_result_dir,
        scores=scores,
        args=args,
        close_env=close_env,
        call_human_unresolved=_call_human_unresolved,
        runtime_logger=runtime_logger,
        defer_post_task=defer_post_task,
        on_post_task_done=on_post_task_done,
    )
