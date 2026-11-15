import json
import os
from datetime import datetime
from typing import Any, Optional


LLM_FAILURE_BUNDLE_JSON_FILENAME = "llm_failure_analysis_bundle.json"
LLM_FAILURE_BUNDLE_MD_FILENAME = "llm_failure_analysis_bundle.md"
LLM_FAILURE_ANALYSIS_JSON_FILENAME = "llm_failure_analysis.json"
LLM_FAILURE_ANALYSIS_MD_FILENAME = "llm_failure_analysis.md"
LLM_FAILURE_ANALYSIS_RAW_FILENAME = "llm_failure_analysis_raw.txt"


def get_llm_diagnosis_paths(result_dir: str) -> dict[str, str]:
    return {
        "bundle_json": os.path.join(result_dir, LLM_FAILURE_BUNDLE_JSON_FILENAME),
        "bundle_md": os.path.join(result_dir, LLM_FAILURE_BUNDLE_MD_FILENAME),
        "analysis_json": os.path.join(result_dir, LLM_FAILURE_ANALYSIS_JSON_FILENAME),
        "analysis_md": os.path.join(result_dir, LLM_FAILURE_ANALYSIS_MD_FILENAME),
        "analysis_raw": os.path.join(result_dir, LLM_FAILURE_ANALYSIS_RAW_FILENAME),
    }


def _read_text(path: str) -> Optional[str]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return None


def _read_json(path: str) -> Optional[dict[str, Any]]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def write_json(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=True)
        f.write("\n")


def current_timestamp_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_saved_llm_diagnosis(result_dir: str) -> Optional[dict[str, Any]]:
    paths = get_llm_diagnosis_paths(result_dir)
    analysis_json = _read_json(paths["analysis_json"])
    analysis_md = _read_text(paths["analysis_md"])
    analysis_raw = _read_text(paths["analysis_raw"])
    bundle_json_exists = os.path.isfile(paths["bundle_json"])
    bundle_md_exists = os.path.isfile(paths["bundle_md"])

    if not analysis_json and not analysis_md and not analysis_raw:
        return None

    data = analysis_json.copy() if analysis_json else {}
    data["json_filename"] = os.path.basename(paths["analysis_json"])
    data["markdown_filename"] = os.path.basename(paths["analysis_md"])
    data["raw_filename"] = os.path.basename(paths["analysis_raw"])
    data["bundle_json_filename"] = os.path.basename(paths["bundle_json"])
    data["bundle_md_filename"] = os.path.basename(paths["bundle_md"])
    data["bundle_json_exists"] = bundle_json_exists
    data["bundle_md_exists"] = bundle_md_exists
    data["analysis_json_exists"] = os.path.isfile(paths["analysis_json"])
    data["analysis_md_exists"] = os.path.isfile(paths["analysis_md"])
    data["analysis_raw_exists"] = os.path.isfile(paths["analysis_raw"])
    if analysis_md and not data.get("report_markdown"):
        data["report_markdown"] = analysis_md
    if analysis_raw and not data.get("raw_response_text"):
        data["raw_response_text"] = analysis_raw
    return data
