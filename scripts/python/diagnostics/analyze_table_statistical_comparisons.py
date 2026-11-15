"""Reproducible paired bootstrap comparisons for generated result tables.

The input must be a persisted audit manifest.  Only complete cells and the
exact runs selected by that manifest are analyzed; no result files are
silently rediscovered or substituted.  The outcome is the mean task success
rate, with ``D = RAG-PJ - baseline``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import os
import sys
import tempfile
from typing import Any, Mapping, Sequence

import numpy as np


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.python.diagnostics import generate_latex_result_tables as gen  # noqa: E402


TABLES = ("tab:res", "tab:res-ai-generated", "tab:res-human-written")
OURS_METHOD = "rag_policy_judge"
COMPARATORS = (
    "rwom_h1",
    "rwom_h1_rag_policy",
    "rwom_h2",
    "rwom_h2_rag_policy",
    "rwom_h3",
    "rwom_h3_rag_policy",
    "gt_h1",
    "gt_h2",
)
MODELS = gen.MODELS
STEPS = gen.STEPS
DEFAULT_REPLICATES = 100_000
DEFAULT_SEED = 20260822
DEFAULT_MARGIN = 0.05
DEFAULT_ALPHA = 0.05
DEFAULT_CHUNK = 250
EXPECTED_COMPARISONS = 32


class AnalysisError(ValueError):
    """Raised when audit provenance is missing, stale, or inconsistent."""


@dataclass(frozen=True)
class SelectedCell:
    cell: Mapping[str, Any]
    matrix: np.ndarray
    runs: tuple[dict[str, str], ...]

    @property
    def n_runs(self) -> int:
        return int(self.matrix.shape[0])


def holm(p_values: Sequence[float]) -> list[float]:
    """Return Holm step-down adjusted p-values in the input order."""

    values = [float(value) for value in p_values]
    if any(not math.isfinite(value) or not 0 <= value <= 1 for value in values):
        raise AnalysisError("Holm p-values must be finite numbers in [0, 1]")
    order = sorted(range(len(values)), key=lambda index: (values[index], index))
    adjusted = [0.0] * len(values)
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (len(values) - rank) * values[index]))
        adjusted[index] = running
    return adjusted


def _load_json(path: Path) -> Mapping[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AnalysisError(f"cannot read audit manifest {path}: {exc}") from exc
    if not isinstance(value, Mapping):
        raise AnalysisError("audit manifest must contain a JSON object")
    if value.get("schema_version") != 1:
        raise AnalysisError("unsupported audit manifest schema version")
    if not isinstance(value.get("tables"), Mapping):
        raise AnalysisError("audit manifest has no tables")
    return value


def _path_key(value: Any) -> str:
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise AnalysisError("audit run path must be a non-empty relative string")
    return Path(value).as_posix()


def _table_cells(table: Mapping[str, Any]) -> dict[tuple[str, int, str], Mapping[str, Any]]:
    cells = table.get("cells")
    if not isinstance(cells, list):
        raise AnalysisError("audit table has no cell list")
    indexed: dict[tuple[str, int, str], Mapping[str, Any]] = {}
    for cell in cells:
        if not isinstance(cell, Mapping) or not isinstance(cell.get("requested"), Mapping):
            raise AnalysisError("audit table contains a malformed cell")
        requested = cell["requested"]
        try:
            key = (
                str(requested["model"]),
                int(requested["max_steps"]),
                str(requested["method"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise AnalysisError("audit cell has an invalid requested configuration") from exc
        if key in indexed:
            raise AnalysisError(f"duplicate audit cell {key}")
        indexed[key] = cell
    return indexed


def _require_complete_cell(
    cell: Mapping[str, Any],
    *,
    label: str,
    key: tuple[str, int, str],
    run_by_path: Mapping[str, gen.Run],
    task_keys: Sequence[str],
) -> SelectedCell:
    if cell.get("status") != "complete":
        raise AnalysisError(f"{label} cell {key} is not complete")
    completion = cell.get("completion")
    if not isinstance(completion, Mapping) or completion.get("complete") is not True:
        raise AnalysisError(f"{label} cell {key} lacks complete audit provenance")
    if completion.get("cohort_error"):
        raise AnalysisError(f"{label} cell {key} has a cohort error")
    aggregate = cell.get("aggregate")
    run_means = cell.get("run_means")
    included = cell.get("included_runs")
    included_ids = cell.get("included_run_ids")
    if not isinstance(aggregate, Mapping) or not isinstance(run_means, list):
        raise AnalysisError(f"{label} cell {key} lacks aggregate run data")
    if not isinstance(included, list) or not isinstance(included_ids, list):
        raise AnalysisError(f"{label} cell {key} lacks exact selected runs")
    if len(included) == 0 or len(included) != len(run_means) or len(included) != len(included_ids):
        raise AnalysisError(f"{label} cell {key} has inconsistent selected-run counts")
    try:
        n_runs = int(aggregate["n_runs"])
        aggregate_mean = float(aggregate["mean"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError(f"{label} cell {key} has an invalid aggregate") from exc
    if n_runs != len(included) or not math.isfinite(aggregate_mean):
        raise AnalysisError(f"{label} cell {key} has an invalid aggregate run count")

    task_ids = tuple(task_keys)
    if not task_ids or len(set(task_ids)) != len(task_ids):
        raise AnalysisError(f"{label} has an invalid task cohort")
    rows: list[np.ndarray] = []
    exact_runs: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for index, item in enumerate(included):
        if not isinstance(item, Mapping):
            raise AnalysisError(f"{label} cell {key} has a malformed selected run")
        relative_path = _path_key(item.get("model_relative_path"))
        run_id = item.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise AnalysisError(f"{label} cell {key} has a selected run without an ID")
        if relative_path in seen_paths:
            raise AnalysisError(f"{label} cell {key} repeats selected run {relative_path}")
        seen_paths.add(relative_path)
        run = run_by_path.get(relative_path)
        if run is None or run.run_id != run_id:
            raise AnalysisError(f"{label} cell {key} selected run is not in results: {relative_path}")
        recorded_score_hash = item.get("task_score_sha256")
        recorded_fingerprint_hash = item.get("behavior_fingerprint_sha256")
        if not isinstance(recorded_score_hash, str) or not isinstance(
            recorded_fingerprint_hash, str
        ):
            raise AnalysisError(f"{label} cell {key} selected run lacks frozen hashes")
        current_score_hash = gen.task_score_sha256(run.scores)
        if recorded_score_hash != current_score_hash:
            raise AnalysisError(f"{label} cell {key} selected run task-score hash mismatch")
        current_fingerprint_hash = gen.behavior_fingerprint_sha256(run.fingerprint)
        if recorded_fingerprint_hash != current_fingerprint_hash:
            raise AnalysisError(
                f"{label} cell {key} selected run behavior-fingerprint hash mismatch"
            )
        missing = set(task_ids) - set(run.scores)
        invalid = set(run.invalid_results).intersection(task_ids)
        if missing or invalid:
            raise AnalysisError(
                f"{label} cell {key} selected run is incomplete for the audited cohort: "
                f"missing={len(missing)} invalid={len(invalid)}"
            )
        row = np.asarray([float(run.scores[task_id]) for task_id in task_ids], dtype=np.float64)
        if not np.isfinite(row).all() or ((row < 0) | (row > 1)).any():
            raise AnalysisError(f"{label} cell {key} has a non-finite/out-of-range score")
        try:
            recorded_mean = float(run_means[index])
        except (TypeError, ValueError, IndexError) as exc:
            raise AnalysisError(f"{label} cell {key} has an invalid recorded run mean") from exc
        if not math.isclose(recorded_mean, float(row.mean()), rel_tol=0.0, abs_tol=1e-12):
            raise AnalysisError(f"{label} cell {key} run mean disagrees with task scores")
        if str(included_ids[index]) != run_id:
            raise AnalysisError(f"{label} cell {key} has inconsistent selected-run IDs")
        rows.append(row)
        exact_runs.append(
            {
                "run_id": run_id,
                "model_relative_path": relative_path,
                "task_score_sha256": recorded_score_hash,
                "behavior_fingerprint_sha256": recorded_fingerprint_hash,
            }
        )

    if not math.isclose(aggregate_mean, float(np.asarray(rows).mean()), rel_tol=0.0, abs_tol=1e-12):
        raise AnalysisError(f"{label} cell {key} aggregate disagrees with task scores")
    return SelectedCell(cell=cell, matrix=np.asarray(rows), runs=tuple(exact_runs))


def _task_cohort(
    label: str,
    table: Mapping[str, Any],
    task_keys: Sequence[str],
) -> tuple[str, ...]:
    cohort = table.get("cohort")
    if not isinstance(cohort, Mapping):
        raise AnalysisError(f"{label} has no audited task cohort")
    try:
        expected = int(cohort["expected_count"])
        resolved = int(cohort["resolved_count"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError(f"{label} has an invalid audited task cohort") from exc
    ordered = tuple(sorted(set(task_keys)))
    if len(ordered) != expected or len(ordered) != resolved:
        raise AnalysisError(f"{label} task cohort does not match the audit manifest")
    return ordered


def _application_strata(task_ids: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    grouped: dict[str, list[str]] = {}
    for task_id in task_ids:
        application, separator, _ = task_id.partition("/")
        if not separator or not application:
            raise AnalysisError(f"task ID is not application-qualified: {task_id!r}")
        grouped.setdefault(application, []).append(task_id)
    return tuple(tuple(grouped[name]) for name in sorted(grouped))


def _bootstrap(
    ours: np.ndarray,
    baseline: np.ndarray,
    task_ids: Sequence[str],
    *,
    rng: np.random.Generator,
    replicates: int,
    chunk: int,
) -> np.ndarray:
    strata = _application_strata(task_ids)
    positions = {task_id: index for index, task_id in enumerate(task_ids)}
    strata_indices = [np.asarray([positions[item] for item in group], dtype=np.int32) for group in strata]
    samples = np.empty(replicates, dtype=np.float64)
    for start in range(0, replicates, chunk):
        size = min(chunk, replicates - start)
        sampled_tasks = np.empty((size, len(task_ids)), dtype=np.int32)
        column = 0
        for indices in strata_indices:
            width = len(indices)
            sampled_tasks[:, column : column + width] = indices[
                rng.integers(0, width, size=(size, width))
            ]
            column += width
        ours_indices = rng.integers(0, ours.shape[0], size=(size, ours.shape[0]))
        baseline_indices = rng.integers(0, baseline.shape[0], size=(size, baseline.shape[0]))
        differences = ours[ours_indices].mean(axis=1) - baseline[baseline_indices].mean(axis=1)
        sampled_differences = np.take_along_axis(differences, sampled_tasks, axis=1)
        samples[start : start + size] = sampled_differences.mean(axis=1)
    return samples


def _p_values(
    samples: np.ndarray,
    observed: float,
    margin: float,
) -> dict[str, float]:
    replicates = samples.size
    denominator = replicates + 1
    errors = samples - observed
    # D < 0 means the comparator outperformed RAG-PJ.
    comparator_better = (np.count_nonzero(errors <= observed) + 1) / denominator
    # TOST H1: -margin < D < margin.
    tost_lower = (np.count_nonzero(errors >= observed + margin) + 1) / denominator
    tost_upper = (np.count_nonzero(errors <= observed - margin) + 1) / denominator
    return {
        "comparator_better": float(comparator_better),
        "tost_lower": float(tost_lower),
        "tost_upper": float(tost_upper),
        "tost": float(max(tost_lower, tost_upper)),
    }


def _comparison(
    model: str,
    steps: int,
    method: str,
    ours: SelectedCell,
    baseline: SelectedCell,
    task_ids: Sequence[str],
    *,
    rng: np.random.Generator,
    replicates: int,
    margin: float,
    chunk: int,
) -> dict[str, Any]:
    observed = float(ours.matrix.mean() - baseline.matrix.mean())
    samples = _bootstrap(
        ours.matrix,
        baseline.matrix,
        task_ids,
        rng=rng,
        replicates=replicates,
        chunk=chunk,
    )
    raw = _p_values(samples, observed, margin)
    ci = np.quantile(samples, [0.05, 0.95]).tolist()
    return {
        "model": model,
        "max_steps": steps,
        "baseline_method": method,
        "n_tasks": len(task_ids),
        "n_runs": {"rag_policy_judge": ours.n_runs, "baseline": baseline.n_runs},
        "ours_runs": list(ours.runs),
        "baseline_runs": list(baseline.runs),
        "effect": {
            "definition": "D = RAG-PJ - baseline",
            "mean_difference": observed,
            "mean_difference_pp": observed * 100.0,
            "bootstrap_ci90": [float(value) for value in ci],
            "bootstrap_ci90_pp": [float(value) * 100.0 for value in ci],
        },
        "p_values": {
            "comparator_better_raw": raw["comparator_better"],
            "comparator_better_holm": None,
            "tost_raw": raw["tost"],
            "tost_holm": None,
            "tost_lower_raw": raw["tost_lower"],
            "tost_upper_raw": raw["tost_upper"],
        },
        "decisions": {
            "comparator_better_significant": False,
            "within_margin_tost": False,
        },
        "_raw": raw,
    }


def analyze_manifest(
    manifest: Mapping[str, Any],
    run_by_path: Mapping[str, gen.Run],
    task_keys_by_table: Mapping[str, Sequence[str]],
    *,
    tables: Sequence[str] = TABLES,
    replicates: int = DEFAULT_REPLICATES,
    seed: int = DEFAULT_SEED,
    margin: float = DEFAULT_MARGIN,
    alpha: float = DEFAULT_ALPHA,
    chunk: int = DEFAULT_CHUNK,
    expected_comparisons: int = EXPECTED_COMPARISONS,
) -> dict[str, Any]:
    if replicates < 1 or chunk < 1 or expected_comparisons < 1:
        raise AnalysisError("replicates, chunk, and expected comparison count must be positive")
    if not math.isfinite(margin) or margin <= 0 or margin >= 1:
        raise AnalysisError("margin must be between 0 and 1")
    if not math.isfinite(alpha) or alpha <= 0 or alpha >= 1:
        raise AnalysisError("alpha must be between 0 and 1")
    manifest_tables = manifest.get("tables")
    if not isinstance(manifest_tables, Mapping):
        raise AnalysisError("audit manifest has no tables")
    rng = np.random.default_rng(seed)
    output_tables: dict[str, Any] = {}
    for label in tables:
        if label not in TABLES:
            raise AnalysisError(f"unsupported statistical table: {label}")
        table = manifest_tables.get(label)
        if not isinstance(table, Mapping):
            raise AnalysisError(f"audit manifest is missing {label}")
        raw_task_ids = task_keys_by_table.get(label)
        if raw_task_ids is None:
            raise AnalysisError(f"no task cohort supplied for {label}")
        task_ids = _task_cohort(label, table, raw_task_ids)
        indexed = _table_cells(table)
        comparisons: list[dict[str, Any]] = []
        for model in MODELS:
            for steps in STEPS:
                ours_key = (model, steps, OURS_METHOD)
                ours_cell = indexed.get(ours_key)
                if ours_cell is None:
                    raise AnalysisError(f"{label} is missing RAG-PJ cell {ours_key}")
                ours = _require_complete_cell(
                    ours_cell,
                    label=label,
                    key=ours_key,
                    run_by_path=run_by_path,
                    task_keys=task_ids,
                )
                for method in COMPARATORS:
                    key = (model, steps, method)
                    cell = indexed.get(key)
                    if cell is None or cell.get("status") != "complete":
                        continue
                    baseline = _require_complete_cell(
                        cell,
                        label=label,
                        key=key,
                        run_by_path=run_by_path,
                        task_keys=task_ids,
                    )
                    comparisons.append(
                        _comparison(
                            model,
                            steps,
                            method,
                            ours,
                            baseline,
                            task_ids,
                            rng=rng,
                            replicates=replicates,
                            margin=margin,
                            chunk=chunk,
                        )
                    )
        if len(comparisons) != expected_comparisons:
            raise AnalysisError(
                f"{label} has {len(comparisons)} completed comparisons; "
                f"expected {expected_comparisons}"
            )
        better_adjusted = holm(
            [item["p_values"]["comparator_better_raw"] for item in comparisons]
        )
        tost_adjusted = holm([item["p_values"]["tost_raw"] for item in comparisons])
        for item, better_p, tost_p in zip(comparisons, better_adjusted, tost_adjusted):
            item["p_values"]["comparator_better_holm"] = better_p
            item["p_values"]["tost_holm"] = tost_p
            item["decisions"]["comparator_better_significant"] = better_p < alpha
            item["decisions"]["within_margin_tost"] = tost_p < alpha
            item.pop("_raw")
        output_tables[label] = {
            "task_ids": list(task_ids),
            "n_tasks": len(task_ids),
            "application_strata": {
                application: len(group)
                for application, group in zip(
                    sorted({task_id.split("/", 1)[0] for task_id in task_ids}),
                    _application_strata(task_ids),
                )
            },
            "n_comparisons": len(comparisons),
            "summary": {
                "n_comparator_better_significant": sum(
                    item["decisions"]["comparator_better_significant"] for item in comparisons
                ),
                "n_within_margin_tost": sum(
                    item["decisions"]["within_margin_tost"] for item in comparisons
                ),
                "no_comparator_better_significant": not any(
                    item["decisions"]["comparator_better_significant"] for item in comparisons
                ),
            },
            "comparisons": comparisons,
        }

    return {
        "schema_version": 1,
        "analysis": "paired_application_stratified_hierarchical_bootstrap_tost",
        "config": {
            "tables": list(tables),
            "ours_method": OURS_METHOD,
            "comparators": list(COMPARATORS),
            "replicates": replicates,
            "seed": seed,
            "margin": margin,
            "margin_pp": margin * 100.0,
            "alpha": alpha,
            "chunk": chunk,
            "holm_family": "separate comparator-better and TOST families within each table",
            "expected_comparisons_per_table": expected_comparisons,
        },
        "tables": output_tables,
    }


def _write_json_atomic(value: Mapping[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output.parent, prefix=f".{output.name}.", delete=False
        ) as handle:
            temporary = handle.name
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output)
        temporary = None
    finally:
        if temporary:
            try:
                Path(temporary).unlink()
            except FileNotFoundError:
                pass


def _manifest_task_keys(manifest: Mapping[str, Any], repo_root: Path) -> dict[str, tuple[str, ...]]:
    result: dict[str, tuple[str, ...]] = {}
    tables = manifest["tables"]
    for label in TABLES:
        table = tables.get(label)
        if not isinstance(table, Mapping):
            raise AnalysisError(f"audit manifest is missing {label}")
        scope = table.get("scope")
        if not isinstance(scope, str):
            raise AnalysisError(f"{label} has no audit scope")
        task_ids, _source, error = gen._cohort_task_keys(repo_root, scope)
        if error:
            raise AnalysisError(f"cannot resolve {label} cohort: {error}")
        result[label] = tuple(sorted(task_ids))
    return result


def _run_index(results_root: Path, *, refresh_cache: bool) -> dict[str, gen.Run]:
    runs, _exclusions = gen.load_runs(results_root, refresh_cache=refresh_cache)
    index: dict[str, gen.Run] = {}
    for run in runs:
        key = f"{run.model_dir}/{run.run_id}"
        if key in index:
            raise AnalysisError(f"duplicate discovered run path: {key}")
        index[key] = run
    if not index:
        raise AnalysisError(f"no runs discovered under {results_root}")
    return index


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Persisted audit JSON manifest")
    parser.add_argument("--output", type=Path, required=True, help="Output JSON path")
    parser.add_argument("--results-root", type=Path, default=gen.DEFAULT_RESULTS_ROOT)
    parser.add_argument("--repo-root", type=Path, default=gen.PROJECT_ROOT)
    parser.add_argument("--replicates", type=int, default=DEFAULT_REPLICATES)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--margin-pp", type=float, default=DEFAULT_MARGIN * 100.0)
    parser.add_argument("--alpha", type=float, default=DEFAULT_ALPHA)
    parser.add_argument("--chunk", type=int, default=DEFAULT_CHUNK)
    parser.add_argument("--refresh-cache", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        manifest = _load_json(args.manifest)
        manifest_root = manifest.get("results_root")
        if not isinstance(manifest_root, str):
            raise AnalysisError("audit manifest has no results root")
        if Path(manifest_root).resolve() != args.results_root.resolve():
            raise AnalysisError("results root does not match the audit manifest")
        run_by_path = _run_index(args.results_root, refresh_cache=args.refresh_cache)
        task_keys = _manifest_task_keys(manifest, args.repo_root)
        result = analyze_manifest(
            manifest,
            run_by_path,
            task_keys,
            replicates=args.replicates,
            seed=args.seed,
            margin=args.margin_pp / 100.0,
            alpha=args.alpha,
            chunk=args.chunk,
        )
        result["provenance"] = {
            "audit_manifest": str(args.manifest.resolve()),
            "statistics_manifest_sha256": gen.statistics_manifest_sha256(manifest),
            "audit_manifest_file_sha256": hashlib.sha256(
                args.manifest.read_bytes()
            ).hexdigest(),
            "results_root": str(args.results_root.resolve()),
            "repo_root": str(args.repo_root.resolve()),
        }
        _write_json_atomic(result, args.output)
    except (AnalysisError, OSError) as exc:
        print(f"analysis refused: {exc}", file=sys.stderr)
        return 2
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
