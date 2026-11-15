"""ScienceBoard dataset loading for the GTA1 worker pipeline.

OSWorld tasks are JSON example files under
``evaluation_examples/examples/<domain>/<id>.json`` selected via a
``test_all.json`` manifest. ScienceBoard tasks instead live under
``ScienceBoard/tasks/VM/<App>/<id>.json`` with their own schema. This module
adapts the ScienceBoard layout onto the ``(domain, example_id)`` + example-dict
contract the worker pipeline already uses, so the same selection / result /
monitor machinery keeps working unchanged:

  * ``domain``     = ScienceBoard app name (Celestia, ChimeraX, KAlgebra,
                     GrassGIS, TeXstudio, Lean) — the ``VM/<App>`` subdir.
  * ``example_id`` = task JSON stem (``A-01``, ``C-03``, ...).
  * ``example``    = a synthesized OSWorld-style dict carrying the instruction
                     plus an empty OSWorld ``config`` (the real ScienceBoard
                     ``initialize`` / ``evaluate`` run through
                     :class:`ScienceBoardDesktopEnv` via the sci adapter), plus
                     the raw ScienceBoard task under ``_sb`` and its path under
                     ``_sb_path``.

Only ``sort == "VM"`` single-app tasks are supported (the ones
``ScienceBoardDesktopEnv`` can drive); the ``Raw/`` and ``Dual/`` task trees are
skipped.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List

logger = logging.getLogger("desktopenv.gta1.sb_dataset")

SCIENCEBOARD = "scienceboard"
_VM_SUBDIR = "VM"


def normalize_dataset(value: Any) -> str:
    """Lower-case + collapse science_board / science-board spellings."""
    text = (str(value) if value is not None else "osworld").strip().lower()
    if text in ("science_board", "science-board", "scienceboard"):
        return SCIENCEBOARD
    return text or "osworld"


def is_scienceboard(args: Any) -> bool:
    return normalize_dataset(getattr(args, "dataset", "osworld")) == SCIENCEBOARD


def _vm_tasks_root(tasks_root: str) -> str:
    """Resolve ``ScienceBoard/tasks`` (or ``.../tasks/VM``) to the ``VM`` dir."""
    normalized = os.path.normpath(tasks_root)
    if os.path.basename(normalized) == _VM_SUBDIR:
        return normalized
    vm = os.path.join(normalized, _VM_SUBDIR)
    return vm if os.path.isdir(vm) else normalized


def build_sb_meta(tasks_root: str) -> Dict[str, List[str]]:
    """Walk ``VM/<App>/*.json`` into ``{App: [sorted task ids]}``."""
    vm_root = _vm_tasks_root(tasks_root)
    meta: Dict[str, List[str]] = {}
    if not os.path.isdir(vm_root):
        logger.warning("ScienceBoard VM tasks dir not found: %s", vm_root)
        return meta
    for app in sorted(os.listdir(vm_root)):
        app_dir = os.path.join(vm_root, app)
        if not os.path.isdir(app_dir) or app.startswith("."):
            continue
        ids = sorted(
            os.path.splitext(name)[0]
            for name in os.listdir(app_dir)
            if name.endswith(".json") and not name.startswith(".")
        )
        if ids:
            meta[app] = ids
    return meta


def sb_task_config_path(tasks_root: str, domain: str, example_id: str) -> str:
    vm_root = _vm_tasks_root(tasks_root)
    return os.path.join(vm_root, domain, f"{example_id}.json")


def load_sb_example(tasks_root: str, domain: str, example_id: str) -> Dict[str, Any]:
    """Synthesize an OSWorld-style example dict for a ScienceBoard VM task."""
    config_path = sb_task_config_path(tasks_root, domain, example_id)
    with open(config_path, "r", encoding="utf-8") as f:
        sb = json.load(f)

    instruction = (sb.get("instruction") or "").strip()
    # Append ScienceBoard's own per-app guidance so the GTA1 policy/judge get the
    # same domain warnings the native ScienceBoard agents receive. Best-effort:
    # importing the vendored sci package has global side effects, so a failure
    # here must not block task loading.
    context = ""
    try:
        from desktop_env.scienceboard import sb_app_context

        context = sb_app_context(sb)
    except Exception as exc:  # pragma: no cover - sci import is environment-specific
        logger.warning(
            "Could not build ScienceBoard app context for %s/%s: %s",
            domain,
            example_id,
            exc,
        )
    full_instruction = f"{instruction}\n\n{context}" if context else instruction

    example: Dict[str, Any] = {
        "id": example_id,
        "instruction": full_instruction,
        # OSWorld setup/eval are bypassed: ScienceBoardDesktopEnv runs the real
        # ScienceBoard initialize/evaluate through the sci adapter. Keep an empty
        # config so the base DesktopEnv.reset performs only the provider revert.
        "config": [],
        # Base DesktopEnv.reset requires an evaluator; ScienceBoardDesktopEnv.evaluate
        # scores through the sci task and never runs this one. Not "infeasible":
        # the monitor and OSWorld scoring treat that name specially. Running this
        # placeholder fails loudly (no such metric).
        "evaluator": {"func": "scienceboard"},
        "snapshot": "init_state",
        "_app_category": domain,
        "_sb": sb,
        "_sb_path": os.path.abspath(config_path),
    }
    steps = sb.get("steps")
    if isinstance(steps, int) and steps > 0:
        example["_sb_max_steps"] = steps
    return example


def sb_max_steps(example: Dict[str, Any], default: int) -> int:
    """Per-task ScienceBoard step budget (``steps`` in the task JSON), else default."""
    value = example.get("_sb_max_steps")
    return value if isinstance(value, int) and value > 0 else default
