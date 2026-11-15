"""Audit and render data-derived LaTeX result tables.

The manuscript is intentionally not an output target of this script.  Audits
use only direct task ``result.txt`` files and proven behavioral fingerprints.
Historical report files may provide provenance, but their cached numbers are
never read.  Rendering consumes only complete cells from an audit manifest and
writes isolated table fragments suitable for direct ``\\input`` replacement.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from typing import Any, Iterable, Mapping, Sequence

import sys as _sys

_sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
)
from task_helpers import resolve_task_config  # noqa: E402


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_RESULTS_ROOT = PROJECT_ROOT / "results" / "OSWorld" / "pyautogui" / "screenshot"
# The paper is a separate repo next to this one (RAGPJ/latex).
DEFAULT_LATEX_ROOT = PROJECT_ROOT.parent / "latex"
DEFAULT_RENDER_ROOT = DEFAULT_LATEX_ROOT / "generated" / "tables"
DEFAULT_CACHE_PATH = PROJECT_ROOT / ".cache" / "latex_result_tables.json"
CACHE_SCHEMA_VERSION = 5
PDFLATEX_TIMEOUT_SECONDS = 120

TABLE_LABELS = (
    "tab:res",
    "tab:ablation",
    "tab:res-per-category",
    "tab:res-ai-vs-human-tutorial-same-task",
    "tab:res-human-written",
    "tab:res-ai-generated",
    "tab:res-32b-no-tutorial",
    "tab:ablation_history_info",
)

TABLE_OUTPUT_FILES = {label: f"{label.replace(':', '_')}.tex" for label in TABLE_LABELS}

STATISTICS_TABLES = (
    "tab:res",
    "tab:res-ai-generated",
    "tab:res-human-written",
)
STATISTICS_SCHEMA_VERSION = 1
STATISTICS_ANALYSIS = "paired_application_stratified_hierarchical_bootstrap_tost"
STATISTICS_REPLICATES = 100_000
STATISTICS_SEED = 20260822
STATISTICS_MARGIN_PP = 5.0
STATISTICS_ALPHA = 0.05
STATISTICS_COMPARISONS = 32

FULL_COUNT = 360
# These task IDs were historically listed as human tutorials, but their
# current tutorial provenance is AI-generated or AI-replaced.
RECLASSIFIED_AI_TASK_IDS = frozenset(
    {
        "0512bb38-d531-4acf-9e7e-0add90816068",
        "a462a795-fdc7-4b23-b689-e8b6df786b78",
        "7a4deb26-d57d-4ea9-9a73-630f66a7b568",
    }
)
HUMAN_COUNT = 110
AI_COUNT = 250
EXPECTED_SCOPE_COUNTS = {
    "full": FULL_COUNT,
    "same_task": HUMAN_COUNT,
    "human": HUMAN_COUNT,
    "ai": AI_COUNT,
}

MODEL_8B = "Qwen3-VL-8B-Instruct"
MODEL_32B = "Qwen3-VL-32B-Instruct-AWQ"
MODELS = (MODEL_8B, MODEL_32B)
STEPS = (15, 50)

STATISTICS_COMPARATOR_METHODS = (
    "rwom_h1",
    "rwom_h1_rag_policy",
    "rwom_h2",
    "rwom_h2_rag_policy",
    "rwom_h3",
    "rwom_h3_rag_policy",
    "gt_h1",
    "gt_h2",
)
STATISTICS_EXPECTED_COMPARISONS = frozenset(
    (model, steps, method)
    for model in MODELS
    for steps in STEPS
    for method in STATISTICS_COMPARATOR_METHODS
)
STATISTICS_EXPECTED_COMPARISON_ORDER = tuple(
    (model, steps, method)
    for model in MODELS
    for steps in STEPS
    for method in STATISTICS_COMPARATOR_METHODS
)

METHODS = (
    "policy_only",
    "policy_only_rag",
    "policy_judge",
    "rag_policy_judge",
    "rwom_h1",
    "rwom_h1_rag_policy",
    "rwom_h2",
    "rwom_h2_rag_policy",
    "rwom_h3",
    "rwom_h3_rag_policy",
    "gt_h1",
    "gt_h2",
)
TAB_RES_METHODS = METHODS + ("gt_h3",)

METHOD_LABELS = {
    "policy_only": "Policy only",
    "policy_only_rag": "Policy only + RAG policy",
    "policy_judge": "Policy + Judge",
    "policy_rag_judge": "Policy + RAG Judge",
    "rag_policy_judge_only": "RAG Policy + Judge",
    "rag_policy_judge": "RAG policy + RAG judge",
    "rwom_h1": "R-WoM H=1",
    "rwom_h1_rag_policy": "R-WoM + policy RAG H=1",
    "rwom_h2": "R-WoM H=2",
    "rwom_h2_rag_policy": "R-WoM + policy RAG H=2",
    "rwom_h3": "R-WoM H=3",
    "rwom_h3_rag_policy": "R-WoM + policy RAG H=3",
    "webdreamer_h1": "WebDreamer H=1",
    "webdreamer_h2": "WebDreamer H=2",
    "gt_h1": "GT rollout H=1",
    "gt_h2": "GT rollout H=2",
    "gt_h3": "GT rollout H=3",
}

CATEGORY_APPS = {
    "overall": None,
    "OS": {"os"},
    "Office": {"libreoffice_calc", "libreoffice_impress", "libreoffice_writer"},
    "Daily": {"chrome", "vlc", "thunderbird"},
    "Professional": {"vs_code", "gimp"},
    "Workflow": {"multi_apps"},
}


class FingerprintError(ValueError):
    """An args.json cannot be reduced to one unambiguous behavior."""


@dataclass(frozen=True)
class Run:
    run_id: str
    model_dir: str
    path: Path
    args: Mapping[str, Any]
    fingerprint: Mapping[str, Any]
    scores: Mapping[str, float]
    invalid_results: tuple[str, ...] = ()

    @property
    def finite_count(self) -> int:
        return len(self.scores)


@dataclass(frozen=True)
class CellSpec:
    table: str
    cell_id: str
    model: str
    max_steps: int
    method: str
    scope: str = "full"
    category: str = "overall"
    source: str | None = None
    selector: Mapping[str, Any] = field(default_factory=dict)
    expected_count: int = FULL_COUNT
    tutorial_input: str = "unspecified"


@dataclass
class AuditResult:
    manifest: dict[str, Any]


FINGERPRINT_KEYS = (
    "model",
    "max_steps",
    "policy_only",
    "rag_policy",
    "rag_judge",
    "policy_judge",
    "vanilla_policy_judge",
    "rwom",
    "webdreamer",
    "gt_rollout",
    "rollout_horizon",
    "webdreamer_value_samples",
    "parallel_rollout",
    "adaptive_policy",
    "include_old_thought",
    "thought_in_history",
    "num_recent_thoughts",
    "judge_full_history",
    "tutorial_source_type",
    "tutorial_osworld_dir",
    "ai_tutorials",
    "ai_tutorials_for_human_tutorial_tasks",
    "tutorial_firecrawl_dir",
    "tutorial_csv",
    "n_proposed_actions",
    "action_space",
    "observation_type",
    "screen_width",
    "screen_height",
    "max_image_pixels",
    "max_image_history_pixels",
    "adaptive_history_pixels",
    "max_image_history_pixels_static",
    "max_image_pixels_grounding",
    "zoom_in",
    "webp",
    "debug_no_images",
    "fast_screenshot",
    "max_image_history_length",
    "purge_history_images",
    "obs_caption",
    "retrieved_context_max_images",
    "policy_thought_format",
    "preground_candidates",
)

_FALSE = {False, 0, "0", "false", "no", "off", ""}
_TRUE = {True, 1, "1", "true", "yes", "on"}


def _one_alias(
    args: Mapping[str, Any], names: Sequence[str], *, default: Any = None
) -> Any:
    values = [
        (name, args[name]) for name in names if name in args and args[name] is not None
    ]
    if not values:
        return default
    first = values[0][1]

    def equivalent(left: Any, right: Any) -> bool:
        if left == right:
            return True
        try:
            return float(left) == float(right)
        except (TypeError, ValueError):
            return str(left).strip().casefold() == str(right).strip().casefold()

    if any(not equivalent(value, first) for _name, value in values[1:]):
        raise FingerprintError(
            "conflicting aliases: " + ", ".join(name for name, _value in values)
        )
    return first


def _bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    if isinstance(value, str):
        lowered = value.strip().casefold()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
    raise FingerprintError(f"invalid boolean value: {value!r}")


def _int(value: Any, *, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    try:
        converted = int(value)
    except (TypeError, ValueError) as exc:
        raise FingerprintError(f"invalid integer value: {value!r}") from exc
    if isinstance(value, float) and value != converted:
        raise FingerprintError(f"non-integral value: {value!r}")
    return converted


def _number(value: Any, *, default: float | int | None = None) -> float | int | None:
    if value is None or value == "":
        return default
    try:
        converted = float(value)
    except (TypeError, ValueError) as exc:
        raise FingerprintError(f"invalid numeric value: {value!r}") from exc
    if not math.isfinite(converted):
        raise FingerprintError(f"non-finite numeric value: {value!r}")
    return int(converted) if converted.is_integer() else converted


def _model_name(value: Any) -> str:
    text = str(value or "").strip().rstrip("/")
    if not text:
        raise FingerprintError("missing planner/model name")
    text = text.rsplit("/", 1)[-1]
    text = re.sub(r"_UI-Venus(?:-[^_]+)?$", "", text)
    # 32B FP8 serving (gpuh-4, 2026-10-01) counts as the same 32B cell as AWQ.
    if text == "Qwen3-VL-32B-Instruct-FP8":
        text = MODEL_32B
    return text


def _effective_model(args: Mapping[str, Any], model_hint: str | None) -> str:
    values = []
    for name in ("planner_model", "model", "policy_model", "model_name"):
        if args.get(name) not in (None, ""):
            values.append(_model_name(args[name]))
    if values and any(value != values[0] for value in values[1:]):
        raise FingerprintError("conflicting model aliases")
    if values:
        return values[0]
    if model_hint:
        return _model_name(model_hint)
    raise FingerprintError("missing planner/model name")


def _horizon(args: Mapping[str, Any], flags: Mapping[str, bool]) -> int | None:
    # A persisted rollout value is inert unless the selected method actually
    # performs a rollout.  Older policy-only runs retained this parser field;
    # it must not split one experiment into several cohorts.
    if not (flags["gt_rollout"] or flags["rwom"] or flags["webdreamer"]):
        return None
    # ``rollout_depth`` is the legacy fallback.  Current explicit horizon
    # wins when old args files retain both fields with different values.
    if args.get("rollout_horizon") not in (None, ""):
        value = args["rollout_horizon"]
    else:
        value = args.get("rollout_depth")
    if value is None:
        if flags["gt_rollout"]:
            return 1
        if flags["rwom"]:
            return 3
        if flags["webdreamer"]:
            return 1
        return None
    return _int(value)


def _history(args: Mapping[str, Any]) -> tuple[bool, int]:
    numeric_present = args.get("num_recent_thoughts") is not None
    legacy_present = args.get("include_old_thought") is not None
    numeric = _int(args.get("num_recent_thoughts"), default=5)
    if numeric is None or numeric < -1:
        raise FingerprintError("num_recent_thoughts must be -1 or greater")
    legacy = _bool(args.get("include_old_thought"), default=False)
    if numeric_present and legacy_present and legacy != (numeric == -1):
        raise FingerprintError("conflicting thought-history aliases")
    if legacy_present and not numeric_present:
        numeric = -1 if legacy else 5
    return numeric == -1, numeric


def behavioral_fingerprint(
    args: Mapping[str, Any], *, model_hint: str | None = None
) -> dict[str, Any]:
    """Return the canonical behavior keys used for exact run matching."""

    model = _effective_model(args, model_hint)
    flags = {
        name: _bool(args.get(name), default=False)
        for name in (
            "rag_policy",
            "rag_judge",
            "policy_judge",
            "vanilla_policy_judge",
            "rwom",
            "webdreamer",
            "gt_rollout",
        )
    }
    # ``vannila`` is the historical spelling used by the CLI for
    # policy-only mode.  It is never an alias for vanilla-policy-judge.
    policy_alias = _one_alias(
        args, ("policy_only", "vannila", "vanilla"), default=False
    )
    flags["policy_only"] = _bool(policy_alias, default=False)

    include_old, recent = _history(args)
    # Match run_setup._needs_tutorial_context: GT itself is not tutorial
    # context when its RAG flags are disabled, and vanilla R-WoM is inactive.
    tutorial_dependent = (
        flags["rag_policy"]
        or flags["rag_judge"]
        or (flags["rwom"] and not flags["vanilla_policy_judge"])
    )
    source = _one_alias(args, ("tutorial_source_type", "tutorial_source"), default=None)
    # The parser does not assign a source type; run_setup persists one after
    # tutorial metadata is resolved.  Missing metadata therefore remains
    # missing instead of becoming a fabricated ``default`` source.
    source = str(source).strip() if source not in (None, "") else None
    if not tutorial_dependent:
        source = None
    root = _one_alias(
        args,
        ("tutorial_osworld_dir", "tutorial_firecrawl_dir"),
        default="tutorial_osworld",
    )
    root = str(root).strip() if root not in (None, "") else None
    if root is not None:
        # ``tutorial_firecrawl`` was the old name for the same persisted
        # tutorial input.  Keep the effective source, not its historical
        # directory spelling, in the fingerprint.
        root = re.sub(r"(^|/)tutorial_firecrawl(?=$|/)", r"\1tutorial_osworld", root)
        # Same for the OSTutorial/ layout (2026-09-27): fingerprint the source,
        # so runs before and after the move land in the same table cell.
        root = re.sub(r"(^|/)OSTutorial/human(?=$|/)", r"\1tutorial_osworld", root)
        root = re.sub(
            r"(^|/)OSTutorial/gemini(?=$|/)", r"\1tutorial_osworld_gemini", root
        )
    if not tutorial_dependent:
        root = None
    ai = _bool(args.get("ai_tutorials"), default=False)
    ai_human = _bool(args.get("ai_tutorials_for_human_tutorial_tasks"), default=False)
    if ai_human:
        ai = True
    if ai and tutorial_dependent and root is not None:
        # Mirror run_setup._resolve_tutorial_root: an AI flag switches the
        # persisted default root to the Gemini root while preserving a custom
        # parent path or explicit non-default root.
        raw_root = str(root)
        normalized_root = os.path.normpath(raw_root)
        if (
            normalized_root in {"", "."}
            or os.path.basename(normalized_root) == "tutorial_osworld"
        ):
            parent = os.path.dirname(normalized_root)
            if parent and parent != ".":
                root = os.path.join(parent, "tutorial_osworld_gemini")
            elif raw_root.startswith("./"):
                root = "./tutorial_osworld_gemini"
            else:
                root = "tutorial_osworld_gemini"

    # Runtime aliases: --num_actions and --parallel_rollout_max_ram.
    n_actions = _one_alias(args, ("n_proposed_actions", "num_actions"), default=None)
    if n_actions is None:
        n_actions = 1 if flags["policy_only"] else 3
    n_actions = _int(n_actions)
    assert n_actions is not None

    fp = {
        "model": model,
        "max_steps": _int(args.get("max_steps"), default=None),
        **flags,
        "rollout_horizon": _horizon(args, flags),
        # Only a non-default (not upstream's 10) sample count enters the
        # fingerprint, so runs from before the flag keep their hashes.
        "webdreamer_value_samples": (
            _int(args.get("webdreamer_value_samples"), default=10)
            if flags["webdreamer"]
            and _int(args.get("webdreamer_value_samples"), default=10) != 10
            else None
        ),
        "parallel_rollout": (
            (
                _bool(args.get("parallel_rollout"), default=False)
                or _bool(args.get("parallel_rollout_max_ram"), default=False)
            )
            if (flags["gt_rollout"] or flags["rwom"])
            else False
        ),
        "adaptive_policy": _bool(args.get("adaptive_policy"), default=False),
        "include_old_thought": include_old,
        "thought_in_history": _bool(args.get("thought_in_history"), default=True),
        "num_recent_thoughts": recent,
        "judge_full_history": _bool(args.get("judge_full_history"), default=False),
        "tutorial_source_type": source,
        "tutorial_osworld_dir": root,
        "ai_tutorials": ai,
        "ai_tutorials_for_human_tutorial_tasks": ai_human,
        "tutorial_firecrawl_dir": root,
        "tutorial_csv": str(
            args.get("tutorial_csv")
            if args.get("tutorial_csv") not in (None, "")
            else ("url_by_category_all.csv" if tutorial_dependent else None)
        ),
        "n_proposed_actions": n_actions,
        "action_space": str(args.get("action_space") or "pyautogui"),
        "observation_type": str(args.get("observation_type") or "screenshot"),
        "screen_width": _int(args.get("screen_width"), default=1920),
        "screen_height": _int(args.get("screen_height"), default=1080),
        "max_image_pixels": _number(args.get("max_image_pixels"), default=1000000),
        "max_image_history_pixels": _number(
            args.get("max_image_history_pixels"), default=200000
        ),
        "adaptive_history_pixels": _bool(
            args.get("adaptive_history_pixels"), default=False
        ),
        "max_image_history_pixels_static": _number(
            args.get("max_image_history_pixels_static"), default=None
        ),
        "max_image_pixels_grounding": _number(
            args.get("max_image_pixels_grounding"), default=None
        ),
        "zoom_in": _bool(args.get("zoom_in"), default=False),
        "webp": _bool(args.get("webp"), default=True),
        "debug_no_images": _bool(args.get("debug_no_images"), default=False),
        # This is an infrastructure/performance switch, not a reported
        # experiment configuration.  Keep it in raw args for diagnostics,
        # but omit it from the canonical fingerprint below.
        "fast_screenshot": True,
        "max_image_history_length": _int(
            args.get("max_image_history_length"), default=2
        ),
        "purge_history_images": _int(args.get("purge_history_images"), default=8),
        "dedup_screenshots": _bool(args.get("dedup_screenshots"), default=True),
        "obs_caption": _bool(args.get("obs_caption"), default=False),
        "retrieved_context_max_images": _int(
            args.get("retrieved_context_max_images"), default=32
        ),
        # Runs before this field existed all used one shared policy thought.
        "policy_thought_format": str(args.get("policy_thought_format") or "shared"),
        "preground_candidates": _bool(args.get("preground_candidates"), default=False),
    }
    return {
        key: fp[key]
        for key in FINGERPRINT_KEYS
        if not (key == "webdreamer_value_samples" and fp[key] is None)
        # Off keeps the fingerprint every run had before the flag existed.
        and not (key == "preground_candidates" and not fp[key])
    }


def fingerprint_hash(fingerprint: Mapping[str, Any]) -> str:
    return canonical_json_sha256(dict(fingerprint))[:16]


def canonical_json_sha256(value: Any) -> str:
    payload = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def task_score_sha256(scores: Mapping[str, float]) -> str:
    """Hash the complete ordered finite task-score mapping for one run."""

    ordered = sorted(scores)
    payload = [[key, float(scores[key]).hex()] for key in ordered]
    return canonical_json_sha256(payload)


def behavior_fingerprint_sha256(fingerprint: Mapping[str, Any]) -> str:
    return canonical_json_sha256(dict(fingerprint))


_STATISTICS_OUTPUT_ONLY_KEYS = frozenset(
    {"current_tex_provenance", "tex_provenance", "latex_provenance"}
)


def _statistics_input(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _statistics_input(item)
            for key, item in value.items()
            if key not in _STATISTICS_OUTPUT_ONLY_KEYS
        }
    if isinstance(value, list):
        return [_statistics_input(item) for item in value]
    if isinstance(value, tuple):
        return [_statistics_input(item) for item in value]
    return value


def statistics_manifest_sha256(manifest: Mapping[str, Any]) -> str:
    """Hash only persisted analysis inputs, excluding TeX output metadata."""

    return canonical_json_sha256(_statistics_input(manifest))


def _holm_adjusted(values: Sequence[float]) -> list[float]:
    """Return Holm step-down adjusted p-values in the input order."""

    order = sorted(range(len(values)), key=lambda index: (values[index], index))
    adjusted = [0.0] * len(values)
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (len(values) - rank) * values[index]))
        adjusted[index] = running
    return adjusted


# Descriptive public alias used by small downstream audit helpers.
canonical_fingerprint = behavioral_fingerprint


CONTEXT_OVERFLOW_MARKER = b"Context length exceeded"


def _is_context_overflow_error(result_path: Path, text: str) -> bool:
    """An ERROR from the agent's own history outgrowing the vLLM context.

    The trajectory, not infrastructure, failed, so it scores 0 for every
    method alike. Other ERRORs stay invalid and the run stays incomplete.
    """
    if text.upper() != "ERROR":
        return False
    try:
        return (
            CONTEXT_OVERFLOW_MARKER in (result_path.parent / "traj.jsonl").read_bytes()
        )
    except OSError:
        return False


def _read_scores(run_dir: Path) -> tuple[dict[str, float], tuple[str, ...]]:
    scores: dict[str, float] = {}
    invalid: list[str] = []
    for result_path in sorted(run_dir.glob("*/*/result.txt")):
        key = "/".join(result_path.relative_to(run_dir).parts[:-1])
        try:
            text = result_path.read_text(encoding="utf-8").strip()
            value = (
                0.0 if _is_context_overflow_error(result_path, text) else float(text)
            )
        except (OSError, ValueError):
            invalid.append(key)
            continue
        if not math.isfinite(value):
            invalid.append(key)
            continue
        scores[key] = value
    return scores, tuple(invalid)


def _cache_identity(results_root: Path) -> str:
    try:
        return str(results_root.resolve())
    except OSError:
        return str(results_root.absolute())


def _load_run_cache(path: Path, results_root: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    if (
        payload.get("schema_version") != CACHE_SCHEMA_VERSION
        or payload.get("results_root") != _cache_identity(results_root)
        or payload.get("fingerprint_keys") != list(FINGERPRINT_KEYS)
        or not isinstance(payload.get("runs"), dict)
    ):
        return {}
    return payload["runs"]


def _write_run_cache(
    path: Path, results_root: Path, entries: Mapping[str, Any]
) -> None:
    payload = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "results_root": _cache_identity(results_root),
        "fingerprint_keys": list(FINGERPRINT_KEYS),
        "runs": entries,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _result_signature(run_dir: Path) -> str:
    """Return a cheap signature that detects result edits, errors, and deletions."""

    parts: list[str] = []
    for result_path in sorted(run_dir.glob("*/*/result.txt")):
        try:
            stat = result_path.stat()
        except OSError:
            continue
        relative = result_path.relative_to(run_dir).as_posix()
        parts.append(
            f"{relative}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"
        )
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _cache_run_entry(
    run: Run, *, args_stat: os.stat_result, result_signature: str
) -> dict[str, Any]:
    return {
        "args_mtime_ns": args_stat.st_mtime_ns,
        "args_size": args_stat.st_size,
        "result_signature": result_signature,
        "model_dir": run.model_dir,
        "args": dict(run.args),
        "fingerprint": dict(run.fingerprint),
        "scores": dict(run.scores),
        "invalid_results": list(run.invalid_results),
    }


def _run_from_cache(
    entry: Mapping[str, Any],
    run_dir: Path,
    args_stat: os.stat_result,
    result_signature: str,
) -> Run | None:
    try:
        if (
            int(entry["args_mtime_ns"]) != args_stat.st_mtime_ns
            or int(entry["args_size"]) != args_stat.st_size
            or entry["result_signature"] != result_signature
            or not isinstance(entry["model_dir"], str)
            or not isinstance(entry["args"], dict)
            or not isinstance(entry["fingerprint"], dict)
            or not isinstance(entry["scores"], dict)
            or not isinstance(entry.get("invalid_results", []), list)
        ):
            return None
        scores = {str(k): float(v) for k, v in entry["scores"].items()}
        if any(not math.isfinite(value) for value in scores.values()):
            return None
        return Run(
            run_id=run_dir.name,
            model_dir=entry["model_dir"],
            path=run_dir,
            args=entry["args"],
            fingerprint=entry["fingerprint"],
            scores=scores,
            invalid_results=tuple(
                str(item) for item in entry.get("invalid_results", [])
            ),
        )
    except (KeyError, TypeError, ValueError):
        return None


def load_runs(
    results_root: Path | str,
    *,
    cache_path: Path | str | None = None,
    refresh_cache: bool = False,
) -> tuple[list[Run], list[dict[str, str]]]:
    """Enumerate runs, re-read new/incomplete results, and reuse complete cache entries."""

    root = Path(results_root)
    runs: list[Run] = []
    exclusions: list[dict[str, str]] = []
    if not root.is_dir():
        return runs, [{"path": str(root), "reason": "results root is missing"}]
    use_cache = (
        cache_path is not None or root.resolve() == DEFAULT_RESULTS_ROOT.resolve()
    )
    cache_file = Path(cache_path) if cache_path is not None else DEFAULT_CACHE_PATH
    cached = {} if refresh_cache or not use_cache else _load_run_cache(cache_file, root)
    updated_cache: dict[str, Any] = {}
    model_dirs = [root] if (root / "args.json").is_file() else sorted(root.iterdir())
    for model_dir in model_dirs:
        if not model_dir.is_dir():
            continue
        run_dirs = (
            [model_dir]
            if (model_dir / "args.json").is_file()
            else sorted(model_dir.iterdir())
        )
        for run_dir in run_dirs:
            if not run_dir.is_dir() or run_dir.name.startswith("."):
                continue
            args_path = run_dir / "args.json"
            if not args_path.is_file():
                exclusions.append({"path": str(run_dir), "reason": "missing args.json"})
                continue
            try:
                args_stat = args_path.stat()
            except OSError as exc:
                exclusions.append(
                    {"path": str(run_dir), "reason": f"args stat failed: {exc}"}
                )
                continue
            cache_key = str(run_dir.relative_to(root))
            result_signature = _result_signature(run_dir)
            if not refresh_cache:
                cached_run = _run_from_cache(
                    cached.get(cache_key, {}), run_dir, args_stat, result_signature
                )
                if cached_run is not None:
                    runs.append(cached_run)
                    updated_cache[cache_key] = cached[cache_key]
                    continue
            try:
                args = json.loads(args_path.read_text(encoding="utf-8"))
                if not isinstance(args, dict):
                    raise ValueError("args.json is not an object")
                fp = behavioral_fingerprint(args, model_hint=model_dir.name)
            except (OSError, json.JSONDecodeError, FingerprintError, ValueError) as exc:
                exclusions.append(
                    {"path": str(run_dir), "reason": f"invalid args: {exc}"}
                )
                continue
            scores, invalid = _read_scores(run_dir)
            run = Run(run_dir.name, model_dir.name, run_dir, args, fp, scores, invalid)
            runs.append(run)
            if use_cache and len(scores) == FULL_COUNT and not invalid:
                updated_cache[cache_key] = _cache_run_entry(
                    run, args_stat=args_stat, result_signature=result_signature
                )
    if use_cache and (
        refresh_cache or updated_cache != cached or not cache_file.is_file()
    ):
        _write_run_cache(cache_file, root, updated_cache)
    return runs, exclusions


def _method_selector(method: str) -> dict[str, Any]:
    false = {
        "policy_only": False,
        "rag_policy": False,
        "rag_judge": False,
        "policy_judge": False,
        "vanilla_policy_judge": False,
        "rwom": False,
        "webdreamer": False,
        "gt_rollout": False,
    }
    if method == "policy_only":
        false["policy_only"] = True
    elif method == "policy_only_rag":
        false["policy_only"] = True
        false["rag_policy"] = True
    elif method == "policy_judge":
        false["policy_judge"] = True
    elif method == "rag_policy_judge":
        false.update(rag_policy=True, rag_judge=True, policy_judge=True)
    elif method == "policy_rag_judge":
        false.update(rag_judge=True, policy_judge=True)
    elif method == "rag_policy_judge_only":
        false.update(rag_policy=True, policy_judge=True)
    elif method.startswith("rwom"):
        false["rwom"] = True
        false["rag_judge"] = True
        if "rag_policy" in method:
            false["rag_policy"] = True
        horizon = int(re.search(r"h(\d)", method).group(1))
        false["rollout_horizon"] = horizon
    elif method.startswith("webdreamer_h"):
        false.update(policy_judge=True, webdreamer=True)
        false["rollout_horizon"] = int(method[-1])
        # Absent from the fingerprint = upstream's 10 samples.
        false["webdreamer_value_samples"] = None
    elif method.startswith("gt_h"):
        false.update(
            rag_policy=True, rag_judge=True, policy_judge=True, gt_rollout=True
        )
        false["rollout_horizon"] = int(method[-1])
        # Table GT cohorts use the parallel rollout implementation.  Keeping
        # this selector explicit prevents the historical serial runs from
        # being merged into the same cell.
        false["parallel_rollout"] = True
        false["adaptive_policy"] = False
    else:
        raise ValueError(f"unknown method: {method}")
    return false


def _cell(
    table: str,
    model: str,
    step: int,
    method: str,
    *,
    scope: str = "full",
    category: str = "overall",
    source: str | None = None,
    selector: Mapping[str, Any] | None = None,
    expected_count: int = FULL_COUNT,
) -> CellSpec:
    cell_id = f"{model}|{step}|{method}|{category}" + (f"|{source}" if source else "")
    select = {"model": model, "max_steps": step, **_method_selector(method)}
    if selector:
        select.update(selector)
    tutorial_method = method not in {"policy_only", "policy_judge"}
    if source == "human" and tutorial_method:
        select.update(
            tutorial_source_type="human_with_url",
            tutorial_osworld_dir="tutorial_osworld",
            ai_tutorials=False,
            ai_tutorials_for_human_tutorial_tasks=False,
        )
    elif source == "ai" and tutorial_method:
        # The standalone AI table scores the AI subset from the normal mixed
        # tutorial batch.  It must not select the alternate AI-root runs used
        # only by the same-task comparison.
        if table == "tab:res-ai-generated":
            select.update(
                tutorial_osworld_dir="tutorial_osworld",
                ai_tutorials=False,
                ai_tutorials_for_human_tutorial_tasks=False,
            )
        else:
            # Same-task AI runs intentionally use the alternate tutorial for
            # the 120 human-task IDs.
            select.update(
                tutorial_source_type="ai_generated",
                tutorial_osworld_dir="tutorial_osworld_gemini",
                ai_tutorials=True,
                ai_tutorials_for_human_tutorial_tasks=True,
            )
    elif source in {"human", "ai"}:
        # Tutorial-free baselines are source-independent and are shown once
        # across both source columns in the manuscript.  No source/root keys
        # are asserted: persisted no-tutorial args often retain parser
        # defaults even though the context is inactive.
        select.update(
            ai_tutorials=False,
            ai_tutorials_for_human_tutorial_tasks=False,
        )
    elif source == "none":
        # R-WoM/GT no-tutorial runs still have rollout machinery, but
        # explicitly use the vanilla policy-judge path and no RAG inputs.
        select.update(
            ai_tutorials=False,
            ai_tutorials_for_human_tutorial_tasks=False,
        )
        if method == "policy_judge" or method.startswith("webdreamer_h"):
            select.update(
                vanilla_policy_judge=False,
                policy_judge=True,
                rag_policy=False,
                rag_judge=False,
            )
        elif method != "policy_only":
            select.update(
                vanilla_policy_judge=True,
                policy_judge=True,
                rag_policy=False,
                rag_judge=False,
            )
        if method.startswith("rwom"):
            # No-tutorial R-WoM rows use the R-WoM per-candidate thought policy.
            select["policy_thought_format"] = "per_candidate"
    if method.startswith("gt_h") and source != "none":
        # Current GT cohorts use the explicit recent-history setting and the
        # high-resolution history buffer.  These fields are persisted in
        # args.json, so they refine the selector without any run-ID registry.
        select.update(
            include_old_thought=False,
            num_recent_thoughts=5,
            max_image_history_pixels=1000000 if model == MODEL_8B else 500000,
        )
        if not (table == "tab:res-ai-vs-human-tutorial-same-task" and source == "ai"):
            select.update(
                tutorial_source_type="human_with_url",
                tutorial_osworld_dir="tutorial_osworld",
                ai_tutorials=False,
                ai_tutorials_for_human_tutorial_tasks=False,
            )
    return CellSpec(
        table,
        cell_id,
        model,
        step,
        method,
        scope,
        category,
        source,
        select,
        expected_count,
        (
            "alternate_ai_for_human_tasks"
            if table == "tab:res-ai-vs-human-tutorial-same-task" and source == "ai"
            else "default_mixed"
            if table == "tab:res-ai-generated" and source == "ai"
            else "none"
            if source == "none"
            else "default"
        ),
    )


def table_specs() -> tuple[dict[str, Any], ...]:
    specs: list[dict[str, Any]] = []
    all_cells = []
    for model in MODELS:
        for step in STEPS:
            all_cells.extend(
                _cell("tab:res", model, step, method) for method in TAB_RES_METHODS
            )
    specs.append({"label": "tab:res", "scope": "full", "cells": tuple(all_cells)})

    specs.append(
        {
            "label": "tab:ablation",
            "scope": "full",
            "cells": tuple(
                _cell("tab:ablation", model, step, method)
                for model in MODELS
                for step in STEPS
                for method in (
                    "policy_judge",
                    "policy_rag_judge",
                    "rag_policy_judge_only",
                    "rag_policy_judge",
                )
            ),
        }
    )

    category_cells = []
    for step in STEPS:
        for category in CATEGORY_APPS:
            for method in (
                "policy_only",
                "policy_only_rag",
                "rag_policy_judge",
                "gt_h1",
                "gt_h2",
                "gt_h3",
            ):
                category_cells.append(
                    _cell(
                        "tab:res-per-category",
                        MODEL_32B,
                        step,
                        method,
                        category=category,
                    )
                )
    specs.append(
        {
            "label": "tab:res-per-category",
            "scope": "full",
            "cells": tuple(category_cells),
        }
    )

    same_cells = []
    for step in STEPS:
        for source in ("human", "ai"):
            for method in (
                "policy_only",
                "policy_only_rag",
                "policy_judge",
                "rag_policy_judge",
                "gt_h1",
                "gt_h2",
                "gt_h3",
            ):
                same_cells.append(
                    _cell(
                        "tab:res-ai-vs-human-tutorial-same-task",
                        MODEL_32B,
                        step,
                        method,
                        scope="same_task",
                        source=source,
                        expected_count=HUMAN_COUNT,
                    )
                )
    specs.append(
        {
            "label": "tab:res-ai-vs-human-tutorial-same-task",
            "scope": "same_task",
            "cells": tuple(same_cells),
        }
    )

    for label, scope, source, count in (
        ("tab:res-human-written", "human", "human", HUMAN_COUNT),
        ("tab:res-ai-generated", "ai", "ai", AI_COUNT),
    ):
        cells = [
            _cell(
                label,
                model,
                step,
                method,
                scope=scope,
                source=source,
                expected_count=count,
            )
            for model in MODELS
            for step in STEPS
            for method in TAB_RES_METHODS
        ]
        specs.append({"label": label, "scope": scope, "cells": tuple(cells)})

    no_tutorial_cells = []
    for step in STEPS:
        for method in (
            "policy_judge",
            "webdreamer_h1",
            "webdreamer_h2",
            "rwom_h1",
            "rwom_h2",
            "gt_h1",
            "gt_h2",
        ):
            no_tutorial_cells.append(
                _cell(
                    "tab:res-32b-no-tutorial",
                    MODEL_32B,
                    step,
                    method,
                    source="none",
                )
            )
    specs.append(
        {
            "label": "tab:res-32b-no-tutorial",
            "scope": "full",
            "cells": tuple(no_tutorial_cells),
        }
    )

    history = []
    for model in MODELS:
        for thought in (True, False):
            history.append(
                _cell(
                    "tab:ablation_history_info",
                    model,
                    15,
                    "policy_only",
                    category="w/ thought" if thought else "w/o thought",
                    source="none",
                    selector={
                        "thought_in_history": True,
                        "include_old_thought": thought,
                        "num_recent_thoughts": -1 if thought else 5,
                    },
                )
            )
    specs.append(
        {"label": "tab:ablation_history_info", "scope": "full", "cells": tuple(history)}
    )
    return tuple(specs)


def _load_task_keys(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    keys = set()
    if isinstance(data, dict):
        for app, task_ids in data.items():
            if isinstance(task_ids, list):
                keys.update(f"{app}/{task_id}" for task_id in task_ids)
    return keys


def _load_task_keys_checked(path: Path) -> tuple[set[str], str | None]:
    """Load a task list without hiding empty, malformed, or unreadable input."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return set(), f"task list is unreadable: {path} ({exc})"
    if not isinstance(data, dict):
        return set(), f"task list is not an object: {path}"
    keys: set[str] = set()
    for app, task_ids in data.items():
        if not isinstance(app, str) or not isinstance(task_ids, list):
            return set(), f"task list has malformed app entry: {path}"
        if any(not isinstance(task_id, (str, int)) for task_id in task_ids):
            return set(), f"task list has malformed task id: {path}"
        keys.update(f"{app}/{task_id}" for task_id in task_ids)
    if not keys:
        return set(), f"task list is empty: {path}"
    return keys, None


def _active_task_keys_checked(
    repo_root: Path, path: Path
) -> tuple[set[str], str | None]:
    """Apply monitor filters while retaining an explicit validation reason."""

    keys, error = _load_task_keys_checked(path)
    if error:
        return set(), error
    excluded_path = repo_root / "evaluation_examples" / "excluded_tasks.txt"
    try:
        excluded = {
            line.strip()
            for line in excluded_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
    except OSError as exc:
        return set(), f"excluded task list is unreadable: {excluded_path} ({exc})"
    filtered = set()
    for key in keys:
        app, task_id = key.split("/", 1)
        if task_id in excluded:
            continue
        task_path = Path(
            resolve_task_config(app, task_id, str(repo_root / "evaluation_examples"))
        )
        try:
            if "googledrive" in task_path.read_text(encoding="utf-8").casefold():
                continue
        except OSError as exc:
            return set(), f"task example is unreadable: {task_path} ({exc})"
        filtered.add(key)
    if not filtered:
        return set(), f"active task cohort is empty after filtering: {path}"
    return filtered, None


def _active_task_keys(repo_root: Path, path: Path) -> set[str]:
    """Compatibility wrapper used by small diagnostics/tests."""

    keys, _error = _active_task_keys_checked(repo_root, path)
    return keys


def _cohort_task_keys(repo_root: Path, scope: str) -> tuple[set[str], str, str | None]:
    """Return (keys, provenance, error) for one exact table cohort."""

    expected = EXPECTED_SCOPE_COUNTS.get(scope)
    if expected is None:
        return set(), "unresolved", f"unknown table scope: {scope}"
    if scope == "full":
        keys, error = _active_task_keys_checked(
            repo_root, repo_root / "evaluation_examples" / "test_all.json"
        )
        source = "evaluation_examples/test_all.json"
    else:
        active, error = _active_task_keys_checked(
            repo_root, repo_root / "evaluation_examples" / "test_nogdrive.json"
        )
        source = "evaluation_examples/test_nogdrive.json"
        if error:
            return set(), source, error
        human_path = (
            repo_root / "OSTutorial" / "task_lists" / "tasks_with_human_tutorials.txt"
        )
        try:
            human = {
                line.strip()
                for line in human_path.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            }
        except OSError as exc:
            return set(), str(human_path), f"human task list is unreadable: {exc}"
        if not human:
            return set(), str(human_path), "human task list is empty"
        human &= {key.split("/", 1)[-1] for key in active}
        human -= RECLASSIFIED_AI_TASK_IDS
        if scope in {"human", "same_task"}:
            keys = {key for key in active if key.split("/", 1)[-1] in human}
            source = str(human_path)
        elif scope == "ai":
            tutorial_root = repo_root / "OSTutorial" / "human"
            if not tutorial_root.is_dir():
                return set(), str(tutorial_root), "AI tutorial root is missing"
            ai_ids: set[str] = set()
            for meta_path in sorted(tutorial_root.glob("*/*/meta.json")):
                try:
                    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    return (
                        set(),
                        str(meta_path),
                        f"AI tutorial metadata is unreadable: {exc}",
                    )
                if not isinstance(metadata, dict):
                    return (
                        set(),
                        str(meta_path),
                        "AI tutorial metadata is not an object",
                    )
                if metadata.get("source_type") == "ai_generated" and metadata.get("id"):
                    ai_ids.add(str(metadata["id"]))
            ai_ids |= RECLASSIFIED_AI_TASK_IDS
            keys = {
                key
                for key in active
                if key.split("/", 1)[-1] in ai_ids
                and key.split("/", 1)[-1] not in human
            }
            source = (
                "OSTutorial/human/*/*/meta.json plus explicit reclassified IDs "
                "minus human task IDs"
            )
        else:
            return set(), "unresolved", f"unknown table scope: {scope}"
    if error:
        return set(), source, error
    if len(keys) != expected:
        return (
            set(),
            source,
            f"cohort count is {len(keys)}; expected exactly {expected}",
        )
    return keys, source, None


def _scope_task_keys(repo_root: Path, scope: str) -> tuple[set[str], str]:
    keys, source, _error = _cohort_task_keys(repo_root, scope)
    return keys, source


def _matching_keys(
    scores: Mapping[str, float], expected: set[str], scope: str, category: str
) -> list[str]:
    if expected:
        keys = [key for key in expected if key in scores]
    else:
        keys = list(scores)
    apps = CATEGORY_APPS.get(category)
    if apps is not None:
        keys = [key for key in keys if key.split("/", 1)[0] in apps]
    return sorted(keys)


def _diff(
    a: Mapping[str, Any], b: Mapping[str, Any], keys: Iterable[str] | None = None
) -> list[str]:
    use = keys or FINGERPRINT_KEYS
    return [key for key in use if a.get(key) != b.get(key)]


def _coarse_match(run: Run, cell: CellSpec) -> bool:
    coarse_keys = ("model", "max_steps") + tuple(
        key
        for key in (
            "policy_only",
            "rag_policy",
            "rag_judge",
            "policy_judge",
            "vanilla_policy_judge",
            "rwom",
            "gt_rollout",
        )
        if key in cell.selector
    )
    return all(
        run.fingerprint.get(key) == cell.selector.get(key) for key in coarse_keys
    )


def _reference_match(run: Run, cell: CellSpec) -> bool:
    return _coarse_match(run, cell) and all(
        run.fingerprint.get(key) == value for key, value in cell.selector.items()
    )


def _run_completion(
    run: Run,
    cell: CellSpec,
    expected_keys: set[str],
    expected_count: int | None = None,
) -> dict[str, Any]:
    # Completion is for the table's task cohort, not a category slice.  A
    # category cell still requires all 360 finite task results, then computes
    # its mean from the relevant application keys.  Never fall back to a raw
    # result count when the cohort is missing or malformed.
    required = expected_count or EXPECTED_SCOPE_COUNTS.get(
        cell.scope, cell.expected_count
    )
    invalid_keys = set(run.invalid_results)
    cohort_valid = bool(expected_keys) and len(expected_keys) == required
    finite = len(expected_keys.intersection(run.scores)) if cohort_valid else 0
    invalid = len(expected_keys - set(run.scores)) if cohort_valid else 0
    complete = cohort_valid and finite == required and invalid == 0
    return {
        "required": required,
        "finite": finite,
        "invalid": invalid,
        "complete": complete,
        "cohort_valid": cohort_valid,
        "invalid_result_ids": sorted(invalid_keys.intersection(expected_keys)),
        "expected_source": "resolved task keys; exact cohort count required",
    }


def _aggregate(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"n_runs": 0, "mean": None, "sample_std": None}
    return {
        "n_runs": len(values),
        "mean": statistics.fmean(values),
        "sample_std": statistics.stdev(values) if len(values) >= 2 else None,
    }


def _current_tex_provenance(label: str, latex_root: Path) -> dict[str, Any]:
    """Record TeX provenance only; no manuscript values are parsed here."""

    escaped = re.escape(label)
    matches = []
    if latex_root.is_dir():
        for path in sorted(latex_root.rglob("*.tex")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if re.search(rf"\\label\{{{escaped}\}}", text):
                matches.append(
                    {
                        "path": str(path),
                        "sha256": hashlib.sha256(text.encode()).hexdigest(),
                    }
                )
    return {
        "kind": "provenance/hash-only",
        "status": "label_found" if matches else "missing_label",
        "matches": matches,
    }


def _run_output_provenance(
    run: Run,
    results_root: Path | str,
    *,
    task_keys: Iterable[str] | None = None,
) -> dict[str, Any]:
    root = Path(results_root)
    try:
        relative = run.path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        relative = f"{run.model_dir}/{run.run_id}"
    provenance: dict[str, Any] = {
        "run_id": run.run_id,
        "model_relative_path": relative,
    }
    if task_keys is not None:
        ordered = sorted(set(task_keys))
        if ordered and not set(ordered).difference(run.scores):
            provenance.update(
                {
                    "task_score_sha256": task_score_sha256(run.scores),
                    "behavior_fingerprint_sha256": behavior_fingerprint_sha256(
                        run.fingerprint
                    ),
                }
            )
    return provenance


def audit(
    results_root: Path | str = DEFAULT_RESULTS_ROOT,
    *,
    repo_root: Path | str = PROJECT_ROOT,
    latex_root: Path | str = DEFAULT_LATEX_ROOT,
    task_keys: Mapping[str, Iterable[str]] | None = None,
    cache_path: Path | str | None = None,
    refresh_cache: bool = False,
) -> AuditResult:
    runs, exclusions = load_runs(
        results_root, cache_path=cache_path, refresh_cache=refresh_cache
    )
    repo = Path(repo_root)
    latex = Path(latex_root)
    all_specs = table_specs()
    tables: dict[str, Any] = {}
    for spec in all_specs:
        label = spec["label"]
        scope = spec["scope"]
        expected_count = EXPECTED_SCOPE_COUNTS.get(scope, FULL_COUNT)
        cohort_error: str | None
        if task_keys and scope in task_keys:
            expected_default = set(task_keys[scope])
            expected_source = "caller-provided task keys"
            cohort_error = (
                None
                if len(expected_default) == expected_count
                else f"caller-provided cohort count is {len(expected_default)}; expected exactly {expected_count}"
            )
        elif task_keys and scope == "same_task" and "human" in task_keys:
            expected_default = set(task_keys["human"])
            expected_source = "caller-provided human task keys"
            cohort_error = (
                None
                if len(expected_default) == expected_count
                else f"caller-provided human cohort count is {len(expected_default)}; expected exactly {expected_count}"
            )
        else:
            expected_default, expected_source, cohort_error = _cohort_task_keys(
                repo, scope
            )
        tex_provenance = _current_tex_provenance(label, latex)
        cells = []
        for cell in spec["cells"]:
            expected = set(expected_default)
            reasons: list[str] = []
            # Discovery is intentionally repeated on every audit invocation.
            # Run IDs are only used for deterministic in-memory ordering; the
            # selected IDs below are output provenance, never selectors.
            selector_matches = [
                run
                for run in runs
                if run.finite_count > 0 and _reference_match(run, cell)
            ]
            # Incomplete runs are diagnostics, not configuration evidence:
            # they must not create a false fingerprint ambiguity.
            candidates = [
                run
                for run in selector_matches
                if _run_completion(run, cell, expected, expected_count)["complete"]
            ]
            groups: dict[str, list[Run]] = {}
            for run in candidates:
                groups.setdefault(fingerprint_hash(run.fingerprint), []).append(run)
            target: Mapping[str, Any] | None = None
            if len(groups) > 1:
                reasons.append(
                    "selector matches multiple behavior fingerprints; "
                    "refine the table selector before aggregating: "
                    + ", ".join(sorted(groups))
                )
            elif groups:
                target = dict(next(iter(groups.values()))[0].fingerprint)
            provenance: dict[str, Any] = {
                "kind": "selector",
                "selector": dict(cell.selector),
                "selector_match_count": len(selector_matches),
                "completed_match_count": len(candidates),
                "tutorial_input": cell.tutorial_input,
                "candidate_fingerprint_count": len(groups),
            }

            exact = (
                groups.get(fingerprint_hash(target), []) if target is not None else []
            )
            run_rows = []
            run_means = []
            for run in sorted(exact, key=lambda item: item.run_id):
                completion = _run_completion(run, cell, expected, expected_count)
                keys = _matching_keys(run.scores, expected, cell.scope, cell.category)
                mean = (
                    statistics.fmean([run.scores[key] for key in keys])
                    if completion["complete"] and keys
                    else None
                )
                if mean is not None:
                    run_means.append(mean)
                run_rows.append(
                    {
                        **_run_output_provenance(
                            run,
                            results_root,
                            task_keys=expected,
                        ),
                        "completion": completion,
                        "mean": mean,
                    }
                )
            if cohort_error:
                reasons.append(cohort_error)
            if target is None and not groups:
                reasons.append("no completed run matches the configuration selector")
            selected_count = sum(1 for row in run_rows if row["completion"]["complete"])
            if len(groups) > 1:
                status = "unresolved"
            elif selected_count:
                status = "complete" if not cohort_error else "incomplete"
            elif selector_matches:
                status = "incomplete"
                reasons.append(
                    "matching runs exist but none has the complete task cohort"
                )
            else:
                status = "unresolved"
            complete = status == "complete"
            cells.append(
                {
                    "cell_id": cell.cell_id,
                    "requested": {
                        "model": cell.model,
                        "max_steps": cell.max_steps,
                        "method": cell.method,
                        "category": cell.category,
                        "scope": cell.scope,
                        "source": cell.source,
                        "tutorial_input": cell.tutorial_input,
                        "expected_count": cell.expected_count,
                    },
                    "fingerprint": target,
                    "fingerprint_hash": fingerprint_hash(target) if target else None,
                    "provenance": provenance,
                    "included_run_ids": [
                        row["run_id"]
                        for row in run_rows
                        if row["completion"]["complete"]
                    ],
                    "included_runs": [
                        {
                            key: row[key]
                            for key in (
                                "run_id",
                                "model_relative_path",
                                "task_score_sha256",
                                "behavior_fingerprint_sha256",
                            )
                        }
                        for row in run_rows
                        if row["completion"]["complete"]
                    ],
                    "completion": {
                        "expected_source": expected_source,
                        "expected_task_count": expected_count,
                        "cohort_error": cohort_error,
                        "runs": run_rows,
                        "complete": complete,
                    },
                    "run_means": run_means,
                    "aggregate": _aggregate(run_means),
                    "current_tex_provenance": tex_provenance,
                    "status": status,
                    "reasons": sorted(set(reasons)),
                }
            )
        tables[label] = {
            "scope": scope,
            "cohort": {
                "source": expected_source,
                "expected_count": expected_count,
                "resolved_count": len(expected_default),
                "error": cohort_error,
            },
            "cells": cells,
            "fingerprints": sorted(
                {cell["fingerprint_hash"] for cell in cells if cell["fingerprint_hash"]}
            ),
            "complete": all(cell["status"] == "complete" for cell in cells),
            "current_tex_provenance": tex_provenance,
        }
    manifest = {
        "schema_version": 1,
        "results_root": str(Path(results_root)),
        "tables": tables,
        # Keep only aggregate exclusion diagnostics.  A manifest is safe to
        # persist and share; it must not become a run-ID allowlist.
        "run_exclusions": {
            reason: sum(1 for item in exclusions if item.get("reason") == reason)
            for reason in sorted({item.get("reason", "unknown") for item in exclusions})
        },
        "current_tex_provenance": {
            label: tables[label]["current_tex_provenance"] for label in TABLE_LABELS
        },
    }
    return AuditResult(manifest)


_CATEGORY_COLUMNS = ("overall", "OS", "Office", "Daily", "Professional", "Workflow")


def _cell_key(
    model: str,
    step: int,
    method: str,
    *,
    category: str = "overall",
    source: str | None = None,
) -> str:
    key = f"{model}|{step}|{method}|{category}"
    return f"{key}|{source}" if source else key


def _run_count_text(cells: Iterable[Mapping[str, Any]]) -> str:
    counts = sorted(
        {
            int(cell["aggregate"]["n_runs"])
            for cell in cells
            if isinstance(cell.get("aggregate"), Mapping)
            and int(cell["aggregate"].get("n_runs", 0)) > 0
        }
    )
    if not counts:
        return "--"
    return str(counts[0]) if len(counts) == 1 else f"{counts[0]}--{counts[-1]}"


def _ablation_run_text(cells: Iterable[Mapping[str, Any]]) -> str:
    run_counts = []
    for cell in cells:
        aggregate = cell.get("aggregate")
        requested = cell.get("requested")
        if not isinstance(aggregate, Mapping) or not isinstance(requested, Mapping):
            continue
        try:
            n_runs = int(aggregate["n_runs"])
            model = str(requested["model"])
            step = int(requested["max_steps"])
            method = str(requested["method"])
        except (KeyError, TypeError, ValueError):
            continue
        if n_runs > 0:
            run_counts.append((n_runs, model, step, method))
    if not run_counts:
        return "no completed runs"
    counts = Counter(item[0] for item in run_counts)
    if len(counts) == 1:
        return f"{run_counts[0][0]} completed runs"
    common_count = counts.most_common(1)[0][0]
    exceptions = "; ".join(
        f"{model.removesuffix('-AWQ').removesuffix('-Instruct')} at {step} steps, "
        f"{METHOD_LABELS.get(method, method)}: {n_runs} completed runs"
        for n_runs, model, step, method in run_counts
        if n_runs != common_count
    )
    return f"{common_count} completed runs for all other cells; {exceptions}"


def _validate_render_cell(
    label: str, cell: Mapping[str, Any], *, allow_unresolved: bool = False
) -> None:
    if cell.get("status") != "complete":
        if allow_unresolved and cell.get("status") in {"unresolved", "incomplete"}:
            return
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} is "
            f"{cell.get('status', 'missing')}"
        )
    completion = cell.get("completion")
    if not isinstance(completion, Mapping) or completion.get("complete") is not True:
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} has incomplete audit completion"
        )
    if completion.get("cohort_error"):
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} has an invalid task cohort"
        )
    provenance = cell.get("provenance")
    if not isinstance(provenance, Mapping) or provenance.get("kind") != "selector":
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} lacks selector provenance"
        )
    aggregate = cell.get("aggregate")
    if not isinstance(aggregate, Mapping):
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} has no aggregate"
        )
    try:
        n_runs = int(aggregate["n_runs"])
        mean = float(aggregate["mean"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} has invalid aggregate"
        ) from exc
    if n_runs < 1 or not math.isfinite(mean) or not 0 <= mean <= 1:
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} has invalid aggregate values"
        )
    std = aggregate.get("sample_std")
    if std is not None and (
        not isinstance(std, (int, float)) or not math.isfinite(float(std)) or std < 0
    ):
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} has invalid sample standard deviation"
        )
    run_means = cell.get("run_means")
    if not isinstance(run_means, list) or len(run_means) != n_runs:
        raise RuntimeError(
            f"table {label} cell {cell.get('cell_id', '<unknown>')} has inconsistent run count"
        )


def _render_context(
    manifest: Mapping[str, Any],
    labels: Sequence[str],
    *,
    allow_unresolved: bool = False,
) -> dict[str, tuple[dict[str, Any], dict[str, Any], int]]:
    tables = manifest.get("tables")
    if not isinstance(tables, Mapping):
        raise RuntimeError("render manifest has no tables")
    specs = {spec["label"]: spec for spec in table_specs()}
    context: dict[str, tuple[dict[str, Any], dict[str, Any], int]] = {}
    for label in labels:
        if label not in TABLE_LABELS:
            raise RuntimeError(f"unknown table label: {label}")
        spec = specs[label]
        table = tables.get(label)
        if not isinstance(table, Mapping):
            raise RuntimeError(f"render manifest is missing table {label}")
        if not allow_unresolved and table.get("complete") is not True:
            raise RuntimeError(f"table {label} is not complete in audit manifest")
        actual = table.get("cells")
        if not isinstance(actual, list):
            raise RuntimeError(f"table {label} has no audited cells")
        by_id: dict[str, dict[str, Any]] = {}
        for cell in actual:
            if not isinstance(cell, Mapping) or not isinstance(
                cell.get("cell_id"), str
            ):
                raise RuntimeError(f"table {label} has malformed audited cell")
            if cell["cell_id"] in by_id:
                raise RuntimeError(
                    f"table {label} has duplicate cell {cell['cell_id']}"
                )
            by_id[cell["cell_id"]] = dict(cell)
        for expected in spec["cells"]:
            cell = by_id.get(expected.cell_id)
            if cell is None:
                raise RuntimeError(f"table {label} is missing cell {expected.cell_id}")
            _validate_render_cell(label, cell, allow_unresolved=allow_unresolved)
        cohort = table.get("cohort")
        if not isinstance(cohort, Mapping):
            raise RuntimeError(f"table {label} has no audited task cohort")
        try:
            task_count = int(cohort["resolved_count"])
            expected_count = int(cohort["expected_count"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(
                f"table {label} has invalid audited task cohort"
            ) from exc
        if (not allow_unresolved and task_count < 1) or task_count != expected_count:
            raise RuntimeError(f"table {label} has incomplete audited task cohort")
        context[label] = (by_id, table, task_count)
    return context


def _load_statistics_report(
    report: Mapping[str, Any] | Path | str,
) -> Mapping[str, Any]:
    if isinstance(report, Mapping):
        return report
    try:
        value = json.loads(Path(report).read_text(encoding="utf-8"))
    except (OSError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot read statistics report: {exc}") from exc
    if not isinstance(value, Mapping):
        raise RuntimeError("statistics report must be a JSON object")
    return value


def _validate_statistics_report(
    report: Mapping[str, Any],
    manifest: Mapping[str, Any],
) -> None:
    if report.get("schema_version") != STATISTICS_SCHEMA_VERSION:
        raise RuntimeError("statistics report has an unsupported schema version")
    if report.get("analysis") != STATISTICS_ANALYSIS:
        raise RuntimeError("statistics report analysis type does not match")
    config = report.get("config")
    provenance = report.get("provenance")
    tables = report.get("tables")
    if not isinstance(config, Mapping) or not isinstance(provenance, Mapping):
        raise RuntimeError("statistics report lacks config or provenance")
    if tuple(config.get("tables", ())) != STATISTICS_TABLES:
        raise RuntimeError("statistics report table configuration does not match")
    if config.get("ours_method") != "rag_policy_judge":
        raise RuntimeError("statistics report RAG-PJ configuration does not match")
    if tuple(config.get("comparators", ())) != STATISTICS_COMPARATOR_METHODS:
        raise RuntimeError("statistics report comparator configuration does not match")
    if config.get("replicates") != STATISTICS_REPLICATES:
        raise RuntimeError("statistics report must use 100000 replicates")
    if config.get("seed") != STATISTICS_SEED:
        raise RuntimeError("statistics report seed does not match")
    if config.get("expected_comparisons_per_table") != STATISTICS_COMPARISONS:
        raise RuntimeError("statistics report comparison family does not match")
    try:
        margin_pp = float(config["margin_pp"])
        alpha = float(config["alpha"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("statistics report has invalid margin or alpha") from exc
    if not math.isclose(margin_pp, STATISTICS_MARGIN_PP, abs_tol=1e-12):
        raise RuntimeError("statistics report margin does not match")
    if not math.isclose(alpha, STATISTICS_ALPHA, abs_tol=1e-12):
        raise RuntimeError("statistics report alpha does not match")
    if provenance.get("statistics_manifest_sha256") != statistics_manifest_sha256(
        manifest
    ):
        raise RuntimeError("statistics report analysis-input hash does not match")
    if not isinstance(tables, Mapping):
        raise RuntimeError("statistics report has no table results")
    manifest_tables = manifest.get("tables")
    if not isinstance(manifest_tables, Mapping):
        raise RuntimeError("audit manifest has no tables")

    def probability(value: Any) -> bool:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
            and 0 <= float(value) <= 1
        )

    def positive_integer(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value > 0

    def hash_value(value: Any) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 64
            and all(character in "0123456789abcdef" for character in value)
        )

    def cell_key(cell: Mapping[str, Any], label: str) -> tuple[str, int, str]:
        requested = cell.get("requested")
        if not isinstance(requested, Mapping):
            raise RuntimeError(
                f"audit manifest {label} has a cell without requested configuration"
            )
        model = requested.get("model")
        steps = requested.get("max_steps")
        method = requested.get("method")
        if (
            not isinstance(model, str)
            or not isinstance(steps, int)
            or isinstance(steps, bool)
            or not isinstance(method, str)
        ):
            raise RuntimeError(
                f"audit manifest {label} has an invalid requested configuration"
            )
        return model, steps, method

    def run_projection(
        selected_run: Any,
        *,
        label: str,
        role: str,
    ) -> dict[str, str]:
        if not isinstance(selected_run, Mapping):
            raise RuntimeError(f"statistics report {label} {role} run is malformed")
        projection = {
            key: selected_run.get(key)
            for key in (
                "run_id",
                "model_relative_path",
                "task_score_sha256",
                "behavior_fingerprint_sha256",
            )
        }
        if (
            not isinstance(projection["run_id"], str)
            or not projection["run_id"]
            or not isinstance(projection["model_relative_path"], str)
            or not projection["model_relative_path"]
            or not hash_value(projection["task_score_sha256"])
            or not hash_value(projection["behavior_fingerprint_sha256"])
        ):
            raise RuntimeError(
                f"statistics report {label} {role} run has invalid provenance"
            )
        return projection  # type: ignore[return-value]

    def manifest_cell_data(
        cell: Mapping[str, Any],
        *,
        label: str,
        key: tuple[str, int, str],
    ) -> tuple[float, list[dict[str, str]]]:
        if cell.get("status") != "complete":
            raise RuntimeError(f"statistics report {label} cell {key} is not complete")
        completion = cell.get("completion")
        if (
            not isinstance(completion, Mapping)
            or completion.get("complete") is not True
        ):
            raise RuntimeError(
                f"statistics report {label} cell {key} lacks complete provenance"
            )
        if completion.get("cohort_error"):
            raise RuntimeError(
                f"statistics report {label} cell {key} has a cohort error"
            )
        aggregate = cell.get("aggregate")
        included_runs = cell.get("included_runs")
        included_ids = cell.get("included_run_ids")
        if not isinstance(aggregate, Mapping):
            raise RuntimeError(f"statistics report {label} cell {key} has no aggregate")
        if not isinstance(included_runs, list) or not isinstance(included_ids, list):
            raise RuntimeError(
                f"statistics report {label} cell {key} lacks selected runs"
            )
        aggregate_count = aggregate.get("n_runs")
        aggregate_mean = aggregate.get("mean")
        if not positive_integer(aggregate_count):
            raise RuntimeError(
                f"statistics report {label} cell {key} has invalid aggregate run count"
            )
        if not isinstance(aggregate_mean, (int, float)) or isinstance(
            aggregate_mean, bool
        ):
            raise RuntimeError(
                f"statistics report {label} cell {key} has invalid aggregate mean"
            )
        aggregate_mean = float(aggregate_mean)
        if not math.isfinite(aggregate_mean):
            raise RuntimeError(
                f"statistics report {label} cell {key} has non-finite aggregate mean"
            )
        if (
            len(included_runs) != aggregate_count
            or len(included_ids) != aggregate_count
        ):
            raise RuntimeError(
                f"statistics report {label} cell {key} has inconsistent run counts"
            )
        if any(not isinstance(run_id, str) or not run_id for run_id in included_ids):
            raise RuntimeError(
                f"statistics report {label} cell {key} has invalid run IDs"
            )
        projections = [
            run_projection(run, label=label, role=f"manifest cell {key}")
            for run in included_runs
        ]
        if included_ids != [run["run_id"] for run in projections]:
            raise RuntimeError(
                f"statistics report {label} cell {key} has inconsistent run IDs"
            )
        return aggregate_mean, projections

    for label in STATISTICS_TABLES:
        table = tables.get(label)
        if not isinstance(table, Mapping):
            raise RuntimeError(f"statistics report is missing {label}")
        manifest_table = manifest_tables.get(label)
        if not isinstance(manifest_table, Mapping):
            raise RuntimeError(f"audit manifest is missing {label}")
        manifest_cohort = manifest_table.get("cohort")
        if not isinstance(manifest_cohort, Mapping):
            raise RuntimeError(f"audit manifest {label} has no cohort")
        try:
            expected_task_count = int(manifest_cohort["resolved_count"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"audit manifest {label} has an invalid cohort") from exc
        manifest_cells = manifest_table.get("cells")
        if not isinstance(manifest_cells, list):
            raise RuntimeError(f"audit manifest {label} has no cells")
        manifest_by_configuration: dict[tuple[str, int, str], Mapping[str, Any]] = {}
        for manifest_cell in manifest_cells:
            if not isinstance(manifest_cell, Mapping):
                raise RuntimeError(f"audit manifest {label} has a malformed cell")
            configuration = cell_key(manifest_cell, label)
            if configuration in manifest_by_configuration:
                raise RuntimeError(
                    f"audit manifest {label} has duplicate cell {configuration}"
                )
            manifest_by_configuration[configuration] = manifest_cell
        task_ids = table.get("task_ids")
        valid_task_ids = isinstance(task_ids, list) and all(
            isinstance(task_id, str) and task_id for task_id in task_ids
        )
        if (
            not valid_task_ids
            or len(task_ids) != expected_task_count
            or len(set(task_ids)) != len(task_ids)
            or table.get("n_tasks") != expected_task_count
        ):
            raise RuntimeError(f"statistics report {label} has an invalid task cohort")
        strata = table.get("application_strata")
        if (
            not isinstance(strata, Mapping)
            or not strata
            or any(
                not isinstance(value, int) or isinstance(value, bool) or value <= 0
                for value in strata.values()
            )
            or sum(strata.values()) != expected_task_count
        ):
            raise RuntimeError(
                f"statistics report {label} has invalid application strata"
            )
        comparisons = table.get("comparisons")
        if (
            not isinstance(comparisons, list)
            or len(comparisons) != STATISTICS_COMPARISONS
        ):
            raise RuntimeError(
                f"statistics report {label} has the wrong comparison list"
            )
        if table.get("n_comparisons") != len(comparisons):
            raise RuntimeError(
                f"statistics report {label} has an inconsistent comparison count"
            )
        seen_configurations: set[tuple[str, int, str]] = set()
        for comparison in comparisons:
            if not isinstance(comparison, Mapping):
                raise RuntimeError(
                    f"statistics report {label} has a malformed comparison"
                )
            try:
                model = comparison["model"]
                steps = comparison["max_steps"]
                method = comparison["baseline_method"]
                configuration = (model, steps, method)
            except KeyError as exc:
                raise RuntimeError(
                    f"statistics report {label} has an incomplete configuration"
                ) from exc
            if (
                not isinstance(model, str)
                or not isinstance(steps, int)
                or isinstance(steps, bool)
                or not isinstance(method, str)
                or configuration not in STATISTICS_EXPECTED_COMPARISONS
            ):
                raise RuntimeError(
                    f"statistics report {label} has an unexpected comparison configuration"
                )
            if configuration in seen_configurations:
                raise RuntimeError(
                    f"statistics report {label} has duplicate comparison configurations"
                )
            seen_configurations.add(configuration)
            if comparison.get("n_tasks") != expected_task_count:
                raise RuntimeError(
                    f"statistics report {label} comparison has the wrong task count"
                )
            ours_key = (model, steps, "rag_policy_judge")
            baseline_key = (model, steps, method)
            ours_cell = manifest_by_configuration.get(ours_key)
            baseline_cell = manifest_by_configuration.get(baseline_key)
            if ours_cell is None or baseline_cell is None:
                raise RuntimeError(
                    f"statistics report {label} comparison {configuration} lacks complete manifest cells"
                )
            ours_mean, expected_ours_runs = manifest_cell_data(
                ours_cell, label=label, key=ours_key
            )
            baseline_mean, expected_baseline_runs = manifest_cell_data(
                baseline_cell, label=label, key=baseline_key
            )
            run_counts = comparison.get("n_runs")
            if not isinstance(run_counts, Mapping):
                raise RuntimeError(
                    f"statistics report {label} comparison has no run counts"
                )
            try:
                ours_count = run_counts["rag_policy_judge"]
                baseline_count = run_counts["baseline"]
            except KeyError as exc:
                raise RuntimeError(
                    f"statistics report {label} comparison has invalid run counts"
                ) from exc
            for run_key in ("rag_policy_judge", "baseline"):
                if not positive_integer(run_counts.get(run_key)):
                    raise RuntimeError(
                        f"statistics report {label} comparison has invalid run counts"
                    )
            for run_key, count in (
                ("ours_runs", ours_count),
                ("baseline_runs", baseline_count),
            ):
                selected_runs = comparison.get(run_key)
                if not isinstance(selected_runs, list) or len(selected_runs) != count:
                    raise RuntimeError(
                        f"statistics report {label} comparison has inconsistent runs"
                    )
                seen_paths: set[str] = set()
                selected_projections = [
                    run_projection(run, label=label, role=run_key)
                    for run in selected_runs
                ]
                for selected_run in selected_projections:
                    path = selected_run["model_relative_path"]
                    if path in seen_paths:
                        raise RuntimeError(
                            f"statistics report {label} comparison repeats a run path"
                        )
                    seen_paths.add(path)
                expected_runs = (
                    expected_ours_runs
                    if run_key == "ours_runs"
                    else expected_baseline_runs
                )
                expected_count = len(expected_runs)
                if count != expected_count:
                    raise RuntimeError(
                        f"statistics report {label} comparison {run_key} count does not match manifest"
                    )
                if selected_projections != expected_runs:
                    raise RuntimeError(
                        f"statistics report {label} comparison {run_key} does not match manifest selected runs"
                    )
            p_values = comparison.get("p_values")
            if not isinstance(p_values, Mapping) or any(
                not probability(p_values.get(name))
                for name in (
                    "comparator_better_raw",
                    "comparator_better_holm",
                    "tost_raw",
                    "tost_holm",
                    "tost_lower_raw",
                    "tost_upper_raw",
                )
            ):
                raise RuntimeError(
                    f"statistics report {label} comparison has invalid p-values"
                )
            if not math.isclose(
                float(p_values["tost_raw"]),
                max(
                    float(p_values["tost_lower_raw"]), float(p_values["tost_upper_raw"])
                ),
                rel_tol=0.0,
                abs_tol=1e-12,
            ):
                raise RuntimeError(
                    f"statistics report {label} comparison has inconsistent TOST raw p-value"
                )
            effect = comparison.get("effect")
            try:
                effect_value = float(effect["mean_difference"])
                effect_value_pp = float(effect["mean_difference_pp"])
            except (KeyError, TypeError, ValueError):
                effect_value = math.nan
                effect_value_pp = math.nan
            expected_effect = ours_mean - baseline_mean
            if (
                not isinstance(effect, Mapping)
                or effect.get("definition") != "D = RAG-PJ - baseline"
                or not math.isfinite(effect_value)
                or not math.isfinite(effect_value_pp)
                or not math.isclose(
                    effect_value, expected_effect, rel_tol=0.0, abs_tol=1e-12
                )
                or not math.isclose(
                    effect_value_pp, expected_effect * 100.0, rel_tol=0.0, abs_tol=1e-10
                )
            ):
                raise RuntimeError(
                    f"statistics report {label} comparison has invalid effect"
                )
            decisions = comparison.get("decisions")
            if not isinstance(decisions, Mapping):
                raise RuntimeError(
                    f"statistics report {label} comparison has no decisions"
                )
            better_decision = decisions.get("comparator_better_significant")
            tost_decision = decisions.get("within_margin_tost")
            if not isinstance(better_decision, bool) or not isinstance(
                tost_decision, bool
            ):
                raise RuntimeError(
                    f"statistics report {label} comparison has invalid decisions"
                )
        if seen_configurations != STATISTICS_EXPECTED_COMPARISONS:
            raise RuntimeError(
                f"statistics report {label} does not cover the expected comparisons"
            )
        by_configuration = {
            (
                comparison["model"],
                comparison["max_steps"],
                comparison["baseline_method"],
            ): comparison
            for comparison in comparisons
        }
        ordered_comparisons = [
            by_configuration[configuration]
            for configuration in STATISTICS_EXPECTED_COMPARISON_ORDER
        ]
        expected_better_holm = _holm_adjusted(
            [
                float(item["p_values"]["comparator_better_raw"])
                for item in ordered_comparisons
            ]
        )
        expected_tost_holm = _holm_adjusted(
            [float(item["p_values"]["tost_raw"]) for item in ordered_comparisons]
        )
        better_count = 0
        tost_count = 0
        for comparison, expected_better, expected_tost in zip(
            ordered_comparisons, expected_better_holm, expected_tost_holm
        ):
            p_values = comparison["p_values"]
            if not math.isclose(
                float(p_values["comparator_better_holm"]),
                expected_better,
                rel_tol=0.0,
                abs_tol=1e-12,
            ) or not math.isclose(
                float(p_values["tost_holm"]),
                expected_tost,
                rel_tol=0.0,
                abs_tol=1e-12,
            ):
                raise RuntimeError(
                    f"statistics report {label} has incorrect Holm-adjusted p-values"
                )
            decisions = comparison["decisions"]
            better_decision = decisions["comparator_better_significant"]
            tost_decision = decisions["within_margin_tost"]
            if better_decision != (expected_better < alpha):
                raise RuntimeError(
                    f"statistics report {label} comparator decision disagrees with Holm p-value"
                )
            if tost_decision != (expected_tost < alpha):
                raise RuntimeError(
                    f"statistics report {label} TOST decision disagrees with Holm p-value"
                )
            better_count += int(better_decision)
            tost_count += int(tost_decision)
        summary = table.get("summary")
        if not isinstance(summary, Mapping):
            raise RuntimeError(f"statistics report {label} has no summary")
        if summary.get("n_comparator_better_significant") != better_count:
            raise RuntimeError(
                f"statistics report {label} has an inconsistent comparator count"
            )
        if summary.get("n_within_margin_tost") != tost_count:
            raise RuntimeError(
                f"statistics report {label} has an inconsistent TOST count"
            )
        if summary.get("no_comparator_better_significant") is not (better_count == 0):
            raise RuntimeError(
                f"statistics report {label} has an inconsistent comparator decision summary"
            )
        if better_count != 0:
            raise RuntimeError(
                f"statistics report {label} has comparator-better decisions"
            )


def _render_cell(cell: Mapping[str, Any]) -> str:
    if cell.get("status") != "complete":
        return "--"
    aggregate = cell["aggregate"]
    mean = f"{float(aggregate['mean']) * 100:.1f}"
    std = aggregate.get("sample_std")
    uncertainty = "" if std is None else f"{float(std) * 100:.1f}"
    return rf"\res{{{mean}}}{{{uncertainty}}}"


def _lookup(
    cells: Mapping[str, Mapping[str, Any]],
    model: str,
    step: int,
    method: str,
    *,
    category: str = "overall",
    source: str | None = None,
) -> Mapping[str, Any]:
    key = _cell_key(model, step, method, category=category, source=source)
    try:
        return cells[key]
    except KeyError as exc:
        raise RuntimeError(f"render template requested unknown cell {key}") from exc


def _wide_row(
    cells: Mapping[str, Mapping[str, Any]],
    index: int,
    label: str,
    method: str,
    *,
    source: str | None = None,
    bold: bool = False,
    anchor: str | None = None,
) -> str:
    values = [
        _render_cell(_lookup(cells, model, step, method, source=source))
        for model in MODELS
        for step in STEPS
    ]
    index_cell = (
        rf"\hypertarget{{{anchor}}}{{\texttt{{{index}}}}}"
        if anchor
        else rf"\texttt{{{index}}}"
    )
    return rf"{{\tiny{index_cell}}}&{label} & " + " & ".join(values) + r" \\"


def _wide_table(
    label: str,
    cells: Mapping[str, Mapping[str, Any]],
    task_count: int,
    *,
    source: str | None = None,
    statistics_valid: bool = False,
) -> str:
    rag_pj_label = (
        r"\quad RAG-PJ (Ours)"
        if label == "tab:res"
        else r"\quad \ours (Ours)"
    )
    gt_h3_rows = (
        [_wide_row(cells, 13, r"\quad $H{=}3$", "gt_h3", source=source)]
        if label in {"tab:res", "tab:res-human-written", "tab:res-ai-generated"}
        else []
    )
    rows = [
        r"% !TEX root = ../../main.tex",
        r"\begin{table*}[t]",
        r"\centering",
        r"\small",
        r"\setlength{\tabcolsep}{10pt}",
        r"\renewcommand{\arraystretch}{1.15}",
        r"\renewcommand{\res}[2]{#1\%\if\relax\detokenize{#2}\relax\else{\small\,${\pm}$#2\%}\fi}",
        "",
        r"\begin{tabular}{clcccc}",
        r"\toprule",
        r"&\multicolumn{1}{c}{\multirow{2}{*}{\textbf{Method}}} & \multicolumn{2}{c}{\textbf{Qwen3-VL-8B}} & \multicolumn{2}{c}{\textbf{Qwen3-VL-32B}} \\",
        r"\cmidrule(lr){3-4} \cmidrule(lr){5-6}",
        r"\#&& \textbf{\scriptsize 15 steps} & \textbf{\scriptsize 50 steps} & \textbf{\scriptsize 15 steps} & \textbf{\scriptsize 50 steps} \\",
        r"\midrule",
        r"\multicolumn{6}{>{\columncolor{gray!15}}l}{\textit{Policy only}} \\",
        _wide_row(cells, 1, r"\quad Policy Only", "policy_only", source=source),
        _wide_row(cells, 2, r"\quad \quad+ RAG", "policy_only_rag", source=source),
        r"\midrule",
        r"\multicolumn{6}{>{\columncolor{gray!15}}l}{\textit{Policy + Judge}} \\",
        _wide_row(
            cells, 3, r"\quad Policy + Judge (GTA-1)", "policy_judge", source=source
        ),
        _wide_row(cells, 4, rag_pj_label, "rag_policy_judge", source=source, bold=True),
        r"\midrule",
        r"\multicolumn{6}{>{\columncolor{gray!15}}l}{\textit{Policy + RAG Judge + Text-based rollout (R-WoM \citet{r_wom})}} \\",
        _wide_row(cells, 5, r"\quad R-WoM $H{=}1$", "rwom_h1", source=source),
        _wide_row(cells, 6, r"\quad R-WoM $H{=}2$", "rwom_h2", source=source),
        _wide_row(cells, 7, r"\quad R-WoM $H{=}3$", "rwom_h3", source=source),
        r"\addlinespace[2pt]",
        _wide_row(
            cells, 8, r"\quad +Policy RAG $H{=}1$", "rwom_h1_rag_policy", source=source
        ),
        _wide_row(
            cells, 9, r"\quad +Policy RAG $H{=}2$", "rwom_h2_rag_policy", source=source
        ),
        _wide_row(
            cells, 10, r"\quad +Policy RAG $H{=}3$", "rwom_h3_rag_policy", source=source
        ),
        r"\midrule",
        r"\multicolumn{6}{>{\columncolor{gray!15}}l}{\textit{RAG Policy + RAG Judge + Ground-truth visual rollout}} \\",
        _wide_row(cells, 11, r"\quad $H{=}1$", "gt_h1", source=source),
        _wide_row(cells, 12, r"\quad $H{=}2$", "gt_h2", source=source),
        *gt_h3_rows,
        r"\bottomrule",
        r"\end{tabular}",
        "",
    ]
    run_text = _run_count_text(cells.values())
    if label == "tab:res":
        tutorial_text = "OSWorld-Tutorial tasks"
        caption = (
            rf"Success rate of RAG-PJ (Ours) and baselines on {task_count} {tutorial_text}, "
            rf"at 15 and 50 steps. Mean $\pm$ sample std. over "
            rf"{run_text} completed runs per reported configuration; incomplete configurations are shown as ``--''. "
            r"``RAG'' indicates tutorial use. "
            + (
                r"No completed R-WoM or GT rollout baseline significantly outperformed RAG-PJ"
                r"\protect\footnotemark[\value{footnote}]."
                if statistics_valid
                else ""
            )
        )
    elif label == "tab:res-human-written":
        caption = (
            rf"Success rate of \ours and other baselines on the {task_count} OSWorld-Tutorial tasks "
            r"with \textbf{human-verified online tutorials}, over maximum runtimes of 15 and 50 steps. "
            rf"Results are mean $\pm$ sample std. across {run_text} completed runs. "
            r"``RAG'' indicates tutorial use."
        )
    else:
        caption = (
            rf"Success rate of \ours and other baselines on the {task_count} OSWorld-Tutorial tasks "
            r"with \textbf{AI-generated tutorials} from \texttt{tutorial\_osworld} over maximum runtimes "
            rf"of 15 and 50 steps. Results are mean $\pm$ sample std. across {run_text} "
            r"completed runs. ``RAG'' indicates tutorial use."
        )
    caption_command = (
        rf"\caption[Success rate of RAG-PJ (Ours) and baselines on {task_count} OSWorld-Tutorial tasks.]{{{caption}}}"
        if label == "tab:res"
        else rf"\caption{{{caption}}}"
    )
    if label == "tab:res" and statistics_valid:
        rows.append(r"\refstepcounter{footnote}")
    rows.extend([caption_command, rf"\label{{{label}}}", r"\end{table*}"])
    if label == "tab:res" and statistics_valid:
        rows.append(
            r"\footnotetext[\value{footnote}]{Statistical comparisons use a one-sided paired, "
            r"application-stratified hierarchical bootstrap on mean success-rate "
            r"differences, with $D$ denoting RAG-PJ minus baseline; tasks are "
            r"paired by ID, runs are resampled independently within each method, "
            r"and 100{,}000 replicates are used. The one-sided comparator-better "
            r"test and $\pm5$ percentage-point TOST p-values are Holm-adjusted "
            r"over 32 completed comparisons within each table at $\alpha=.05$.}"
        )
    return "\n".join(rows) + "\n"


def _ablation_table(cells: Mapping[str, Mapping[str, Any]], task_count: int) -> str:
    rows = [
        r"% !TEX root = ../../main.tex",
        r"\begin{table}[t]",
        r"\centering",
        r"\small",
        r"\setlength{\tabcolsep}{3pt}",
        r"\renewcommand{\arraystretch}{1.15}",
        r"\renewcommand{\res}[2]{#1\if\relax\detokenize{#2}\relax\else{\scriptsize\,${\pm}$#2}\fi}",
        "",
        r"\resizebox{\columnwidth}{!}{%",
        r"\begin{tabular}{clcccc}",
        r"\toprule",
        r"&\multicolumn{1}{c}{\multirow{2}{*}{\textbf{Method}}} & \multicolumn{2}{c}{\textbf{Qwen3-VL-8B}} & \multicolumn{2}{c}{\textbf{Qwen3-VL-32B}} \\",
        r"\cmidrule(lr){3-4} \cmidrule(lr){5-6}",
        r"\#&& \textbf{15 steps} & \textbf{50 steps} & \textbf{15 steps} & \textbf{50 steps} \\",
        r"\midrule",
    ]
    methods = (
        (1, r"\quad Policy + Judge (GTA-1)", "policy_judge", False),
        (2, r"\quad Policy + RAG Judge", "policy_rag_judge", False),
        (3, r"\quad RAG Policy + Judge", "rag_policy_judge_only", False),
        (
            4,
            r"\quad RAG-PJ (Ours)",
            "rag_policy_judge",
            True,
        ),
    )
    for index, method_label, method, bold in methods:
        rows.append(
            _wide_row(
                cells,
                index,
                method_label,
                method,
                bold=bold,
                anchor="tab:ablation-row-2" if index == 2 else None,
            )
        )
    rows.extend(
        [
            r"\bottomrule",
            r"\end{tabular}%",
            r"}",
            "",
            rf"\caption{{Success rate (\%) by where tutorials are used in the policy--judge pipeline on {task_count} OSWorld-Tutorial tasks (mean $\pm$ sample std. across {_ablation_run_text(cells.values())}). Bold marks the best performance, achieved when tutorials are used in both the policy and the judge.}}",
            r"\label{tab:ablation}",
            r"\end{table}",
        ]
    )
    return "\n".join(rows) + "\n"


def _category_table(cells: Mapping[str, Mapping[str, Any]], task_count: int) -> str:
    rows = [
        r"% !TEX root = ../../main.tex",
        r"\begin{table*}[t]",
        r"\centering",
        r"\small",
        r"\setlength{\tabcolsep}{6pt}",
        r"\renewcommand{\arraystretch}{1.15}",
        r"\renewcommand{\res}[2]{#1\%\if\relax\detokenize{#2}\relax\else{\small\,${\pm}$#2\%}\fi}",
        "",
        r"\resizebox{0.95\textwidth}{!}{%",
        r"\begin{tabular}{clcccccc}",
        r"\toprule",
        r"&\multicolumn{1}{c}{\multirow{2}{*}{\textbf{Method}}} & \multicolumn{6}{c}{\textbf{Qwen3-VL-32B}} \\",
        r"\cmidrule(lr){3-8}",
        r"\#&& \textbf{Overall} & \textbf{OS} & \textbf{Office} & \textbf{Daily} & \textbf{Professional} & \textbf{Workflow} \\",
        r"\midrule",
    ]
    methods = (
        (1, r"\quad Policy only baseline", "policy_only", False),
        (2, r"\quad Policy only + RAG policy", "policy_only_rag", False),
        (3, r"\quad RAG policy + RAG judge (RAG-PJ)", "rag_policy_judge", True),
        (4, r"\quad GT rollout $H{=}1$", "gt_h1", False),
        (5, r"\quad GT rollout $H{=}2$", "gt_h2", False),
        (6, r"\quad GT rollout $H{=}3$", "gt_h3", False),
    )
    for step in STEPS:
        rows.append(
            rf"\multicolumn{{8}}{{>{{\columncolor{{gray!15}}}}l}}{{\textit{{{step} steps}}}} \\"
        )
        for index, method_label, method, bold in methods:
            values = [
                _render_cell(
                    _lookup(cells, MODEL_32B, step, method, category=category),
                )
                for category in _CATEGORY_COLUMNS
            ]
            rows.append(
                rf"{{\tiny\texttt{{{index}}}}}&{method_label} & "
                + " & ".join(values)
                + r" \\"
            )
        if step == STEPS[0]:
            rows.append(r"\midrule")
    rows.extend(
        [
            r"\bottomrule",
            r"\end{tabular}",
            r"}",
            "",
            rf"\caption{{Success rate per category on {task_count} OSWorld-Tutorial tasks over 15 and 50 steps, using Qwen3-VL-32B as the policy and judge. Categories are OS, Office, Daily, Professional, and Workflow. Mean $\pm$ sample std. across {_run_count_text(cells.values())} completed runs.}}",
            r"\label{tab:res-per-category}",
            r"\end{table*}",
        ]
    )
    return "\n".join(rows) + "\n"


def _same_task_table(cells: Mapping[str, Mapping[str, Any]], task_count: int) -> str:
    rows = [
        r"% !TEX root = ../../main.tex",
        r"\begin{table}[t]",
        r"\centering",
        r"\small",
        r"\setlength{\tabcolsep}{3pt}",
        r"\renewcommand{\arraystretch}{1.15}",
        r"\renewcommand{\res}[2]{#1\if\relax\detokenize{#2}\relax\else{\scriptsize\,${\pm}$#2}\fi}",
        "",
        r"\resizebox{\columnwidth}{!}{%",
        r"\begin{tabular}{clcccc}",
        r"\toprule",
        r"&\multicolumn{1}{c}{\multirow{2}{*}{\textbf{Method}}} & \multicolumn{2}{c}{\textbf{15 steps}} & \multicolumn{2}{c}{\textbf{50 steps}} \\",
        r"\cmidrule(lr){3-4} \cmidrule(lr){5-6}",
        r"\#&& \textbf{Human} & \textbf{MLLM} & \textbf{Human} & \textbf{MLLM} \\",
        r"\midrule",
        r"\multicolumn{6}{>{\columncolor{gray!15}}l}{\textit{Policy only}} \\",
    ]
    methods = (
        (1, r"\quad Policy Only", "policy_only", False),
        (2, r"\quad \quad+ RAG", "policy_only_rag", False),
        (3, r"\quad Policy + Judge (GTA-1)", "policy_judge", False),
        (4, r"\quad RAG-PJ (Ours)", "rag_policy_judge", True),
        (5, r"\quad $H{=}1$", "gt_h1", False),
        (6, r"\quad $H{=}2$", "gt_h2", False),
        (7, r"\quad $H{=}3$", "gt_h3", False),
    )
    for index, method_label, method, bold in methods:
        if method in {"policy_only", "policy_judge"}:
            values = [
                rf"\multicolumn{{2}}{{c}}{{{_render_cell(_lookup(cells, MODEL_32B, step, method, source='human'))}}}"
                for step in STEPS
            ]
        else:
            values = [
                _render_cell(
                    _lookup(cells, MODEL_32B, step, method, source=source),
                )
                for step in STEPS
                for source in ("human", "ai")
            ]
        rows.append(
            rf"{{\tiny\texttt{{{index}}}}}&{method_label} & "
            + " & ".join(values)
            + r" \\"
        )
        if index == 2:
            rows.append(r"\midrule")
            rows.append(
                r"\multicolumn{6}{>{\columncolor{gray!15}}l}{\textit{Policy + Judge}} \\"
            )
        if index == 4:
            rows.append(r"\midrule")
            rows.append(
                r"\multicolumn{6}{>{\columncolor{gray!15}}l}{\textit{RAG-PJ + Ground-truth visual rollout}} \\"
            )
    rows.extend(
        [
            r"\bottomrule",
            r"\end{tabular}",
            r"}",
            "",
            rf"\caption{{Success rate (\%) on {task_count} OSWorld-Tutorial tasks with human-verified (Human) vs.~MLLM-generated (MLLM) tutorials (Qwen3-VL-32B policy/judge, 15/50 steps). Tutorial-free baselines shown once. Mean $\pm$ sample std. over {_run_count_text(cells.values())} runs.}}",
            r"\label{tab:res-ai-vs-human-tutorial-same-task}",
            r"\end{table}",
        ]
    )
    return "\n".join(rows) + "\n"


def _no_tutorial_table(cells: Mapping[str, Mapping[str, Any]], task_count: int) -> str:
    rows = [
        r"% !TEX root = ../../main.tex",
        r"\begin{table}[H]",
        r"\centering",
        r"\small",
        r"\setlength{\tabcolsep}{10pt}",
        r"\renewcommand{\arraystretch}{1.15}",
        r"\renewcommand{\res}[2]{#1\%\if\relax\detokenize{#2}\relax\else{\small\,${\pm}$#2\%}\fi}",
        "",
        r"\begin{tabular}{clcc}",
        r"\toprule",
        r"&\multicolumn{1}{c}{\multirow{2}{*}{\textbf{Method}}} & \multicolumn{2}{c}{\textbf{Qwen3-VL-32B}} \\",
        r"\cmidrule(lr){3-4}",
        r"\#&& \textbf{\scriptsize 15 steps} & \textbf{\scriptsize 50 steps} \\",
        r"\midrule",
        r"\multicolumn{4}{>{\columncolor{gray!15}}l}{\textit{Policy + Judge}} \\",
    ]
    methods = (
        (1, r"\quad Policy + Judge (GTA-1)", "policy_judge"),
        (2, r"\quad WebDreamer $H{=}1$", "webdreamer_h1"),
        (3, r"\quad WebDreamer $H{=}2$", "webdreamer_h2"),
        (4, r"\quad $H{=}1$", "rwom_h1"),
        (5, r"\quad $H{=}2$", "rwom_h2"),
        (6, r"\quad $H{=}1$", "gt_h1"),
        (7, r"\quad $H{=}2$", "gt_h2"),
    )
    for index, method_label, method in methods:
        values = [
            _render_cell(_lookup(cells, MODEL_32B, step, method, source="none"))
            for step in STEPS
        ]
        rows.append(
            rf"{{\tiny\texttt{{{index}}}}}&{method_label} & "
            + " & ".join(values)
            + r" \\"
        )
        if index in (1, 3, 5):
            rows.append(r"\midrule")
        if index == 3:
            rows.append(
                r"\multicolumn{4}{>{\columncolor{gray!15}}l}{\textit{Policy + Judge + text-based world model, no tutorial (R-WoM \citet{r_wom})}} \\"
            )
        if index == 1:
            rows.append(
                r"\multicolumn{4}{>{\columncolor{gray!15}}l}{\textit{Policy + Judge + text-based world model (WebDreamer \citet{webdreamer})}} \\"
            )
        if index == 5:
            rows.append(
                r"\multicolumn{4}{>{\columncolor{gray!15}}l}{\textit{Policy + Judge + Ground-truth visual rollout}} \\"
            )
    rows.extend(
        [
            r"\bottomrule",
            r"\end{tabular}",
            "",
            rf"\caption{{Success rate of the text-based world model (WebDreamer \citet{{webdreamer}}) and ground-truth visual rollout methods \textit{{without tutorials}}, using the \textit{{Qwen3-VL-32B}} policy and judge over maximum runtimes of 15 and 50 steps. Results are mean $\pm$ sample std. across {_run_count_text(cells.values())} completed runs.}}",
            r"\label{tab:res-32b-no-tutorial}",
            r"\end{table}",
        ]
    )
    return "\n".join(rows) + "\n"


def _history_table(cells: Mapping[str, Mapping[str, Any]], task_count: int) -> str:
    del task_count
    rows = [
        r"% !TEX root = ../../main.tex",
        r"\begin{table}[h]",
        r"\centering",
        r"\small",
        r"\setlength{\tabcolsep}{4pt}",
        r"\renewcommand{\arraystretch}{1.15}",
        r"\providecommand{\res}[2]{#1\%\,$\pm$\,#2\%}",
        "",
        r"\begin{tabular}{lcc}",
        r"\toprule",
        r"\multirow{2}{*}{\textbf{MLLM base}} & \multicolumn{2}{c}{\textbf{15 steps}} \\",
        r"\cmidrule(lr){2-3}",
        r"& \textbf{w/ thought} & \textbf{w/o thought} \\",
        r"\midrule",
    ]
    for model, label in ((MODEL_8B, "Qwen3-VL-8B"), (MODEL_32B, "Qwen3-VL-32B")):
        values = [
            _render_cell(
                _lookup(
                    cells, model, 15, "policy_only", category=category, source="none"
                )
            )
            for category in ("w/ thought", "w/o thought")
        ]
        rows.append(f"{label}  & " + " & ".join(values) + r" \\")
    rows.extend(
        [
            r"\bottomrule",
            r"\end{tabular}",
            "",
            rf"\caption{{Ablation of including intermediate thought tokens in the execution history. Each result is mean and sample std. over {_run_count_text(cells.values())} completed runs.}}",
            r"\label{tab:ablation_history_info}",
            r"\end{table}",
        ]
    )
    return "\n".join(rows) + "\n"


def _render_table(
    label: str,
    cells: Mapping[str, Mapping[str, Any]],
    task_count: int,
    *,
    statistics_valid: bool = False,
) -> str:
    if label == "tab:res":
        return _wide_table(
            label,
            cells,
            task_count,
            statistics_valid=statistics_valid,
        )
    if label == "tab:ablation":
        return _ablation_table(cells, task_count)
    if label == "tab:res-per-category":
        return _category_table(cells, task_count)
    if label == "tab:res-ai-vs-human-tutorial-same-task":
        return _same_task_table(cells, task_count)
    if label == "tab:res-human-written":
        return _wide_table(label, cells, task_count, source="human")
    if label == "tab:res-ai-generated":
        return _wide_table(label, cells, task_count, source="ai")
    if label == "tab:res-32b-no-tutorial":
        return _no_tutorial_table(cells, task_count)
    if label == "tab:ablation_history_info":
        return _history_table(cells, task_count)
    raise RuntimeError(f"unknown table label: {label}")


def render(
    manifest: Mapping[str, Any] | AuditResult,
    output_dir: Path | str = DEFAULT_RENDER_ROOT,
    tables: Sequence[str] | str | None = None,
    *,
    allow_unresolved: bool = False,
    statistics_report: Mapping[str, Any] | Path | str | None = None,
) -> list[Path]:
    """Render selected audit tables into isolated ``.tex`` fragments."""

    if isinstance(manifest, AuditResult):
        manifest = manifest.manifest
    statistics_valid = statistics_report is not None
    if statistics_valid:
        report = _load_statistics_report(statistics_report)
        _validate_statistics_report(report, manifest)
    labels = [tables] if isinstance(tables, str) else list(tables or TABLE_LABELS)
    labels = list(dict.fromkeys(labels))
    context = _render_context(manifest, labels, allow_unresolved=allow_unresolved)
    rendered = {
        label: _render_table(
            label,
            cells,
            task_count,
            statistics_valid=statistics_valid,
        )
        for label, (cells, _table, task_count) in context.items()
    }
    destination = Path(output_dir)
    resolved = destination.resolve()
    sections = (DEFAULT_LATEX_ROOT / "sections").resolve()
    if (
        resolved == sections
        or sections in resolved.parents
        or "sections" in resolved.parts
    ):
        raise RuntimeError("refusing to render into manuscript latex/sections")
    if destination.suffix == ".tex":
        raise RuntimeError("render output must be a directory")
    paths = [destination / TABLE_OUTPUT_FILES[label] for label in labels]
    existing_sections = (
        {path.resolve() for path in sections.rglob("*.tex")}
        if sections.is_dir()
        else set()
    )
    if any(path.resolve() in existing_sections for path in paths):
        raise RuntimeError("refusing to overwrite an existing manuscript section")
    destination.mkdir(parents=True, exist_ok=True)
    for label, path in zip(labels, paths):
        path.write_text(rendered[label], encoding="utf-8")
    return paths


def _pdflatex_executable() -> str | None:
    system_executable = Path("/usr/bin/pdflatex")
    if system_executable.is_file() and os.access(system_executable, os.X_OK):
        return str(system_executable)
    return shutil.which("pdflatex")


def _pdflatex_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    for name in list(environment):
        if name.startswith(("PERL", "TEXMF", "TEXINPUTS", "CONDA_")) or name in {
            "_CE_M",
            "_CE_CONDA",
        }:
            environment.pop(name, None)
    return environment


def compile_pdfs(tex_paths: Sequence[Path | str]) -> list[Path]:
    """Compile isolated table fragments into sibling PDFs with pdflatex."""

    executable = _pdflatex_executable()
    if executable is None:
        raise RuntimeError("pdflatex is required for --pdf but was not found on PATH")
    pdf_paths: list[Path] = []
    for tex_path in tex_paths:
        source_path = Path(tex_path)
        destination = source_path.with_suffix(".pdf")
        wrapper = "\\newcommand{\\DoNotLoadEpstopdf}{}\n"
        wrapper += "\\documentclass{article}\n"
        wrapper += (
            "\\usepackage[landscape,margin=0.5in]{geometry}\n"
            if source_path.stem == "tab_res-per-category"
            else "\\usepackage[margin=0.5in]{geometry}\n"
        )
        wrapper += "\\usepackage{graphicx}\n"
        wrapper += "\\usepackage[T1]{fontenc}\n"
        wrapper += "\\usepackage{lmodern}\n"
        wrapper += "\\usepackage{booktabs}\n"
        wrapper += "\\usepackage[table]{xcolor}\n"
        wrapper += "\\usepackage{float}\n"
        wrapper += "\\usepackage{xspace}\n"
        wrapper += "\\newcommand{\\multirow}[3]{#3}\n"
        wrapper += "\\newcommand{\\hypertarget}[2]{#2}\n"
        wrapper += "\\newcommand{\\ours}{RAG-PJ\\xspace}\n"
        wrapper += "\\newcommand{\\citet}[1]{}\n"
        wrapper += "\\newcommand{\\res}[2]{#1\\%}\n"
        wrapper += "\\begin{document}\n"
        wrapper += source_path.read_text(encoding="utf-8")
        wrapper += "\\end{document}\n"
        with tempfile.TemporaryDirectory(prefix="latex-table-pdf-") as temp_name:
            temp_dir = Path(temp_name)
            wrapper_path = temp_dir / source_path.name
            wrapper_path.write_text(wrapper, encoding="utf-8")
            command = [
                executable,
                "-interaction=nonstopmode",
                "-halt-on-error",
                "-output-directory",
                str(temp_dir),
                str(wrapper_path),
            ]
            try:
                completed = subprocess.run(
                    command,
                    cwd=temp_dir,
                    check=False,
                    capture_output=True,
                    text=True,
                    env=_pdflatex_environment(),
                    timeout=PDFLATEX_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"pdflatex timed out for {source_path.name} "
                    f"after {PDFLATEX_TIMEOUT_SECONDS}s"
                ) from exc
            if completed.returncode != 0:
                detail = (
                    (completed.stdout + "\n" + completed.stderr).strip().splitlines()
                )
                tail = "\n".join(detail[-8:])
                raise RuntimeError(f"pdflatex failed for {source_path.name}:\n{tail}")
            produced = temp_dir / f"{source_path.stem}.pdf"
            if not produced.is_file():
                raise RuntimeError(f"pdflatex produced no PDF for {source_path.name}")
            shutil.copy2(produced, destination)
        pdf_paths.append(destination)
    return pdf_paths


def _write_manifest(manifest: Mapping[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--audit", action="store_true", help="Read-only audit (default).")
    mode.add_argument(
        "--check",
        action="store_true",
        help="Audit and fail if any cell is unresolved/incomplete.",
    )
    mode.add_argument(
        "--render",
        action="store_true",
        help="Render reviewed table layouts into isolated TeX fragments.",
    )
    parser.add_argument(
        "--allow-unresolved",
        action="store_true",
        help="With --render, emit -- for unresolved/incomplete cells.",
    )
    parser.add_argument(
        "--pdf",
        action="store_true",
        help="Compile selected rendered tables to sibling PDFs with pdflatex.",
    )
    parser.add_argument("--results-root", type=Path, default=DEFAULT_RESULTS_ROOT)
    parser.add_argument("--repo-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--latex-root", type=Path, default=DEFAULT_LATEX_ROOT)
    parser.add_argument(
        "--manifest",
        "--output",
        dest="manifest",
        type=Path,
        help="Explicit JSON manifest output path.",
    )
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_RENDER_ROOT)
    parser.add_argument(
        "--statistics",
        type=Path,
        help="Validated statistical-comparison JSON for the tab:res claim/footnote.",
    )
    parser.add_argument(
        "--refresh-cache",
        action="store_true",
        help="Ignore and rebuild the parsed completed-run cache.",
    )
    parser.add_argument(
        "--table",
        action="append",
        choices=TABLE_LABELS,
        metavar="LABEL",
        help="Table label to render; repeat for multiple labels (default: all).",
    )
    parsed = parser.parse_args(argv)
    if parsed.pdf:
        if parsed.audit or parsed.check:
            parser.error("--pdf cannot be combined with --audit or --check")
        parsed.render = True
    if parsed.allow_unresolved and not parsed.render:
        parser.error("--allow-unresolved requires --render")
    if parsed.statistics and not parsed.render:
        parser.error("--statistics requires --render")
    return parsed


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    result = audit(
        args.results_root,
        repo_root=args.repo_root,
        latex_root=args.latex_root,
        refresh_cache=args.refresh_cache,
    )
    manifest = result.manifest
    if args.manifest:
        _write_manifest(manifest, args.manifest)
    if args.render:
        try:
            rendered = render(
                manifest,
                args.output_dir,
                args.table,
                allow_unresolved=args.allow_unresolved,
                statistics_report=args.statistics,
            )
            if args.pdf:
                compile_pdfs(rendered)
        except RuntimeError as exc:
            print(f"render refused: {exc}", file=sys.stderr)
            return 2
    print(json.dumps(manifest, indent=2, sort_keys=True))
    if args.check:
        return (
            0 if all(table["complete"] for table in manifest["tables"].values()) else 1
        )
    if args.render:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
