"""Task list loading, task info lookups, and tutorial path resolution."""

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from typing import Optional

from state import (
    TASK_CONFIG_PATH,
    EXAMPLES_BASE_PATH,
    RESULTS_BASE_PATH,
    _PROJECT_ROOT,
    benchmark_base,
    TUTORIAL_BASE_PATH,
    RUN_TASK_LIST_CACHE,
    RUN_TASK_LIST_CACHE_TTL,
    TASK_STATUS_CACHE,
)
from task_helpers import (
    DEFAULT_TASK_CONFIG_BASE,
    find_task_domain,
    resolve_task_config,
    task_config_bases,
)

TASK_CONFIG_BASE = (
    os.path.dirname(EXAMPLES_BASE_PATH)
    if os.getenv("EXAMPLES_BASE_PATH")
    else DEFAULT_TASK_CONFIG_BASE
)
SCIENCEBOARD_TASKS_PATH = os.path.join(_PROJECT_ROOT, "ScienceBoard", "tasks", "VM")


def ensure_cache_initialized(action_space, observation_type, model_name):
    """Ensure cache is initialized for the given configuration"""
    results_path = os.path.join(
        benchmark_base(RESULTS_BASE_PATH), action_space, observation_type, model_name
    )
    if results_path not in TASK_STATUS_CACHE:
        TASK_STATUS_CACHE[results_path] = {}
    return results_path


@cache
def load_task_list():
    # TASK_CONFIG_PATH can be overridden via env; fall back gracefully if it points
    # to a missing/private file so the monitor UI doesn't crash.
    candidate_paths = [TASK_CONFIG_PATH]
    try:
        from state import _PROJECT_ROOT

        candidate_paths.append(
            os.path.join(_PROJECT_ROOT, "evaluation_examples", "test.json")
        )
    except Exception:
        pass

    for path in candidate_paths:
        if not path:
            continue
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            continue

    # Last-resort: derive task list by scanning examples dir.
    task_list: dict[str, list[str]] = {}
    try:
        for base in task_config_bases(TASK_CONFIG_BASE):
            examples = os.path.join(base, "examples")
            if not os.path.isdir(examples):
                continue
            for task_type in sorted(os.listdir(examples)):
                type_dir = os.path.join(examples, task_type)
                if not os.path.isdir(type_dir):
                    continue
                ids = task_list.setdefault(task_type, [])
                for name in sorted(os.listdir(type_dir)):
                    task_id = os.path.splitext(name)[0]
                    if name.endswith(".json") and task_id not in ids:
                        ids.append(task_id)
                if not ids:
                    del task_list[task_type]
    except Exception:
        pass
    return task_list


@cache
def _get_googledrive_task_ids():
    """Return set of (domain, task_id) tuples that reference Google Drive."""
    import glob

    gd = set()
    seen = set()
    for base in task_config_bases(TASK_CONFIG_BASE):
        for f in glob.glob(os.path.join(base, "examples", "*", "*.json")):
            key = os.path.relpath(f, os.path.join(base, "examples"))
            if key in seen:
                continue
            seen.add(key)
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    if "googledrive" in fh.read().lower():
                        domain = os.path.basename(os.path.dirname(f))
                        tid = os.path.splitext(os.path.basename(f))[0]
                        gd.add((domain, tid))
            except Exception:
                pass
    return gd


def _filter_googledrive(task_list):
    """Remove Google Drive tasks from a task list dict."""
    gd = _get_googledrive_task_ids()
    if not gd:
        return task_list
    filtered = {}
    for domain, ids in task_list.items():
        clean = [tid for tid in ids if (domain, tid) not in gd]
        if clean:
            filtered[domain] = clean
    return filtered


@cache
def _get_excluded_task_ids():
    """Return set of task IDs from excluded_tasks.txt next to the examples dir."""
    excluded_path = os.path.join(EXAMPLES_BASE_PATH, "..", "excluded_tasks.txt")
    excluded: set[str] = set()
    if not os.path.isfile(excluded_path):
        return frozenset()
    try:
        with open(excluded_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    excluded.add(line)
    except Exception:
        pass
    return frozenset(excluded)


def _filter_excluded_tasks(task_list):
    """Remove tasks listed in excluded_tasks.txt from a task list dict."""
    excluded = _get_excluded_task_ids()
    if not excluded:
        return task_list
    filtered = {}
    for domain, ids in task_list.items():
        clean = [tid for tid in ids if tid not in excluded]
        if clean:
            filtered[domain] = clean
    return filtered


@cache
def get_task_info(task_type, task_id):
    task_file = resolve_task_config(task_type, task_id, TASK_CONFIG_BASE)
    if not os.path.isfile(task_file):
        task_file = os.path.join(SCIENCEBOARD_TASKS_PATH, task_type, f"{task_id}.json")
    if os.path.exists(task_file):
        with open(task_file, "r") as f:
            return json.load(f)
    return None


def task_max_steps(task_type, task_id, default, model_args=None):
    """Step budget the worker used: ScienceBoard tasks carry their own "steps"
    (gta1.sb_dataset.sb_max_steps); everything else uses the run's --max_steps."""
    dataset = str((model_args or {}).get("dataset") or "").strip().lower()
    if dataset.replace("_", "").replace("-", "") != "scienceboard":
        return default
    if (model_args or {}).get("sb_flat_max_steps"):
        return default
    steps = (get_task_info(task_type, task_id) or {}).get("steps")
    return steps if isinstance(steps, int) and steps > 0 else default


def get_task_info_from_results(task_type, task_id, results_path):
    """Read saved instructions when this checkout lacks the task definition."""
    if any(part in ("", ".", "..") or "/" in part for part in (task_type, task_id)):
        return None
    path = os.path.join(results_path, task_type, task_id, "traj.jsonl")
    try:
        with open(path, encoding="utf-8") as handle:
            header = json.loads(handle.readline())
    except (OSError, ValueError):
        return None
    if not isinstance(header, dict) or not isinstance(header.get("instruction"), str):
        return None
    return {"id": task_id, "instruction": header["instruction"]}


def get_task_infos_for_list(task_list: dict) -> dict[tuple[str, str], Optional[dict]]:
    """Load task info for a task list with bounded parallelism."""
    tasks: list[tuple[str, str]] = []
    for task_type, task_ids in (task_list or {}).items():
        if not isinstance(task_ids, list):
            continue
        tasks.extend((task_type, task_id) for task_id in task_ids)
    if not tasks:
        return {}

    def _load(key: tuple[str, str]):
        return key, get_task_info(*key)

    max_workers = min(8, len(tasks))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return dict(pool.map(_load, tasks))


def _normalize_instruction(s: str) -> str:
    """Normalize instruction for matching task to tutorial (strip, collapse whitespace)."""
    if not s:
        return ""
    return " ".join((s or "").split())


# Cache: task_type -> list of (normalized_instruction, path_to_article_markdown)
_tutorial_instruction_index: dict = {}


def get_tutorial_path_for_task(task_type: str, task_id: str):
    """
    Return absolute path to the tutorial article_markdown.md for this task, or None.
    First checks for a folder named task_id (e.g. OSTutorial/human/chrome/<task_id>/).
    Otherwise matches by task instruction to meta.json instruction in OSTutorial/human/<task_type>/*/.
    """
    # Fast path: folder named exactly task_id
    task_id_dir = os.path.join(TUTORIAL_BASE_PATH, task_type, task_id)
    md_in_task_id = os.path.join(task_id_dir, "article_markdown.md")
    if os.path.isfile(md_in_task_id):
        return md_in_task_id

    task_info = get_task_info(task_type, task_id)
    if not task_info:
        return None
    instruction = (task_info.get("instruction") or "").strip()
    if not instruction:
        return None
    norm = _normalize_instruction(instruction)
    if not norm:
        return None

    if task_type not in _tutorial_instruction_index:
        index = []
        tutorial_type_dir = os.path.join(TUTORIAL_BASE_PATH, task_type)
        if os.path.isdir(tutorial_type_dir):
            for name in os.listdir(tutorial_type_dir):
                meta_path = os.path.join(tutorial_type_dir, name, "meta.json")
                md_path = os.path.join(tutorial_type_dir, name, "article_markdown.md")
                if os.path.isfile(meta_path) and os.path.isfile(md_path):
                    try:
                        with open(meta_path, "r", encoding="utf-8") as f:
                            meta = json.load(f)
                        instr = (meta.get("instruction") or "").strip()
                        if instr:
                            index.append((_normalize_instruction(instr), md_path))
                    except Exception:
                        pass
        _tutorial_instruction_index[task_type] = index

    for cand_norm, md_path in _tutorial_instruction_index.get(task_type, []):
        if cand_norm == norm:
            return md_path
    return None


def get_tutorial_dir_for_task(task_type: str, task_id: str):
    """Return the tutorial directory (containing article_markdown.md and images/) or None."""
    md_path = get_tutorial_path_for_task(task_type, task_id)
    if not md_path or not os.path.isfile(md_path):
        return None
    return os.path.dirname(md_path)


def _project_root():
    """Project root for resolving relative paths (e.g. test_all_meta_path from args.json)."""
    return os.path.dirname(RESULTS_BASE_PATH)


def get_task_list_for_run(results_path: str, no_googledrive: bool = True):
    """
    Return task list for the given run.
    When no_googledrive=True (default), Google Drive tasks are excluded.
    """
    # Avoid circular import: get_currently_running_tasks is in run_utils
    from run_utils import get_currently_running_tasks

    cache_key = None
    if results_path and os.path.isdir(results_path):
        cache_key = (results_path, bool(no_googledrive))
        cached = RUN_TASK_LIST_CACHE.get(cache_key)
        if cached:
            cached_task_list, cached_at = cached
            if time.time() - cached_at < RUN_TASK_LIST_CACHE_TTL:
                return cached_task_list

    def _cache_and_return(task_list):
        if no_googledrive:
            task_list = _filter_googledrive(task_list)
        task_list = _filter_excluded_tasks(task_list)
        if cache_key is not None:
            RUN_TASK_LIST_CACHE[cache_key] = (task_list, time.time())
        return task_list

    def _merge_with_discovered_task_dirs(task_list):
        """Merge tasks found under results_path/<domain>/<task_id>/ into task_list."""
        if not results_path or not os.path.isdir(results_path):
            return task_list
        merged = {}
        for dom, ids in (task_list or {}).items():
            if isinstance(ids, list):
                merged[dom] = list(ids)
            else:
                merged[dom] = []
        for dom in os.listdir(results_path):
            dom_path = os.path.join(results_path, dom)
            if (
                not os.path.isdir(dom_path)
                or dom.startswith(".")
                or dom.startswith("worker_")
                or dom in {"recording.tmp", "tmp"}
            ):
                continue
            for tid in os.listdir(dom_path):
                task_path = os.path.join(dom_path, tid)
                if not os.path.isdir(task_path) or tid.startswith("."):
                    continue
                has_task_artifact = any(
                    os.path.exists(os.path.join(task_path, name))
                    for name in (
                        "traj.jsonl",
                        "result.txt",
                        "runtime.log",
                        "vnc_url.txt",
                        "setup_failure_recording.mp4",
                    )
                )
                if not has_task_artifact:
                    continue
                merged.setdefault(dom, [])
                if tid not in merged[dom]:
                    merged[dom].append(tid)
        return merged

    args_file = os.path.join(results_path, "args.json")
    if not os.path.isfile(args_file):
        return _cache_and_return(_merge_with_discovered_task_dirs(load_task_list()))
    try:
        with open(args_file, "r", encoding="utf-8") as f:
            args = json.load(f)
        # Non-OSWorld datasets don't share OSWorld's task config, so the
        # monitor doesn't list the entire OSWorld suite as "Not Started":
        # ScienceBoard reads its tasks dir below, others use discovered run dirs.
        dataset = (args.get("dataset") or "").strip()
        fallback_base = {} if dataset and dataset != "OSWorld" else load_task_list()
        raw_task_id = (args.get("task_id") or "").strip()
        if raw_task_id:
            single_domain = None
            single_id = None
            parts = raw_task_id.split("/", 1)
            if len(parts) == 2:
                single_domain, single_id = parts[0].strip(), parts[1].strip()
            else:
                single_id = parts[0].strip()
                for dom, tid in get_currently_running_tasks(results_path):
                    if tid == single_id:
                        single_domain = dom
                        break
                if not single_domain:
                    single_domain = find_task_domain(single_id, TASK_CONFIG_BASE)
            if single_domain and single_id:
                return _cache_and_return({single_domain: [single_id]})

        meta_path = args.get("test_all_meta_path")
        if not meta_path or not isinstance(meta_path, str):
            return _cache_and_return(_merge_with_discovered_task_dirs(fallback_base))
        meta_path = meta_path.strip()
        if not meta_path:
            return _cache_and_return(_merge_with_discovered_task_dirs(fallback_base))
        sb_tasks = meta_path if os.path.isabs(meta_path) else os.path.join(_PROJECT_ROOT, meta_path)
        if (
            dataset.lower() == "scienceboard"
            and not args.get("task_ids")
            and os.path.isdir(sb_tasks)
        ):
            # ScienceBoard's meta path is its tasks dir (relative to the repo,
            # not the results dir): its full task list, so a run shows
            # done/169, not done/done. A task_ids run keeps its
            # discovered tasks.
            from scripts.python.gta1.sb_dataset import build_sb_meta

            try:
                sb_meta = build_sb_meta(sb_tasks)
            except OSError:  # a listdir race or permissions
                sb_meta = {}
            domain = (args.get("domain") or "all").strip()
            if domain != "all":
                sb_meta = {d: ids for d, ids in sb_meta.items() if d == domain}
            return _cache_and_return(_merge_with_discovered_task_dirs(sb_meta))
        if not os.path.isabs(meta_path):
            meta_path = os.path.join(_project_root(), meta_path)
        if not os.path.isfile(meta_path):
            return _cache_and_return(_merge_with_discovered_task_dirs(fallback_base))
        with open(meta_path, "r", encoding="utf-8") as f:
            from_meta = json.load(f)

        if args.get("ai_tutorials_for_human_tutorial_tasks"):
            raw_task_ids = args.get("task_ids")
            if isinstance(raw_task_ids, str):
                raw_task_ids = [raw_task_ids]
            if isinstance(raw_task_ids, list) and raw_task_ids:
                selector_values = []
                for value in raw_task_ids:
                    if not isinstance(value, str) or not value.strip():
                        continue
                    value = value.strip()
                    if not os.path.isabs(value):
                        project_value = os.path.join(_project_root(), value)
                        if os.path.isfile(project_value):
                            value = project_value
                    selector_values.append(value)
                try:
                    from scripts.python.gta1.task_selection import (
                        load_task_id_specs,
                        resolve_task_id_specs,
                    )

                    task_specs = load_task_id_specs(selector_values)
                    selected_meta, _ = resolve_task_id_specs(
                        task_specs,
                        from_meta,
                        os.path.join(
                            _project_root(), "evaluation_examples", "examples"
                        ),
                        logging.getLogger(__name__),
                    )
                    selected_ids = {
                        domain: set(task_ids)
                        for domain, task_ids in selected_meta.items()
                    }
                    filtered_meta = {
                        domain: [
                            task_id
                            for task_id in task_ids
                            if task_id in selected_ids.get(domain, set())
                        ]
                        for domain, task_ids in from_meta.items()
                        if isinstance(task_ids, list)
                        and any(
                            task_id in selected_ids.get(domain, set())
                            for task_id in task_ids
                        )
                    }
                    if filtered_meta:
                        return _cache_and_return(filtered_meta)
                except Exception:
                    pass
        return _cache_and_return(_merge_with_discovered_task_dirs(from_meta))
    except Exception:
        return _cache_and_return(_merge_with_discovered_task_dirs(load_task_list()))
