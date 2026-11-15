"""Global state, caches, constants, and path configuration for the monitor."""

import os
import json
import sys
import time
from collections import OrderedDict

from dotenv import load_dotenv


class BoundedLRU(OrderedDict):
    """Dict-compatible bounded LRU cache.

    Drop-in replacement for the plain ``dict``s used by monitor caches —
    supports ``.get`` / ``.pop`` / ``.keys`` / item assignment, and evicts the
    oldest entry once ``maxsize`` is exceeded. Reads (via ``get``) also mark
    the key as recently used so hot runs don't get evicted by colder ones.
    """

    def __init__(self, maxsize: int):
        super().__init__()
        self._maxsize = max(1, int(maxsize))

    def __setitem__(self, key, value):
        if key in self:
            self.move_to_end(key)
        super().__setitem__(key, value)
        while len(self) > self._maxsize:
            self.popitem(last=False)

    def get(self, key, default=None):
        if key in self:
            self.move_to_end(key)
            return super().__getitem__(key)
        return default


# Load environment variables from .env file
load_dotenv()

try:
    # Running `python monitor/main.py` does not include repo root on sys.path by default.
    _REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)
except Exception:
    pass

try:
    from mm_agents.prompt_LLM_inspect_errors import (
        ROOT_CAUSE_CATEGORY_OPTIONS as _LLM_INSPECT_ROOT_CAUSE_CATEGORIES,
    )
except Exception:
    _LLM_INSPECT_ROOT_CAUSE_CATEGORIES = [
        "grounding error",
        "output / hallunicate wrong action",
        "hallunicate wrong observation",
        "does not follow the tutorial (if available)",
        "tutorial is not correct / not conditioned on the first observation",
        "evaluation script is not correct",
        "agent.done() at the last step but do not verify",
        "agent.fail() but still have time steps to try alternative",
        "other",
    ]

from diagnosis_utils import (
    LLM_FAILURE_ANALYSIS_JSON_FILENAME,
    LLM_FAILURE_ANALYSIS_MD_FILENAME,
    LLM_FAILURE_ANALYSIS_RAW_FILENAME,
    LLM_FAILURE_BUNDLE_JSON_FILENAME,
    LLM_FAILURE_BUNDLE_MD_FILENAME,
)

LLM_DIAGNOSIS_ALLOWED_FILENAMES = {
    LLM_FAILURE_ANALYSIS_JSON_FILENAME,
    LLM_FAILURE_ANALYSIS_MD_FILENAME,
    LLM_FAILURE_ANALYSIS_RAW_FILENAME,
    LLM_FAILURE_BUNDLE_JSON_FILENAME,
    LLM_FAILURE_BUNDLE_MD_FILENAME,
}

# ---------------------------------------------------------------------------
# Caches
# ---------------------------------------------------------------------------

# {task_type}_{task_id}: (status_dict, timestamp)
# For "Done" status, we need to verify it for a period to ensure it doesn't change to "Error"
TASK_STATUS_CACHE = {}
# Time in seconds to consider "Done" status as stable (default: 30s)
DONE_STABILITY_PERIOD = int(os.getenv("DONE_STABILITY_PERIOD", "30"))

# Cache for /api/tasks/ordered-list: {cache_key: (ordered_list, timestamp)}
ORDERED_LIST_CACHE = {}
ORDERED_LIST_CACHE_TTL = int(os.getenv("ORDERED_LIST_CACHE_TTL", "180"))

# Cache for get_task_list_for_run: {(results_path, no_googledrive): (task_list, timestamp)}
RUN_TASK_LIST_CACHE = {}
RUN_TASK_LIST_CACHE_TTL = int(os.getenv("RUN_TASK_LIST_CACHE_TTL", "180"))

# Cache for run completion counts: {config_key: {run_id: completed_count}}
RUN_COMPLETION_CACHE = {}

# Per-run high-water mark for ACTIVE-run completed counts, used to suppress
# transient backward dips caused by non-atomic Lustre stat sweeps (partial
# isfile failures undercount). Key: (config_key, cache_key) ->
# (high_completed, total_hint). Reset when total_hint changes (rerun) or when
# the run goes idle (force_refresh=False path clears the entry).
RUN_COMPLETION_HIGH_WATER = {}
RUN_COMPLETION_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "run_completion_cache.json"
)

# Cache for args.json reads: {args_file: (mtime_ns, size, parsed_json)}
MODEL_ARGS_CACHE = {}

# Cache for task detail data of completed/error tasks.
# Key: (results_path, task_type, task_id, action_space, observation_type, model_name, run_id)
# Value: (fingerprint, task_status) — fingerprint is re-computed on read and
# the cached value is discarded if it differs, so --resume / --force_rerun_task
# overwriting traj.jsonl / result.txt in place is picked up without a restart.
TASK_DETAIL_CACHE = {}


def task_detail_cache_fingerprint(result_dir: str) -> tuple:
    """Fingerprint that changes when task detail artifacts change."""

    def _stat_signature(path: str) -> tuple[int, int, int]:
        try:
            stat = os.stat(path)
            return stat.st_mtime_ns, stat.st_size, stat.st_ino
        except OSError:
            return -1, -1, -1

    return (
        _stat_signature(os.path.join(result_dir, "traj.jsonl")),
        _stat_signature(os.path.join(result_dir, "result.txt")),
        _stat_signature(os.path.join(result_dir, "evaluation_details.txt")),
        _stat_signature(os.path.join(result_dir, "evaluation_feedback.txt")),
        _stat_signature(os.path.join(result_dir, "recording.mp4")),
        _stat_signature(os.path.join(result_dir, "replay.mp4")),
        _stat_signature(os.path.join(result_dir, "recording_unavailable.txt")),
    )


# Short-lived caches for expensive run overview endpoints used by the homepage.
# Bounded LRU — keyed on (…, run_id, …); without a cap, clicking through many
# historical runs leaked memory until the slurm cgroup OOM-killed the monitor.
RUN_OVERVIEW_CACHE_MAXSIZE = int(os.getenv("RUN_OVERVIEW_CACHE_MAXSIZE", "32"))
RUN_BRIEF_CACHE = BoundedLRU(RUN_OVERVIEW_CACHE_MAXSIZE)
RUN_BRIEF_CACHE_ACTIVE_TTL = int(os.getenv("RUN_BRIEF_CACHE_ACTIVE_TTL", "15"))
RUN_BRIEF_CACHE_IDLE_TTL = int(os.getenv("RUN_BRIEF_CACHE_IDLE_TTL", "60"))
RUN_TIME_CACHE = BoundedLRU(RUN_OVERVIEW_CACHE_MAXSIZE)
RUN_TIME_CACHE_ACTIVE_TTL = int(os.getenv("RUN_TIME_CACHE_ACTIVE_TTL", "15"))
RUN_TIME_CACHE_IDLE_TTL = int(os.getenv("RUN_TIME_CACHE_IDLE_TTL", "60"))
RUN_TIME_AGGREGATE_CACHE = BoundedLRU(RUN_OVERVIEW_CACHE_MAXSIZE)
RUN_TIME_AGGREGATE_CACHE_ACTIVE_TTL = int(
    os.getenv("RUN_TIME_AGGREGATE_CACHE_ACTIVE_TTL", "15")
)
RUN_TIME_AGGREGATE_CACHE_IDLE_TTL = int(
    os.getenv("RUN_TIME_AGGREGATE_CACHE_IDLE_TTL", "60")
)

# Cache for get_currently_running_tasks: {results_path: (active_set, timestamp)}
CURRENTLY_RUNNING_CACHE = {}
CURRENTLY_RUNNING_CACHE_TTL = int(os.getenv("CURRENTLY_RUNNING_CACHE_TTL", "10"))

# Cache for per-task traj summaries (completed tasks only, immutable so no TTL).
TRAJ_SUMMARY_CACHE = {}

# ---------------------------------------------------------------------------
# Path configuration
# ---------------------------------------------------------------------------

MONITOR_IN_DOCKER = os.getenv("MONITOR_IN_DOCKER", "false").lower() == "true"

if MONITOR_IN_DOCKER:
    TASK_CONFIG_PATH = "/config/test.json"
    EXAMPLES_BASE_PATH = "/app/evaluation_examples/examples"
    RESULTS_BASE_PATH = "/results"
    TRASH_BASE_PATH = "/app/trash"
    _PROJECT_ROOT = "/app"
else:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
    PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
    _PROJECT_ROOT = PROJECT_ROOT

    def _resolve_path(env_var, default_rel):
        """Read an env var path; resolve relative paths against PROJECT_ROOT."""
        val = os.getenv(env_var, os.path.join(PROJECT_ROOT, default_rel))
        if not os.path.isabs(val):
            val = os.path.join(PROJECT_ROOT, val)
        return val

    TASK_CONFIG_PATH = _resolve_path(
        "TASK_CONFIG_PATH", "evaluation_examples/test.json"
    )
    EXAMPLES_BASE_PATH = _resolve_path(
        "EXAMPLES_BASE_PATH", "evaluation_examples/examples"
    )
    RESULTS_BASE_PATH = _resolve_path("RESULTS_BASE_PATH", "results")
    TRASH_BASE_PATH = _resolve_path("TRASH_BASE_PATH", "trash")

TUTORIAL_BASE_PATH = os.getenv(
    "TUTORIAL_BASE_PATH", os.path.join(_PROJECT_ROOT, "OSTutorial", "human")
)
GLOBAL_TASK_FIX_STATUS_DIR = os.getenv(
    "GLOBAL_TASK_FIX_STATUS_DIR", os.path.join(_PROJECT_ROOT, "OSTutorial", "fix_status")
)
TUTORIAL_EDITOR_BASE_URL = os.getenv(
    "TUTORIAL_EDITOR_BASE_URL", "http://localhost:8082"
).rstrip("/")

MAX_STEPS = int(os.getenv("MAX_STEPS", "150"))


# ---------------------------------------------------------------------------
# Benchmarks
#
# Results are namespaced by benchmark under RESULTS_BASE_PATH:
#     <RESULTS_BASE_PATH>/<benchmark>/<action_space>/<obs>/<model>/<run>/...
# The monitor scans one benchmark at a time, selected via the ?dataset= query
# param (set by the selector in the sidebar; the name stays for old links).
# Default: OSWorld.
# ---------------------------------------------------------------------------

BENCHMARKS = ["OSWorld", "ScienceBoard"]
DEFAULT_BENCHMARK = os.getenv("DEFAULT_BENCHMARK", "OSWorld")


def active_benchmark():
    """Benchmark from ?dataset=..., a unique legacy run link, or the default.

    Falls back to DEFAULT_BENCHMARK outside a Flask request context (e.g. the
    background cache warmer) and for missing/unknown values.
    """
    try:
        from flask import has_request_context, request

        if has_request_context():
            ds = (request.args.get("dataset") or "").strip()
            if ds in BENCHMARKS:
                return ds
            # Older task links omitted dataset. Recover it only when the full
            # run key exists under exactly one benchmark.
            if not ds:
                parts = [
                    request.args.get(key, "")
                    for key in ("action_space", "observation_type", "model_name", "run_id")
                ]
                if all(
                    part and part not in (".", "..") and "/" not in part
                    for part in parts
                ):
                    matches = [
                        benchmark for benchmark in BENCHMARKS
                        if os.path.isdir(os.path.join(RESULTS_BASE_PATH, benchmark, *parts))
                    ]
                    if len(matches) == 1:
                        return matches[0]
    except Exception:
        pass
    return DEFAULT_BENCHMARK


def benchmark_base(results_base_path, benchmark=None):
    """Per-benchmark results root: ``<results_base_path>/<benchmark>``.

    Callers pass their own module-level RESULTS_BASE_PATH so tests that
    monkeypatch it keep working.
    """
    return os.path.join(results_base_path, benchmark or active_benchmark())


# ---------------------------------------------------------------------------
# Completion cache persistence
# ---------------------------------------------------------------------------


def load_run_completion_cache():
    """Load run completion cache from disk"""
    global RUN_COMPLETION_CACHE
    if os.path.exists(RUN_COMPLETION_CACHE_FILE):
        try:
            with open(RUN_COMPLETION_CACHE_FILE, "r") as f:
                RUN_COMPLETION_CACHE = json.load(f)
        except Exception as e:
            print(f"Error loading run completion cache: {e}")
            RUN_COMPLETION_CACHE = {}


def save_run_completion_cache():
    """Save run completion cache to disk"""
    try:
        with open(RUN_COMPLETION_CACHE_FILE, "w") as f:
            json.dump(RUN_COMPLETION_CACHE, f, indent=2)
    except Exception as e:
        print(f"Error saving run completion cache: {e}")
