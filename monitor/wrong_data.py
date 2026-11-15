#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import os
from datetime import datetime
from typing import Optional

from diagnosis_utils import LLM_FAILURE_ANALYSIS_JSON_FILENAME


WRONG_DATA_CATEGORY_EVALUATION = "evaluation script is not correct"
WRONG_DATA_CATEGORY_TUTORIAL = (
    "tutorial is not correct / not conditioned on the first observation"
)
WRONG_DATA_ROOT_CAUSE_CATEGORIES = {
    WRONG_DATA_CATEGORY_EVALUATION,
    WRONG_DATA_CATEGORY_TUTORIAL,
}
WRONG_DATA_CATEGORY_LABELS = {
    WRONG_DATA_CATEGORY_EVALUATION: "evaluation",
    WRONG_DATA_CATEGORY_TUTORIAL: "tutorial",
}
WRONG_DATA_EVALUATION_FIX_STATUS_FILENAME = "wrong_data_evaluation_fix_status.json"

# Cache: {analysis_json_path: (mtime_ns, size, labels)}
WRONG_DATA_DIAGNOSIS_CACHE: dict[str, tuple[int, int, frozenset[str]]] = {}


def get_wrong_data_diagnosis_labels(result_dir: str) -> frozenset[str]:
    if not result_dir:
        return frozenset()
    analysis_json_path = os.path.join(result_dir, LLM_FAILURE_ANALYSIS_JSON_FILENAME)
    if not os.path.isfile(analysis_json_path):
        return frozenset()

    try:
        stat = os.stat(analysis_json_path)
        mtime_ns = int(stat.st_mtime_ns)
        size = int(stat.st_size)
    except OSError:
        return frozenset()

    cached = WRONG_DATA_DIAGNOSIS_CACHE.get(analysis_json_path)
    if cached and cached[0] == mtime_ns and cached[1] == size:
        return cached[2]

    labels: set[str] = set()
    try:
        with open(analysis_json_path, "r", encoding="utf-8", errors="replace") as f:
            diagnosis = json.load(f)
        root_causes = diagnosis.get("root_causes") if isinstance(diagnosis, dict) else None
        if isinstance(root_causes, list):
            for cause in root_causes:
                if not isinstance(cause, dict):
                    continue
                category = str(cause.get("category") or "").strip().lower()
                if category in WRONG_DATA_ROOT_CAUSE_CATEGORIES:
                    label = WRONG_DATA_CATEGORY_LABELS.get(category)
                    if label:
                        labels.add(label)
    except Exception:
        labels = set()

    labels_frozen = frozenset(labels)
    WRONG_DATA_DIAGNOSIS_CACHE[analysis_json_path] = (mtime_ns, size, labels_frozen)
    return labels_frozen


def task_wrong_data_flags(result_dir: str) -> dict[str, bool]:
    labels = get_wrong_data_diagnosis_labels(result_dir)
    return {
        "llm_wrong_data": bool(labels),
        "llm_wrong_data_tutorial": "tutorial" in labels,
        "llm_wrong_data_evaluation": "evaluation" in labels,
    }


def task_has_wrong_data_diagnosis(result_dir: str) -> bool:
    return task_wrong_data_flags(result_dir)["llm_wrong_data"]


def get_wrong_data_evaluation_fix_status_path(result_dir: str) -> Optional[str]:
    if not result_dir:
        return None
    return os.path.join(result_dir, WRONG_DATA_EVALUATION_FIX_STATUS_FILENAME)


def read_wrong_data_evaluation_fix_status(result_dir: str) -> dict:
    out = {"fixed": False, "updated_at": None}
    status_path = get_wrong_data_evaluation_fix_status_path(result_dir)
    if not status_path or not os.path.isfile(status_path):
        return out
    try:
        with open(status_path, "r", encoding="utf-8", errors="replace") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            out["fixed"] = bool(raw.get("fixed", False))
            updated_at = raw.get("updated_at")
            out["updated_at"] = str(updated_at) if updated_at is not None else None
    except Exception:
        pass
    return out


def write_wrong_data_evaluation_fix_status(result_dir: str, fixed: bool) -> dict:
    status_path = get_wrong_data_evaluation_fix_status_path(result_dir)
    if not status_path:
        raise ValueError("Missing result directory")
    os.makedirs(result_dir, exist_ok=True)
    payload = {
        "fixed": bool(fixed),
        "updated_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
    }
    tmp_path = f"{status_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=True, indent=2)
    os.replace(tmp_path, status_path)
    return payload
