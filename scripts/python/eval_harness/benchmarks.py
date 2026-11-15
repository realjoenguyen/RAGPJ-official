"""Benchmarks the GTA1 pipeline runs: OSWorld and ScienceBoard.

Each benchmark lists its tasks, loads one task as an OSWorld-style example dict
and makes its env. Scoring needs no hook here: ``env.evaluate()`` already runs
the benchmark's own evaluator (``ScienceBoardDesktopEnv`` overrides it).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Benchmark:
    name: str
    display_name: str
    default_result_dir: str
    default_task_manifest: str

    def list_tasks(self, manifest: str) -> dict[str, list[str]]:
        """``{domain: [task ids]}`` from a ``test_*.json`` split."""
        with open(manifest, "r", encoding="utf-8") as f:
            return json.load(f)

    def task_path(self, args: Any, domain: str, example_id: str) -> str:
        from task_helpers import resolve_task_config

        return resolve_task_config(domain, example_id, args.test_config_base_dir)

    def load_task(self, args: Any, domain: str, example_id: str) -> dict:
        with open(self.task_path(args, domain, example_id), "r", encoding="utf-8") as f:
            example = json.load(f)
        # Parent directory (e.g. "gimp", "multi_apps"), so later code knows the
        # task's app without parsing the path again.
        example["_app_category"] = domain
        return example

    def make_env(self, **env_kwargs: Any):
        from desktop_env.desktop_env import DesktopEnv

        return DesktopEnv(**env_kwargs)


class ScienceBoard(Benchmark):
    """Tasks are ``<manifest>/VM/<App>/<id>.json``; the manifest is the tasks dir."""

    def list_tasks(self, manifest: str) -> dict[str, list[str]]:
        from gta1.sb_dataset import build_sb_meta

        return build_sb_meta(manifest)

    def task_path(self, args: Any, domain: str, example_id: str) -> str:
        from gta1.sb_dataset import sb_task_config_path

        return sb_task_config_path(args.test_all_meta_path, domain, example_id)

    def load_task(self, args: Any, domain: str, example_id: str) -> dict:
        from gta1.sb_dataset import load_sb_example

        # ScienceBoard has its own task schema; this builds an OSWorld-style
        # example (instruction, empty config, _sb, _sb_path).
        return load_sb_example(args.test_all_meta_path, domain, example_id)

    def make_env(self, **env_kwargs: Any):
        from desktop_env.scienceboard import get_scienceboard_env_class

        # Different guest image and no web proxy; providers, ports and
        # snapshots are the same as OSWorld.
        return get_scienceboard_env_class()(**{**env_kwargs, "enable_proxy": False})


_BENCHMARKS: dict[str, Benchmark] = {
    "osworld": Benchmark(
        name="osworld",
        display_name="OSWorld",
        default_result_dir="./results/OSWorld",
        default_task_manifest="evaluation_examples/test_all.json",
    ),
    "scienceboard": ScienceBoard(
        name="scienceboard",
        display_name="ScienceBoard",
        default_result_dir="./results/ScienceBoard",
        default_task_manifest="ScienceBoard/tasks",
    ),
}


def normalize_benchmark_name(value: Any) -> str:
    normalized = (str(value) if value is not None else "").strip().lower()
    if normalized in ("science_board", "science-board"):
        return "scienceboard"
    return normalized or "osworld"


def get_benchmark(value: Any) -> Benchmark:
    name = normalize_benchmark_name(value)
    try:
        return _BENCHMARKS[name]
    except KeyError as exc:
        choices = ", ".join(sorted(_BENCHMARKS))
        raise ValueError(
            f"Unknown benchmark '{value}'. Expected one of: {choices}"
        ) from exc
