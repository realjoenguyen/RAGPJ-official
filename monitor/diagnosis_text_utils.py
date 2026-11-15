#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import html
import os
import re
from typing import Callable, Optional

from runtime_utils import extract_single_call_k_retry_actions

try:
    import markdown as _markdown_lib
except ImportError:
    _markdown_lib = None


REFERENCE_ARTIFACT_METRICS = {
    "compare_docx_files",
    "compare_docx_files_and_ignore_new_lines",
    "compare_docx_tables",
    "compare_pptx_files",
    "evaluate_colored_words_in_tables",
    "check_highlighted_words",
    "evaluate_strike_through_last_paragraph",
    "compare_line_spacing",
    "compare_insert_equation",
}

EXPECTED_GOT_PATH_RE = re.compile(
    r"expected\s+'([^']+)'\s*,\s*but\s+got\s+'([^']+)'",
    flags=re.IGNORECASE,
)


def is_reference_artifact_metric(
    task_type: Optional[str],
    task_id: Optional[str],
    get_task_info_fn: Callable[[str, str], Optional[dict]],
) -> bool:
    """Best-effort check whether expected path is a reference artifact, not output naming rule."""
    if not task_type or not task_id:
        return False
    task_info = get_task_info_fn(task_type, task_id)
    if not isinstance(task_info, dict):
        return False

    evaluator = task_info.get("evaluator") or {}
    if not isinstance(evaluator, dict):
        return False
    metric_name = str(evaluator.get("func") or "").strip()
    if metric_name not in REFERENCE_ARTIFACT_METRICS:
        return False

    expected_cfg = evaluator.get("expected")
    result_cfg = evaluator.get("result")
    if isinstance(expected_cfg, dict) and isinstance(result_cfg, dict):
        expected_type = str(expected_cfg.get("type") or "").strip()
        result_type = str(result_cfg.get("type") or "").strip()
        return expected_type in {"cloud_file", "cache_file"} and result_type == "vm_file"
    return True


def rewrite_legacy_expected_got_text(
    text: str,
    task_type: Optional[str] = None,
    task_id: Optional[str] = None,
    get_task_info_fn: Optional[Callable[[str, str], Optional[dict]]] = None,
) -> str:
    """Rewrite old 'expected ... but got ...' file-path wording to avoid filename confusion."""
    m = EXPECTED_GOT_PATH_RE.search(text or "")
    if not m:
        return text

    expected_path, result_path = m.group(1), m.group(2)
    if "_gold" not in os.path.basename(expected_path).lower():
        return text
    if (
        task_type
        and task_id
        and get_task_info_fn
        and not is_reference_artifact_metric(task_type, task_id, get_task_info_fn)
    ):
        return text

    rewritten = EXPECTED_GOT_PATH_RE.sub(
        f"reference '{expected_path}', compared against result '{result_path}'",
        text,
        count=1,
    )
    note = (
        "Note: `_Gold` usually names the evaluator's reference artifact in cache, "
        "not a required output filename unless the metric explicitly checks filenames."
    )
    if note.lower() not in rewritten.lower():
        rewritten = rewritten.rstrip() + "\n" + note
    return rewritten


def rewrite_misleading_gold_filename_claim(
    text: Optional[str],
    task_type: Optional[str] = None,
    task_id: Optional[str] = None,
    get_task_info_fn: Optional[Callable[[str, str], Optional[dict]]] = None,
) -> Optional[str]:
    """Normalize diagnosis text that wrongly treats `_Gold` as a required output filename."""
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    if (
        task_type
        and task_id
        and get_task_info_fn
        and not is_reference_artifact_metric(task_type, task_id, get_task_info_fn)
    ):
        return s

    lower = s.lower()
    has_filename_claim = any(
        token in lower for token in ("filename", "file name", "suffix", "save as", "rename")
    )
    if not has_filename_claim:
        return s

    return (
        "The evaluator uses a `_Gold` file as a reference artifact for content comparison. "
        "For this metric, filename suffix differences alone are not enough evidence of failure. "
        "Focus diagnosis on document content/format differences against the reference."
    )


def sanitize_explanation_text(
    text: Optional[str],
    task_type: Optional[str] = None,
    task_id: Optional[str] = None,
    truncate: bool = True,
    get_task_info_fn: Optional[Callable[[str, str], Optional[dict]]] = None,
) -> Optional[str]:
    """Sanitize explanation text for UI/API display."""
    if text is None:
        return None

    s = str(text).strip()
    if not s:
        return None

    s, _ = extract_single_call_k_retry_actions(s)
    if not s:
        return None
    s = rewrite_legacy_expected_got_text(
        s,
        task_type=task_type,
        task_id=task_id,
        get_task_info_fn=get_task_info_fn,
    )

    def _replace_big_html_block(match):
        block = match.group(0)
        if len(block) < 300:
            return block
        return f"[HTML document omitted ({len(block)} chars)]"

    s = re.sub(
        r"<!DOCTYPE\s+html.*?</html>",
        _replace_big_html_block,
        s,
        flags=re.IGNORECASE | re.DOTALL,
    )
    s = re.sub(
        r"<html\b.*?</html>",
        _replace_big_html_block,
        s,
        flags=re.IGNORECASE | re.DOTALL,
    )
    s = re.sub(
        r"<!DOCTYPE\s+html.*$",
        _replace_big_html_block,
        s,
        flags=re.IGNORECASE | re.DOTALL,
    )

    if truncate:
        max_total_chars = 1500
        max_lines = 14
        max_line_chars = 260

        lines = s.splitlines() or [s]
        clipped_lines = []
        for line in lines[:max_lines]:
            if len(line) > max_line_chars:
                omitted = len(line) - max_line_chars
                clipped_lines.append(f"{line[:max_line_chars]}... [truncated {omitted} chars]")
            else:
                clipped_lines.append(line)
        if len(lines) > max_lines:
            clipped_lines.append(f"... [truncated {len(lines) - max_lines} lines]")

        s = "\n".join(clipped_lines)

        if len(s) > max_total_chars:
            omitted = len(s) - max_total_chars
            s = f"{s[:max_total_chars]}... [truncated {omitted} chars]"

    return s


def render_markdown_fragment(md_content: Optional[str]) -> Optional[str]:
    if not md_content:
        return None
    if _markdown_lib:
        try:
            return _markdown_lib.markdown(
                md_content,
                extensions=["extra", "nl2br", "sane_lists"],
            )
        except Exception:
            pass
    return "<pre>" + html.escape(md_content) + "</pre>"


def get_diagnosis_task_context(diagnosis: dict) -> tuple[Optional[str], Optional[str]]:
    source_bundle = diagnosis.get("source_bundle")
    if not isinstance(source_bundle, dict):
        return None, None
    task_type = source_bundle.get("task_type")
    task_id = source_bundle.get("task_id")
    return (
        str(task_type).strip() if task_type else None,
        str(task_id).strip() if task_id else None,
    )


def render_diagnosis_report_markdown(diagnosis: dict) -> str:
    """Render a compact markdown report from normalized diagnosis fields."""
    lines = ["# LLM failure diagnosis", ""]
    summary = str(diagnosis.get("summary") or "").strip()
    suggestion = str(diagnosis.get("suggestion") or "").strip()
    root_causes = diagnosis.get("root_causes") or []

    if summary:
        lines.append("## Summary")
        lines.append(summary)
        lines.append("")
    if suggestion:
        lines.append("## Suggestion")
        lines.append(suggestion)
        lines.append("")
    if root_causes:
        lines.append("## Root causes (most important to least important)")
        for idx, cause in enumerate(root_causes, start=1):
            if not isinstance(cause, dict):
                continue
            lines.append(f"{idx}. Category: {cause.get('category') or 'other'}")
            err_step = cause.get("error_step")
            lines.append(f"Error step: {err_step if err_step is not None else 'unknown'}")
            details = str(cause.get("details") or "").strip()
            if details:
                lines.append(details)
            lines.append("")
    return "\n".join(lines).strip() + "\n"


def load_task_llm_diagnosis(
    result_dir: str,
    load_saved_llm_diagnosis_fn: Callable[[str], Optional[dict]],
    get_task_info_fn: Optional[Callable[[str, str], Optional[dict]]] = None,
) -> Optional[dict]:
    diagnosis = load_saved_llm_diagnosis_fn(result_dir)
    if not diagnosis:
        return None
    task_type, task_id = get_diagnosis_task_context(diagnosis)

    summary = rewrite_misleading_gold_filename_claim(
        diagnosis.get("summary"),
        task_type=task_type,
        task_id=task_id,
        get_task_info_fn=get_task_info_fn,
    )
    diagnosis["summary"] = sanitize_explanation_text(
        summary,
        task_type=task_type,
        task_id=task_id,
        truncate=False,
        get_task_info_fn=get_task_info_fn,
    )

    suggestion = rewrite_misleading_gold_filename_claim(
        diagnosis.get("suggestion"),
        task_type=task_type,
        task_id=task_id,
        get_task_info_fn=get_task_info_fn,
    )
    diagnosis["suggestion"] = sanitize_explanation_text(
        suggestion,
        task_type=task_type,
        task_id=task_id,
        truncate=False,
        get_task_info_fn=get_task_info_fn,
    )

    for cause in diagnosis.get("root_causes") or []:
        if not isinstance(cause, dict):
            continue
        details = rewrite_misleading_gold_filename_claim(
            cause.get("details"),
            task_type=task_type,
            task_id=task_id,
            get_task_info_fn=get_task_info_fn,
        )
        cause["details"] = sanitize_explanation_text(
            details,
            task_type=task_type,
            task_id=task_id,
            truncate=False,
            get_task_info_fn=get_task_info_fn,
        )

    diagnosis["report_markdown"] = render_diagnosis_report_markdown(diagnosis)
    diagnosis["report_html"] = render_markdown_fragment(diagnosis.get("report_markdown"))
    return diagnosis


def load_task_llm_diagnosis_brief(
    result_dir: str,
    load_saved_llm_diagnosis_fn: Callable[[str], Optional[dict]],
    get_task_info_fn: Optional[Callable[[str, str], Optional[dict]]] = None,
) -> Optional[dict]:
    """Load only compact diagnosis fields for fast task-card rendering."""
    diagnosis = load_saved_llm_diagnosis_fn(result_dir)
    if not diagnosis:
        return None
    task_type, task_id = get_diagnosis_task_context(diagnosis)

    root_causes: list[dict] = []
    for cause in diagnosis.get("root_causes") or []:
        if not isinstance(cause, dict):
            continue
        details = rewrite_misleading_gold_filename_claim(
            cause.get("details"),
            task_type=task_type,
            task_id=task_id,
            get_task_info_fn=get_task_info_fn,
        )
        details = sanitize_explanation_text(
            details,
            task_type=task_type,
            task_id=task_id,
            truncate=False,
            get_task_info_fn=get_task_info_fn,
        )
        root_causes.append(
            {
                "category": str(cause.get("category") or "other"),
                "error_step": cause.get("error_step"),
                "details": details,
            }
        )

    return {
        "summary": sanitize_explanation_text(
            rewrite_misleading_gold_filename_claim(
                diagnosis.get("summary"),
                task_type=task_type,
                task_id=task_id,
                get_task_info_fn=get_task_info_fn,
            ),
            task_type=task_type,
            task_id=task_id,
            truncate=False,
            get_task_info_fn=get_task_info_fn,
        ),
        "root_causes": root_causes[:3],
        "analysis_model": diagnosis.get("analysis_model"),
        "generated_at": diagnosis.get("generated_at"),
    }
