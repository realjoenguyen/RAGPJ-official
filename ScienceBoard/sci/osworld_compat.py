"""OSWorld-compatible run layout for ScienceBoard.

The OSWorld monitor can browse ScienceBoard runs by switching its results base
to ``results/ScienceBoard`` (the dataset selector). For that to work, a run must
live under the same directory layout OSWorld uses::

    results/ScienceBoard/<action_space>/<observation_type>/<model>/<run_id>/<domain>/<task_id>/

ScienceBoard's ``Log`` already writes each task into ``<logs_path>/<ident>`` where
``ident`` is ``<domain>/<task_id>``. So pointing ``logs_path`` at the run dir built
here is enough to land tasks in the right place; ``sci.base.Log`` emits the
per-task files (result.txt, traj.jsonl, step_*.png, final_state.png) in OSWorld
shape. This module just builds the run dir and writes the run-level args.json the
monitor reads for config discovery and max_steps.
"""

import os
import json
import socket

from datetime import datetime
from typing import Iterable, Optional

# results/ScienceBoard at the OSWorld project root (parent of the ScienceBoard
# dir), overridable for non-standard checkouts.
_SCIENCEBOARD_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_RESULTS_BASE = os.path.join(
    os.path.dirname(_SCIENCEBOARD_ROOT), "results", "ScienceBoard"
)

RUN_ID_PATTERN = "%Y_%m_%d@%H%M%S"


def results_base() -> str:
    return os.environ.get("SCIENCEBOARD_RESULTS_BASE", _DEFAULT_RESULTS_BASE)


def observation_segment(obs_types: Iterable[str]) -> str:
    """Map a ScienceBoard OBS set to an OSWorld observation_type directory name."""
    names = {str(obs).split(".")[-1] for obs in obs_types}
    if names == {"screenshot"}:
        return "screenshot"
    if names == {"a11y_tree"}:
        return "a11y_tree"
    if names == {"screenshot", "a11y_tree"}:
        return "screenshot_a11y_tree"
    if names == {"set_of_marks"}:
        return "som"
    if names == {"textual"}:
        return "textual"
    # deterministic fallback for any other combination
    return "_".join(sorted(names)) or "screenshot"


def new_run_id() -> str:
    host = socket.gethostname().split(".")[0] or "host"
    return f"{datetime.now().strftime(RUN_ID_PATTERN)}_{host}"


def osworld_logs_path(
    model_name: str,
    obs_types: Iterable[str],
    action_space: str = "pyautogui",
    run_id: Optional[str] = None,
    max_steps: Optional[int] = None,
    base: Optional[str] = None,
) -> str:
    """Build (and create) an OSWorld-compatible run dir, write args.json, return it.

    Pass the returned path as ``Tester(logs_path=...)``.
    """
    assert isinstance(model_name, str) and model_name
    observation_type = observation_segment(obs_types)
    run_id = run_id or new_run_id()
    base = base or results_base()

    run_dir = os.path.join(base, action_space, observation_type, model_name, run_id)
    os.makedirs(run_dir, exist_ok=True)

    args = {
        "dataset": "ScienceBoard",
        "action_space": action_space,
        "observation_type": observation_type,
        "model_name": model_name,
        "model": model_name,
        "run_id": run_id,
        "current_server": socket.gethostname().split(".")[0],
    }
    if max_steps is not None:
        args["max_steps"] = int(max_steps)
    try:
        with open(os.path.join(run_dir, "args.json"), "w", encoding="utf-8") as f:
            json.dump(args, f, ensure_ascii=False, indent=2)
    except Exception:
        ...

    return run_dir
