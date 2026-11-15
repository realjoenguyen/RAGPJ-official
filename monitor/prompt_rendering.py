"""Build screenshot-aware prompt-log views for task prompt pages."""

from __future__ import annotations

import glob
from task_status_common import resolve_image_variant
import hashlib
import json
import os
import re
import sys
from typing import Any, Optional

try:
    # Running tests/monitor standalone does not always put the repo root on
    # sys.path; add it so the mm_agents resize-config lookup below works.
    _REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)
except Exception:
    pass

try:
    from mm_agents.gta1.utils.image_utils import get_resize_factor
except Exception:
    get_resize_factor = None  # type: ignore[assignment]



_PROMPT_SECTION_SPLIT_RE = re.compile(r"\n={50,}\n")
_PROMPT_HEADER_RE = re.compile(r"^(\w+)(?:\s+\(step\s+(\d+)\))?$")
_SCREENSHOT_TOKEN_RE = re.compile(r"\[screenshot\]")
_SAME_SCREENSHOT_RE = re.compile(
    r"<SAME SCREENSHOT WITH ((?:STEP|IMAGE)\s+(\d+))>",
    flags=re.I,
)
_SCREENSHOT_OR_SAME_RE = re.compile(
    rf"{_SCREENSHOT_TOKEN_RE.pattern}|{_SAME_SCREENSHOT_RE.pattern}",
    flags=re.I,
)
_STEP_HEADER_RE = re.compile(r"\bStep\s+(\d+)(?::|\s+Screenshot:)")
_CURRENT_STEP_FOOTER_RE = re.compile(
    r"\bYou\s+are\s+on\s+step\s+(\d+)\s+of\s+maximum\s+\d+\s+steps?\s*\.\s*$",
    flags=re.I | re.M,
)
_TASK_INSTRUCTION_RE = re.compile(
    r"(?:^\s*#\s*TASK\s+INSTRUCTION\s*$|^\s*TASK\s+INSTRUCTION\s*:)\s*"
    r"(.*?)(?=\n[ \t]*(?:"
    r"#\s*(?:TASK\s+INSTRUCTION|TUTORIAL(?:\s+EVIDENCE)?|"
    r"STEP\s+HISTORY|HISTORY|CURRENT\s+SCREENSHOT|CURRENT\s+STEP|"
    r"STEP|CANDIDATE\s+ACTION(?:S)?|CANDIDATE\s+THOUGHT\s+AND\s+ACTION|"
    r"SIMULATED\s+ROLLOUT\s+TRAJECTORIES|YOUR\s+TASK|OUTPUT\s+FORMAT)\b|"
    r"TASK\s+INSTRUCTION\s*:|TUTORIAL\s+EVIDENCE\b|CURRENT\s+STEP\b|"
    r"HERE\s+IS\s+THE\s+HISTORY\s+UNTIL\s+NOW:)|\Z)",
    flags=re.I | re.S | re.M,
)
_TASK_INSTRUCTION_HEADER_RE = re.compile(
    r"^\s*#\s*TASK\s+INSTRUCTION\s*$|^\s*TASK\s+INSTRUCTION\s*:",
    flags=re.I | re.M,
)
_CANDIDATE_ACTION_HEADER_RE = re.compile(
    r"^\s*#\s*Candidate (?:thought and )?action\s*$", flags=re.I | re.M
)
_CANDIDATE_ACTION_RE = re.compile(
    r"^\s*Action:\s*(.*?)(?=^\s*#\s*Your task\s*$|\Z)",
    flags=re.I | re.M | re.S,
)
_MD_IMAGE_PATTERN = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_MD_IMAGE_WITH_ALT_PATTERN = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_TUTORIAL_MARKERS = (
    "# TUTORIAL",
    "# TUTORIAL EVIDENCE",
    "TUTORIAL EVIDENCE",
    "TUTORIAL/REFERENCE",
)
_TUTORIAL_CLOSE_MARKERS = (
    "# TASK INSTRUCTION",
    "TASK INSTRUCTION:",
    "# TASK OBJECTIVE",
    "# HISTORY",
    "# STEP HISTORY",
    "# CURRENT SCREENSHOT",
    "# CURRENT STEP",
    "CURRENT STEP",
    "# CANDIDATE ACTION",
    "# CANDIDATE ACTIONS",
    "# CANDIDATE THOUGHT AND ACTION",
    "# SIMULATED ROLLOUT TRAJECTORIES",
    "# YOUR TASK",
    "# STEP",
    "# OUTPUT FORMAT",
)


def build_prompt_view(
    content: str,
    result_dir: Optional[str],
    *,
    component: Optional[str] = None,
    task_type: Optional[str] = None,
    task_id: Optional[str] = None,
) -> dict[str, Any]:
    """Return prompt sections split into text and screenshot image parts."""
    steps = _load_traj_steps(result_dir)
    dedupe_screenshots = _prompt_screenshot_dedupe_enabled(result_dir)
    tutorial_image_paths = tutorial_image_paths_for_task(task_type, task_id)
    tutorial_parts = tutorial_markdown_parts_for_task(task_type, task_id)
    sections = []
    section_occurrences: dict[tuple[str, Optional[int]], int] = {}
    for section in _iter_prompt_sections(content or "", component=component):
        section_key = (section["component"], section["step"])
        section_occurrence = section_occurrences.get(section_key, 0)
        section_occurrences[section_key] = section_occurrence + 1
        screenshot_refs = _resolve_section_screenshots(
            section["body"],
            section_component=section["component"],
            section_step=section["step"],
            steps=steps,
            result_dir=result_dir,
            section_occurrence=section_occurrence,
            tutorial_image_paths=tutorial_image_paths,
        )
        response = _resolve_section_response(
            section["component"],
            section["step"],
            steps,
            section["body"],
            section_occurrence=section_occurrence,
        )
        sections.append(
            {
                "header": section["header"],
                "component": section["component"],
                "step": section["step"],
                "parts": _split_body_parts(
                    section["body"],
                    screenshot_refs,
                    component=section["component"],
                    section_step=section["step"],
                    steps=steps,
                    result_dir=result_dir,
                    dedupe_screenshots=dedupe_screenshots,
                    tutorial_parts=tutorial_parts,
                    require_resolvable_tutorial_images=False,
                ),
                "response": response,
            }
        )

    if sections:
        return {"sections": sections}

    fallback_section_step = _sectionless_current_step(content or "")
    screenshot_refs = _resolve_section_screenshots(
        content or "",
        section_component=(component or "unknown"),
        section_step=fallback_section_step,
        steps=steps,
        result_dir=result_dir,
        tutorial_image_paths=tutorial_image_paths,
    )
    response = _resolve_section_response(
        component or "unknown",
        None,
        steps,
        content or "",
    )
    return {
        "sections": [
            {
                "header": component or "Prompt",
                "component": component or "unknown",
                "step": None,
                "parts": _split_body_parts(
                    content or "",
                    screenshot_refs,
                    component=component or "unknown",
                    section_step=fallback_section_step,
                    steps=steps,
                    result_dir=result_dir,
                    dedupe_screenshots=dedupe_screenshots,
                    tutorial_parts=tutorial_parts,
                    require_resolvable_tutorial_images=False,
                ),
                "response": response,
            }
        ]
    }


def build_run_prompt_view(
    content: str,
    run_result_dir: Optional[str],
    *,
    component: Optional[str] = None,
) -> dict[str, Any]:
    """Return a worker-log prompt view with each section mapped to its task."""
    task_index = _build_instruction_task_index(run_result_dir)
    steps_cache: dict[str, dict[int, dict[str, Any]]] = {}
    tutorial_paths_cache: dict[tuple[str, str], list[str]] = {}
    tutorial_parts_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
    sections = []
    section_occurrences: dict[tuple[str, str, Optional[int]], int] = {}
    current_task: Optional[dict[str, str]] = None
    component_filter = (component or "").strip().lower()

    for section in _iter_prompt_sections(content or "", component=component):
        section_instruction = _extract_task_instruction_from_prompt_body(
            section["body"]
        )
        if section_instruction:
            current_task = task_index.get(
                _normalize_prompt_task_instruction(section_instruction)
            )

        if component_filter and section["component"] != component_filter:
            continue

        result_dir = current_task.get("result_dir") if current_task else None
        task_type = current_task.get("task_type") if current_task else None
        task_id = current_task.get("task_id") if current_task else None
        section_key = (result_dir or "", section["component"], section["step"])
        section_occurrence = section_occurrences.get(section_key, 0)
        section_occurrences[section_key] = section_occurrence + 1
        if result_dir and result_dir not in steps_cache:
            steps_cache[result_dir] = _load_traj_steps(result_dir)
        steps = steps_cache.get(result_dir or "", {})
        dedupe_screenshots = _prompt_screenshot_dedupe_enabled(result_dir)
        tutorial_image_paths: list[str] = []
        tutorial_parts: list[dict[str, Any]] = []
        if task_type and task_id:
            tutorial_key = (task_type, task_id)
            if tutorial_key not in tutorial_paths_cache:
                tutorial_paths_cache[tutorial_key] = tutorial_image_paths_for_task(
                    task_type,
                    task_id,
                )
            if tutorial_key not in tutorial_parts_cache:
                tutorial_parts_cache[tutorial_key] = tutorial_markdown_parts_for_task(
                    task_type,
                    task_id,
                )
            tutorial_image_paths = tutorial_paths_cache[tutorial_key]
            tutorial_parts = tutorial_parts_cache[tutorial_key]
        screenshot_refs = _resolve_section_screenshots(
            section["body"],
            section_component=section["component"],
            section_step=section["step"],
            steps=steps,
            result_dir=result_dir,
            section_occurrence=section_occurrence,
            tutorial_image_paths=tutorial_image_paths,
        )
        parts = _split_body_parts(
            section["body"],
            screenshot_refs,
            component=section["component"],
            section_step=section["step"],
            steps=steps,
            result_dir=result_dir,
            dedupe_screenshots=dedupe_screenshots,
            tutorial_parts=tutorial_parts,
            require_resolvable_tutorial_images=True,
        )
        if current_task:
            for part in parts:
                if part.get("kind") == "image":
                    part["task_type"] = current_task.get("task_type")
                    part["task_id"] = current_task.get("task_id")
        response = _resolve_section_response(
            section["component"],
            section["step"],
            steps,
            section["body"],
            section_occurrence=section_occurrence,
        )
        sections.append(
            {
                "header": section["header"],
                "component": section["component"],
                "step": section["step"],
                "task_type": current_task.get("task_type") if current_task else None,
                "task_id": current_task.get("task_id") if current_task else None,
                "parts": parts,
                "response": response,
            }
        )

    return {"sections": sections}


def _tutorial_dir_for_task(
    task_type: Optional[str],
    task_id: Optional[str],
) -> Optional[str]:
    if not task_type or not task_id:
        return None
    try:
        from task_data import get_tutorial_dir_for_task
    except Exception:
        return None
    try:
        tutorial_dir = get_tutorial_dir_for_task(str(task_type), str(task_id))
    except Exception:
        return None
    return tutorial_dir if tutorial_dir and os.path.isdir(tutorial_dir) else None


def tutorial_image_paths_for_task(
    task_type: Optional[str],
    task_id: Optional[str],
) -> list[str]:
    tutorial_dir = _tutorial_dir_for_task(task_type, task_id)
    if not tutorial_dir:
        return []
    md_path = os.path.join(tutorial_dir, "article_markdown.md")
    url_to_paths, downloaded_paths = _tutorial_image_context(tutorial_dir)

    try:
        with open(md_path, "r", encoding="utf-8", errors="replace") as f:
            markdown_text = f.read()
    except OSError:
        return downloaded_paths

    ordered_paths: list[str] = []
    for match in _MD_IMAGE_PATTERN.finditer(markdown_text):
        ref = match.group(1).strip()
        path = _resolve_tutorial_image_ref(tutorial_dir, ref, url_to_paths)
        if path and os.path.isfile(path):
            ordered_paths.append(path)
    return ordered_paths or downloaded_paths


def tutorial_markdown_parts_for_task(
    task_type: Optional[str],
    task_id: Optional[str],
) -> list[dict[str, Any]]:
    tutorial_dir = _tutorial_dir_for_task(task_type, task_id)
    if not tutorial_dir:
        return []
    md_path = os.path.join(tutorial_dir, "article_markdown.md")
    try:
        with open(md_path, "r", encoding="utf-8", errors="replace") as f:
            markdown_text = f.read()
    except OSError:
        return []

    url_to_paths, _downloaded_paths = _tutorial_image_context(tutorial_dir)
    parts: list[dict[str, Any]] = []
    cursor = 0
    image_idx = 0
    for match in _MD_IMAGE_WITH_ALT_PATTERN.finditer(markdown_text):
        if match.start() > cursor:
            parts.append(
                {"kind": "text", "text": markdown_text[cursor : match.start()]}
            )
        image_idx += 1
        label = match.group(1).strip() or f"Tutorial screenshot {image_idx}"
        ref = match.group(2).strip()
        path = _resolve_tutorial_image_ref(tutorial_dir, ref, url_to_paths)
        parts.append(
            _image_part(
                None,
                path,
                label,
                source="tutorial",
                tutorial_index=image_idx,
            )
        )
        cursor = match.end()
    if cursor < len(markdown_text):
        parts.append({"kind": "text", "text": markdown_text[cursor:]})
    return parts


def _tutorial_image_context(
    tutorial_dir: str,
) -> tuple[dict[str, list[str]], list[str]]:
    images_json_path = os.path.join(tutorial_dir, "images.json")
    repo_root = os.path.dirname(os.path.dirname(__file__))
    url_to_paths: dict[str, list[str]] = {}
    downloaded_paths: list[str] = []

    if not os.path.isfile(images_json_path):
        return url_to_paths, downloaded_paths

    try:
        with open(images_json_path, "r", encoding="utf-8") as f:
            images_data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return url_to_paths, downloaded_paths

    for item in images_data.get("downloaded") or []:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        if not path:
            continue
        abs_path = os.path.normpath(os.path.join(repo_root, str(path)))
        if not os.path.isfile(abs_path):
            continue
        downloaded_paths.append(abs_path)
        url = (item.get("url") or "").strip()
        if url:
            url_to_paths.setdefault(url, []).append(abs_path)
    return url_to_paths, downloaded_paths


def _resolve_tutorial_image_ref(
    tutorial_dir: str,
    ref: str,
    url_to_paths: dict[str, list[str]],
) -> Optional[str]:
    if ref.startswith(("http://", "https://")):
        paths = url_to_paths.get(ref)
        if not paths:
            return None
        return paths.pop(0) if len(paths) > 1 else paths[0]
    return os.path.normpath(os.path.join(tutorial_dir, ref))


def _iter_prompt_sections(content: str, *, component: Optional[str]):
    parts = _PROMPT_SECTION_SPLIT_RE.split(content)
    i = 1
    while i < len(parts) - 1:
        header_block = parts[i].strip()
        body = (parts[i + 1] if i + 1 < len(parts) else "").strip()
        header_line = header_block.splitlines()[0].strip() if header_block else ""
        match = _PROMPT_HEADER_RE.match(header_line)
        section_component = (
            match.group(1).lower()
            if match
            else (component or "unknown").strip().lower()
        )
        step = int(match.group(2)) if match and match.group(2) else None
        yield {
            "component": section_component,
            "header": header_block or (component or "Prompt"),
            "body": body,
            "step": step,
        }
        i += 2


def _load_traj_steps(result_dir: Optional[str]) -> dict[int, dict[str, Any]]:
    if not result_dir:
        return {}
    traj_path = os.path.join(result_dir, "traj.jsonl")
    if not os.path.isfile(traj_path):
        return {}

    steps: dict[int, dict[str, Any]] = {}
    try:
        with open(traj_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                step_num = _coerce_int(row.get("step_num"))
                if step_num is not None:
                    steps[step_num] = row
    except OSError:
        return {}
    return steps


def _build_instruction_task_index(
    run_result_dir: Optional[str],
) -> dict[str, dict[str, str]]:
    if not run_result_dir or not os.path.isdir(run_result_dir):
        return {}

    index: dict[str, dict[str, str]] = {}
    try:
        task_types = sorted(os.listdir(run_result_dir))
    except OSError:
        return {}
    for task_type in task_types:
        type_dir = os.path.join(run_result_dir, task_type)
        if not os.path.isdir(type_dir):
            continue
        try:
            task_ids = sorted(os.listdir(type_dir))
        except OSError:
            continue
        for task_id in task_ids:
            result_dir = os.path.join(type_dir, task_id)
            if not os.path.isdir(result_dir):
                continue
            instruction = _read_result_dir_instruction(result_dir)
            instruction_key = _normalize_prompt_task_instruction(instruction)
            if instruction_key and instruction_key not in index:
                index[instruction_key] = {
                    "task_type": task_type,
                    "task_id": task_id,
                    "result_dir": result_dir,
                }
    return index


def _read_result_dir_instruction(result_dir: str) -> Optional[str]:
    traj_path = os.path.join(result_dir, "traj.jsonl")
    if not os.path.isfile(traj_path):
        return None
    try:
        with open(traj_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                instruction = row.get("instruction")
                if instruction:
                    return str(instruction)
    except OSError:
        return None
    return None


def _normalize_prompt_task_instruction(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _extract_task_instruction_from_prompt_body(body: str) -> Optional[str]:
    match = _TASK_INSTRUCTION_RE.search(body or "")
    if not match:
        return None
    instruction = match.group(1).strip()
    return instruction or None


def _task_instruction_start_index(body: str) -> int:
    match = _TASK_INSTRUCTION_HEADER_RE.search(body or "")
    return match.start() if match else -1


def _resolve_section_screenshots(
    body: str,
    *,
    section_component: str,
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    result_dir: Optional[str],
    section_occurrence: Optional[int] = None,
    tutorial_image_paths: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    refs = []
    component = (section_component or "").strip().lower()
    section_candidate_idx = None
    tutorial_image_idx = 0
    if component == "gt_horizon_policy":
        _parent_step, section_step_data = _resolve_gt_horizon_parent_step(
            section_step,
            steps,
            body,
        )
        section_candidate_idx = _match_gt_horizon_candidate_index(
            body,
            section_step_data.get("gt_rollouts_actions"),
        )
        if section_candidate_idx is None:
            section_candidate_idx = _gt_horizon_candidate_idx_for_occurrence(
                section_step_data.get("gt_horizon_raw_responses"),
                section_step,
                section_occurrence,
            )
    for match in _SCREENSHOT_TOKEN_RE.finditer(body or ""):
        if _is_tutorial_screenshot_position(body or "", match.start()):
            path = _list_item(tutorial_image_paths or [], tutorial_image_idx)
            refs.append(
                {
                    "path": path,
                    "label": f"Tutorial screenshot {tutorial_image_idx + 1}",
                    "source": "tutorial",
                    "tutorial_index": tutorial_image_idx + 1,
                }
            )
            tutorial_image_idx += 1
            continue
        context = body[: match.start()]
        path, label, is_history = _resolve_screenshot_for_context(
            context,
            component=component,
            section_step=section_step,
            steps=steps,
            result_dir=result_dir,
            candidate_idx=section_candidate_idx,
        )
        refs.append({"path": path, "label": label, "is_history": is_history})
    return refs


def _is_tutorial_screenshot_position(body: str, pos: int) -> bool:
    context = (body or "")[: max(0, pos)]
    last_tutorial = _last_marker_index(context, _TUTORIAL_MARKERS)
    if last_tutorial < 0:
        return False
    return _last_marker_index(context, _TUTORIAL_CLOSE_MARKERS) <= last_tutorial


def _resolve_section_response(
    section_component: str,
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    section_body: str = "",
    *,
    section_occurrence: Optional[int] = None,
) -> Optional[dict[str, str]]:
    if section_step is None:
        return None
    step_data = steps.get(section_step) or {}
    component = (section_component or "").strip().lower()

    response_text = ""
    title = "LLM response"
    if component == "policy":
        raw_policy_responses = step_data.get("raw_policy_responses")
        response_text = _format_raw_policy_responses(raw_policy_responses)
        if response_text:
            title = (
                "Raw LLM response"
                if not isinstance(raw_policy_responses, (list, tuple))
                or len(raw_policy_responses) == 1
                else f"Raw LLM responses ({len(raw_policy_responses)} calls)"
            )
        else:
            policy_responses = step_data.get("policy_responses")
            if (
                isinstance(policy_responses, (list, tuple))
                and len(policy_responses) > 1
            ):
                response_text = _format_policy_responses(
                    policy_responses, step_data.get("response")
                )
                title = f"LLM responses ({len(policy_responses)} candidates)"
            else:
                response_text = _first_nonempty_text(step_data.get("response"))
    elif component == "gt_horizon_policy":
        parent_step, horizon_step_data = _resolve_gt_horizon_parent_step(
            section_step,
            steps,
            section_body,
        )
        candidate_idx = _match_gt_horizon_candidate_index(
            section_body,
            horizon_step_data.get("gt_rollouts_actions"),
        )
        matches = _matching_gt_horizon_raw_responses(
            horizon_step_data.get("gt_horizon_raw_responses"),
            section_step,
            candidate_idx,
            section_occurrence=section_occurrence,
        )
        response_text = _format_gt_horizon_raw_responses(matches)
        if response_text:
            title = (
                "GT horizon raw LLM response"
                if len(matches) == 1
                else f"GT horizon raw LLM responses ({len(matches)} calls)"
            )
        else:
            response_text = _format_gt_horizon_actions(
                horizon_step_data.get("gt_rollouts_actions"),
                horizon_step_data.get("gt_rollouts_thoughts"),
                section_step,
                parent_step,
                candidate_idx,
            )
            if response_text:
                title = "GT horizon parsed response (raw not recorded)"
    elif component == "grounding":
        response_text = _format_grounding_response(step_data)
    elif component in {"rwom_rollout", "webdreamer_world_model", "webdreamer_value"}:
        response_text = _format_rwom_rollout_response(step_data, section_body)
    elif component in {"judge", "gt_judge", "rwom_judge"}:
        raw_response_fields = {
            "judge": ("raw_judge_response",),
            "gt_judge": ("raw_gt_judge_response",),
            "rwom_judge": ("raw_rwom_judge_response",),
        }[component]
        response_text = _first_nonempty_text(
            *(step_data.get(field) for field in raw_response_fields)
        )
        if response_text:
            title = "Raw LLM response"
        else:
            response_text = _first_nonempty_text(step_data.get("select_decision"))
    else:
        response_text = _first_nonempty_text(step_data.get("response"))

    if not response_text:
        return None
    return {"title": title, "text": response_text}


def _format_raw_policy_responses(raw_policy_responses: Any) -> str:
    if not isinstance(raw_policy_responses, (list, tuple)):
        return _first_nonempty_text(raw_policy_responses)
    blocks = []
    for idx, raw in enumerate(raw_policy_responses):
        text = _first_nonempty_text(raw)
        if not text:
            continue
        if len(raw_policy_responses) == 1:
            blocks.append(text)
        else:
            blocks.append(f"=== Raw response {idx} ===\n{text}")
    return "\n\n".join(blocks)


def _format_policy_responses(
    policy_responses: list[Any], selected_response: Any
) -> str:
    selected_text = _first_nonempty_text(selected_response)
    blocks = []
    for idx, raw in enumerate(policy_responses):
        text = _first_nonempty_text(raw)
        if not text:
            continue
        marker = " (selected)" if selected_text and text == selected_text else ""
        blocks.append(f"=== Candidate {idx}{marker} ===\n{text}")
    return "\n\n".join(blocks)


def _resolve_gt_horizon_parent_step(
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    section_body: str = "",
    target_step: Optional[int] = None,
) -> tuple[Optional[int], dict[str, Any]]:
    if section_step is None:
        return None, {}

    match_step = target_step or section_step
    history_actions = _extract_gt_horizon_history_actions(section_body)
    if history_actions:
        best_match: tuple[tuple[int, int, int], int, dict[str, Any]] | None = None
        for step_num in sorted(steps, reverse=True):
            if step_num >= match_step:
                continue
            step_data = steps.get(step_num) or {}
            if not _step_has_gt_horizon_data(step_data):
                continue
            rollout_action_count = match_step - step_num
            if rollout_action_count < 1 or rollout_action_count > len(history_actions):
                continue
            candidate_idx = _match_gt_horizon_candidate_index(
                section_body,
                step_data.get("gt_rollouts_actions"),
                action_count=rollout_action_count,
            )
            if candidate_idx is not None:
                score = (
                    1
                    if _gt_horizon_raw_responses_include_prompt_step(
                        step_data.get("gt_horizon_raw_responses"),
                        match_step,
                    )
                    else 0,
                    rollout_action_count,
                    step_num,
                )
                if best_match is None or score > best_match[0]:
                    best_match = (score, step_num, step_data)
        if best_match is not None:
            return best_match[1], best_match[2]
    elif target_step is not None and target_step < section_step:
        step_data = steps.get(target_step) or {}
        if _step_has_gt_horizon_data(step_data):
            return target_step, step_data

    best_step_num = None
    for step_num, step_data in steps.items():
        if step_num >= match_step:
            continue
        if not _step_has_gt_horizon_data(step_data):
            continue
        if best_step_num is None or step_num > best_step_num:
            best_step_num = step_num

    if best_step_num is None:
        return None, {}
    return best_step_num, steps.get(best_step_num) or {}


def _step_has_gt_horizon_data(step_data: dict[str, Any]) -> bool:
    return bool(
        step_data.get("gt_horizon_raw_responses")
        or step_data.get("gt_rollouts_actions")
        or step_data.get("gt_rollouts")
    )


def _gt_horizon_raw_responses_include_prompt_step(
    raw_responses: Any,
    prompt_step: Optional[int],
) -> bool:
    if prompt_step is None or not isinstance(raw_responses, (list, tuple)):
        return False
    for item in raw_responses:
        if not isinstance(item, dict):
            continue
        if _coerce_int(item.get("prompt_step")) == prompt_step:
            return True
    return False


def _matching_gt_horizon_raw_responses(
    raw_responses: Any,
    section_step: Optional[int],
    candidate_idx: Optional[int] = None,
    *,
    section_occurrence: Optional[int] = None,
) -> list[Any]:
    if not isinstance(raw_responses, (list, tuple)):
        text = _first_nonempty_text(raw_responses)
        return [text] if text else []

    matches = []
    for item in raw_responses:
        if isinstance(item, dict):
            prompt_step = _coerce_int(item.get("prompt_step"))
            if (
                section_step is not None
                and prompt_step is not None
                and prompt_step != section_step
            ):
                continue
            item_candidate_idx = _coerce_int(item.get("candidate_idx"))
            if (
                candidate_idx is not None
                and item_candidate_idx is not None
                and item_candidate_idx != candidate_idx
            ):
                continue
            text = _first_nonempty_text(
                item.get("response"),
                item.get("raw_response"),
                item.get("content"),
            )
            if text:
                matches.append(item)
            continue

        text = _first_nonempty_text(item)
        if text:
            matches.append(text)
    if (
        candidate_idx is None
        and section_occurrence is not None
        and 0 <= section_occurrence < len(matches)
    ):
        return [matches[section_occurrence]]
    return matches


def _gt_horizon_candidate_idx_for_occurrence(
    raw_responses: Any,
    section_step: Optional[int],
    section_occurrence: Optional[int],
) -> Optional[int]:
    if section_occurrence is None:
        return None

    matches = _matching_gt_horizon_raw_responses(raw_responses, section_step)
    if not 0 <= section_occurrence < len(matches):
        return None

    item = matches[section_occurrence]
    if not isinstance(item, dict):
        return None
    return _coerce_int(item.get("candidate_idx"))


def _format_gt_horizon_raw_responses(raw_responses: list[Any]) -> str:
    blocks = []
    multiple = len(raw_responses) > 1
    for idx, item in enumerate(raw_responses):
        if isinstance(item, dict):
            text = _first_nonempty_text(
                item.get("response"),
                item.get("raw_response"),
                item.get("content"),
            )
            if not text:
                continue
            labels = []
            candidate_idx = item.get("candidate_idx")
            if candidate_idx is not None:
                labels.append(f"Candidate {candidate_idx}")
            horizon_index = item.get("horizon_index")
            if horizon_index is not None:
                labels.append(f"horizon {horizon_index}")
            if item.get("retry"):
                labels.append("retry")
            header = " ".join(labels) if labels else f"Raw response {idx}"
            block = f"=== {header} ===\n{text}" if multiple or labels else text
            action = _first_nonempty_text(item.get("action"))
            if action:
                block += f"\n\nParsed action:\n{action}"
            parse_errors = item.get("parse_errors")
            if parse_errors:
                block += "\n\nParse errors:\n" + _first_nonempty_text(parse_errors)
            blocks.append(block)
            continue

        text = _first_nonempty_text(item)
        if text:
            blocks.append(f"=== Raw response {idx} ===\n{text}" if multiple else text)
    return "\n\n".join(blocks)


def _format_gt_horizon_actions(
    rollout_actions: Any,
    rollout_thoughts: Any,
    section_step: Optional[int],
    parent_step: Optional[int],
    candidate_idx: Optional[int] = None,
) -> str:
    if (
        section_step is None
        or parent_step is None
        or not isinstance(rollout_actions, (list, tuple))
    ):
        return ""

    action_idx = section_step - parent_step
    if action_idx < 1:
        return ""

    blocks = []
    candidate_indexes = (
        [candidate_idx] if candidate_idx is not None else range(len(rollout_actions))
    )
    for idx in candidate_indexes:
        candidate_actions = _list_item(rollout_actions, idx)
        action = _list_item(candidate_actions, action_idx)
        text = _first_nonempty_text(action)
        if text:
            thought = _first_nonempty_text(
                _list_item(_list_item(rollout_thoughts, idx), action_idx)
            )
            block = f"Candidate {idx} horizon {action_idx}:"
            if thought:
                block += f"\nThought:\n{thought}"
            block += f"\nAction:\n{text}"
            blocks.append(block)
    return "\n\n".join(blocks)


def _match_gt_horizon_candidate_index(
    section_body: str,
    rollout_actions: Any,
    *,
    action_count: Optional[int] = None,
) -> Optional[int]:
    if not isinstance(rollout_actions, (list, tuple)):
        return None

    section_actions = _extract_gt_horizon_history_actions(section_body)
    if not section_actions:
        return None

    normalized_section_actions = [
        _normalize_action_for_match(action) for action in section_actions
    ]
    if action_count is None:
        max_rollout_actions = max(
            (
                len(actions)
                for actions in rollout_actions
                if isinstance(actions, (list, tuple))
            ),
            default=0,
        )
        action_counts = range(
            min(max_rollout_actions, len(normalized_section_actions)),
            0,
            -1,
        )
    else:
        action_counts = [action_count]

    for idx, candidate_actions in enumerate(rollout_actions):
        if not isinstance(candidate_actions, (list, tuple)):
            continue
        for count in action_counts:
            if count < 1 or count > len(candidate_actions):
                continue
            candidate_prefix = [
                _normalize_action_for_match(action)
                for action in candidate_actions[:count]
            ]
            if candidate_prefix == normalized_section_actions[-count:]:
                return idx
    return None


def _extract_gt_horizon_history_actions(section_body: str) -> list[str]:
    actions = []
    for match in re.finditer(
        r"Action:\s*\n(.*?)(?=\n\s*Step\s+\d+:|\n\s*--- message|\n\s*You are on step|\Z)",
        section_body or "",
        flags=re.S,
    ):
        action = _strip_code_fence(match.group(1))
        if action:
            actions.append(action)
    return actions


def _first_nonempty_text(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _format_candidate_list_response(value: Any) -> str:
    if not isinstance(value, (list, tuple)):
        return _first_nonempty_text(value)
    blocks = []
    for idx, item in enumerate(value):
        text = _first_nonempty_text(item)
        if text:
            blocks.append(f"Candidate {idx}:\n{text}")
    return "\n\n".join(blocks)


def _format_rwom_rollout_response(step_data: dict[str, Any], section_body: str) -> str:
    rollouts = step_data.get("rwom_rollouts")
    if not isinstance(rollouts, (list, tuple)):
        return _first_nonempty_text(rollouts)

    candidate_idx = _match_rwom_candidate_index(
        section_body,
        step_data.get("proposed_actions"),
    )
    if candidate_idx is not None and 0 <= candidate_idx < len(rollouts):
        return _first_nonempty_text(rollouts[candidate_idx])
    return _format_candidate_list_response(rollouts)


def _match_rwom_candidate_index(
    section_body: str,
    proposed_actions: Any,
) -> Optional[int]:
    section_action = _extract_rwom_candidate_action(section_body)
    if not section_action or not isinstance(proposed_actions, (list, tuple)):
        return None

    section_action_norm = _normalize_action_for_match(section_action)
    for idx, proposed in enumerate(proposed_actions):
        proposed_action = _candidate_action_text(proposed)
        if _normalize_action_for_match(proposed_action) == section_action_norm:
            return idx
    return None


def _extract_rwom_candidate_action(section_body: str) -> str:
    header = _CANDIDATE_ACTION_HEADER_RE.search(section_body or "")
    if not header:
        return ""
    match = _CANDIDATE_ACTION_RE.search((section_body or "")[header.end() :])
    if not match:
        return ""
    return _strip_code_fence(match.group(1))


def _candidate_action_text(value: Any) -> str:
    if isinstance(value, dict):
        return _first_nonempty_text(value.get("action"))
    return _first_nonempty_text(value)


def _strip_code_fence(text: Any) -> str:
    value = _first_nonempty_text(text)
    fence_match = re.match(r"^```(?:\w+)?\s*(.*?)\s*```$", value, flags=re.S)
    if fence_match:
        return fence_match.group(1).strip()
    return value


def _normalize_action_for_match(action: str) -> str:
    return _strip_code_fence(action).strip()


def _format_grounding_response(step_data: dict[str, Any]) -> str:
    blocks = []
    action = _first_nonempty_text(step_data.get("action"))
    if action:
        blocks.append(f"Grounded action:\n{action}")

    coords_text = _format_grounding_coords(step_data.get("grounding_coords"))
    if coords_text:
        blocks.append(f"Grounding coordinates:\n{coords_text}")
    return "\n\n".join(blocks)


def _format_grounding_coords(value: Any) -> str:
    if not isinstance(value, (list, tuple)):
        return ""
    lines = []
    for item in value:
        if not isinstance(item, dict):
            continue
        x = item.get("x")
        y = item.get("y")
        if x is None or y is None:
            continue
        coord_type = _first_nonempty_text(item.get("type")) or "point"
        lines.append(f"{coord_type}: ({x}, {y})")
    return "\n".join(lines)


def _resolve_screenshot_for_context(
    context: str,
    *,
    component: str,
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    result_dir: Optional[str],
    candidate_idx: Optional[int] = None,
) -> tuple[Optional[str], str, bool]:
    context_tail = context[-600:]
    if component == "gt_judge":
        return _resolve_gt_judge_screenshot(
            context,
            section_step,
            steps,
            result_dir,
        )
    if component == "gt_horizon_policy":
        prompt_step = _nearest_prompt_step(context)
        path = _resolve_gt_horizon_screenshot(
            context,
            section_step,
            steps,
            candidate_idx=candidate_idx,
        )
        if path:
            is_history = (
                prompt_step is not None
                and section_step is not None
                and prompt_step < section_step
            )
            return (
                path,
                _label_for_step_context(context_tail, default="GT horizon screenshot"),
                is_history,
            )

    prompt_step = _nearest_prompt_step(context)
    if prompt_step is not None:
        path = _step_screenshot(prompt_step, steps, result_dir)
        return (
            path,
            f"Step {prompt_step} screenshot",
            section_step is not None and prompt_step < section_step,
        )
    if section_step is not None:
        path = _step_screenshot(section_step, steps, result_dir)
        return path, f"Step {section_step} screenshot", False
    return None, "Screenshot", False


def _resolve_gt_judge_screenshot(
    context: str,
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    result_dir: Optional[str],
) -> tuple[Optional[str], str, bool]:
    step_data = steps.get(section_step or -1, {})
    marker_matches = []
    for marker_kind, pattern in (
        ("after_action", r"Screenshot after executing Candidate\s+(\d+)"),
        (
            "initial_action",
            r"Screenshot after Initial action of Candidate\s+(\d+)",
        ),
        (
            "step",
            r"Screenshot after Step\s+(\d+) of Candidate\s+(\d+)",
        ),
    ):
        match = _last_match(pattern, context)
        if match:
            marker_matches.append((match.start(), marker_kind, match))

    if marker_matches:
        _position, marker_kind, match = max(marker_matches, key=lambda item: item[0])
        if marker_kind == "step":
            rollout_step = max(0, int(match.group(1)) - 1)
            candidate_idx = int(match.group(2))
            path = _candidate_rollout_path(
                step_data.get("gt_rollouts"), candidate_idx, rollout_step
            )
            return path, f"Candidate {candidate_idx} step {rollout_step + 1}", False

        candidate_idx = int(match.group(1))
        path = _candidate_rollout_path(step_data.get("gt_rollouts"), candidate_idx, 0)
        label = (
            f"Candidate {candidate_idx} initial action"
            if marker_kind == "initial_action"
            else f"Candidate {candidate_idx} after action"
        )
        return path, label, False

    if "Current state (before any action)" in context:
        path = _list_item(step_data.get("gt_rollouts_state0"), 0)
        return path or step_data.get("screenshot_file"), "Current state", False

    history_step = _nearest_prompt_step(context)
    if history_step is not None:
        path = _step_screenshot(history_step, steps, result_dir)
        return (
            path,
            f"Step {history_step} screenshot",
            section_step is not None and history_step < section_step,
        )

    return None, "GT judge screenshot", False


def _resolve_gt_horizon_screenshot(
    context: str,
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    *,
    candidate_idx: Optional[int] = None,
) -> Optional[str]:
    if section_step is None:
        return None
    prompt_step = _nearest_prompt_step(context) or section_step
    parent_step, step_data = _resolve_gt_horizon_parent_step(
        section_step,
        steps,
        context,
        target_step=prompt_step,
    )
    if parent_step is None:
        return None

    resolved_candidate_idx = candidate_idx
    if resolved_candidate_idx is None:
        resolved_candidate_idx = _match_gt_horizon_candidate_index(
            context,
            step_data.get("gt_rollouts_actions"),
        )
    if resolved_candidate_idx is None:
        resolved_candidate_idx = 0

    if prompt_step <= parent_step:
        return _list_item(
            step_data.get("gt_rollouts_state0"), resolved_candidate_idx
        ) or step_data.get("screenshot_file")

    rollout = _list_item(step_data.get("gt_rollouts"), resolved_candidate_idx)
    if isinstance(rollout, list):
        rollout_idx = min(max(prompt_step - parent_step - 1, 0), len(rollout) - 1)
        return _list_item(rollout, rollout_idx)
    return rollout if isinstance(rollout, str) else None


def _split_body_parts(
    body: str,
    screenshot_refs: list[dict[str, Any]],
    *,
    component: str,
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    result_dir: Optional[str],
    dedupe_screenshots: bool,
    tutorial_parts: Optional[list[dict[str, Any]]] = None,
    require_resolvable_tutorial_images: bool = False,
) -> list[dict[str, Any]]:
    tutorial_region = _tutorial_render_region(
        body or "",
        tutorial_parts,
        require_resolvable_images=require_resolvable_tutorial_images,
    )
    if tutorial_region:
        prefix, suffix = tutorial_region
        non_tutorial_refs = [
            ref for ref in screenshot_refs if ref.get("source") != "tutorial"
        ]
        prefix_ref_count = len(_SCREENSHOT_TOKEN_RE.findall(prefix))
        prefix_refs = non_tutorial_refs[:prefix_ref_count]
        suffix_refs = non_tutorial_refs[prefix_ref_count:]
        parts = _split_body_parts_core(
            prefix,
            prefix_refs,
            component=component,
            section_step=section_step,
            steps=steps,
            result_dir=result_dir,
            dedupe_screenshots=dedupe_screenshots,
        )
        parts.extend(_copy_prompt_parts(tutorial_parts or []))
        parts.extend(
            _split_body_parts_core(
                suffix,
                suffix_refs,
                component=component,
                section_step=section_step,
                steps=steps,
                result_dir=result_dir,
                dedupe_screenshots=dedupe_screenshots,
            )
        )
        return parts
    return _split_body_parts_core(
        body,
        screenshot_refs,
        component=component,
        section_step=section_step,
        steps=steps,
        result_dir=result_dir,
        dedupe_screenshots=dedupe_screenshots,
    )


def _split_body_parts_core(
    body: str,
    screenshot_refs: list[dict[str, Any]],
    *,
    component: str,
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    result_dir: Optional[str],
    dedupe_screenshots: bool,
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    cursor = 0
    image_idx = 0
    seen_image_refs: list[dict[str, Any]] = []
    seen_fingerprints: dict[str, dict[str, Any]] = {}
    fingerprint_cache: dict[str, Optional[str]] = {}
    for match in _SCREENSHOT_OR_SAME_RE.finditer(body or ""):
        if match.start() > cursor:
            parts.append({"kind": "text", "text": body[cursor : match.start()]})
        token = match.group(0)
        same_match = _SAME_SCREENSHOT_RE.fullmatch(token)
        if same_match:
            parts.append({"kind": "text", "text": token})
            ref = _resolve_same_screenshot_ref(
                same_match.group(1),
                seen_image_refs,
                component=component,
                section_step=section_step,
                steps=steps,
                result_dir=result_dir,
            )
            parts.append(
                _image_part(
                    result_dir,
                    ref.get("path"),
                    ref.get("label") or f"FYI {same_match.group(1)} screenshot",
                    fyi=True,
                    source=ref.get("source"),
                    tutorial_index=ref.get("tutorial_index"),
                    is_history=ref.get("is_history", False),
                )
            )
            cursor = match.end()
            continue

        ref = screenshot_refs[image_idx] if image_idx < len(screenshot_refs) else {}
        seen_image_refs.append(ref)
        path = ref.get("path")
        fingerprint = _screenshot_fingerprint(
            result_dir,
            path,
            fingerprint_cache=fingerprint_cache,
        )
        if dedupe_screenshots and fingerprint and ref.get("source") != "tutorial":
            first_ref = seen_fingerprints.get(fingerprint)
            if first_ref:
                first_label = first_ref.get("dedupe_label") or "IMAGE 1"
                parts.append(
                    {
                        "kind": "text",
                        "text": f"<SAME SCREENSHOT WITH {first_label}>",
                    }
                )
                parts.append(
                    _image_part(
                        result_dir,
                        first_ref.get("path"),
                        f"FYI same screenshot as {first_label.title()}",
                        fyi=True,
                        source=first_ref.get("source"),
                        tutorial_index=first_ref.get("tutorial_index"),
                        is_history=first_ref.get("is_history", False),
                    )
                )
                image_idx += 1
                cursor = match.end()
                continue
            seen_fingerprints[fingerprint] = {
                "path": path,
                "dedupe_label": _dedupe_label_for_ref(ref, len(seen_image_refs)),
                "is_history": ref.get("is_history", False),
            }
        if path is None and ref.get("source") == "tutorial":
            image_idx += 1
            cursor = match.end()
            continue
        parts.append(
            _image_part(
                result_dir,
                path,
                ref.get("label") or f"Screenshot {image_idx + 1}",
                source=ref.get("source"),
                tutorial_index=ref.get("tutorial_index"),
                is_history=ref.get("is_history", False),
            )
        )
        image_idx += 1
        cursor = match.end()
    if cursor < len(body or ""):
        parts.append({"kind": "text", "text": (body or "")[cursor:]})
    return parts


def _tutorial_render_region(
    body: str,
    tutorial_parts: Optional[list[dict[str, Any]]],
    *,
    require_resolvable_images: bool = False,
) -> Optional[tuple[str, str]]:
    if not tutorial_parts:
        return None
    if require_resolvable_images and not any(
        part.get("kind") == "image"
        and part.get("path")
        and part.get("exists")
        and part.get("source") == "tutorial"
        for part in tutorial_parts
    ):
        return None
    marker_start = _first_marker_index(body, _TUTORIAL_MARKERS)
    if marker_start < 0:
        return None

    content_start = _line_after(body, marker_start)
    probe = content_start
    while probe < len(body):
        line_end = _line_after(body, probe)
        if body[probe:line_end].strip():
            break
        probe = line_end
    if body[probe:].lstrip().upper().startswith("TUTORIAL EVIDENCE"):
        content_start = _line_after(body, probe)

    close_start = _first_marker_index(
        body,
        _TUTORIAL_CLOSE_MARKERS,
        start=content_start,
    )
    if close_start < 0:
        close_start = len(body)
    return body[:content_start], body[close_start:]


def _first_marker_index(
    text: str,
    markers: tuple[str, ...],
    *,
    start: int = 0,
) -> int:
    indexes = [
        match.start()
        for match in _iter_line_marker_matches(text or "", markers, start=start)
    ]
    return min(indexes) if indexes else -1


def _last_marker_index(
    text: str,
    markers: tuple[str, ...],
    *,
    start: int = 0,
) -> int:
    indexes = [
        match.start()
        for match in _iter_line_marker_matches(text or "", markers, start=start)
    ]
    return max(indexes) if indexes else -1


def _iter_line_marker_matches(text: str, markers: tuple[str, ...], *, start: int = 0):
    # Match prompt section headers, not substrings such as "# TUTORIAL RULES:".
    branches = []
    for marker in markers:
        branch = re.escape(marker)
        if not marker.endswith(":"):
            branch += r"[ \t]*(?::|\(|$)"
        branches.append(branch)
    if not branches:
        return
    pattern = re.compile(r"^[ \t]*(?:" + "|".join(branches) + r")", re.I | re.M)
    yield from pattern.finditer(text, max(0, start))


def _line_after(text: str, pos: int) -> int:
    newline_idx = text.find("\n", pos)
    return len(text) if newline_idx < 0 else newline_idx + 1


def _copy_prompt_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [dict(part) for part in parts]


def _image_part(
    result_dir: Optional[str],
    path: Optional[str],
    label: Optional[str],
    *,
    fyi: bool = False,
    source: Optional[str] = None,
    tutorial_index: Any = None,
    is_history: bool = False,
) -> dict[str, Any]:
    part: dict[str, Any] = {
        "kind": "image",
        "path": path,
        "label": label or "Screenshot",
        "exists": _path_exists(result_dir, path),
    }
    if fyi:
        part["fyi"] = True
    if source:
        part["source"] = source
    if tutorial_index:
        part["tutorial_index"] = tutorial_index
    if source == "tutorial":
        filename = _tutorial_filename_from_path(path)
        if filename:
            part["tutorial_filename"] = filename
    else:
        pixel_config = _run_image_pixel_config(result_dir)
        if pixel_config:
            max_pixels = pixel_config[
                "max_image_history_pixels" if is_history else "max_image_pixels"
            ]
            if max_pixels:
                part["max_pixels"] = max_pixels
                if pixel_config["resize_factor"]:
                    part["resize_factor"] = pixel_config["resize_factor"]
    if _is_absolute_path(path):
        part["is_absolute"] = True
    return part


def _tutorial_filename_from_path(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    normalized = path.replace(os.sep, "/")
    marker = "/images/"
    if marker in normalized:
        return normalized.split(marker, 1)[1]
    return os.path.basename(path)


def _dedupe_label_for_ref(ref: dict[str, Optional[str]], image_num: int) -> str:
    label = str(ref.get("label") or "")
    step_match = re.search(r"\bStep\s+(\d+)\b", label, flags=re.I)
    if step_match:
        return f"STEP {step_match.group(1)}"
    return f"IMAGE {image_num}"


def _resolve_same_screenshot_ref(
    label: str,
    seen_image_refs: list[dict[str, Any]],
    *,
    component: str,
    section_step: Optional[int],
    steps: dict[int, dict[str, Any]],
    result_dir: Optional[str],
) -> dict[str, Any]:
    label = (label or "").strip()
    step_match = re.match(r"STEP\s+(\d+)$", label, flags=re.I)
    if step_match:
        step_num = int(step_match.group(1))
        dedupe_label = f"STEP {step_num}"
        seen_ref = next(
            (
                ref
                for image_num, ref in enumerate(seen_image_refs, start=1)
                if _dedupe_label_for_ref(ref, image_num) == dedupe_label
            ),
            None,
        )
        if seen_ref is not None:
            return {
                "path": seen_ref.get("path"),
                "label": f"FYI same screenshot as Step {step_num}",
                "source": seen_ref.get("source"),
                "tutorial_index": seen_ref.get("tutorial_index"),
                "is_history": seen_ref.get("is_history", False),
            }
        return {
            "path": _step_screenshot(step_num, steps, result_dir),
            "label": f"FYI same screenshot as Step {step_num}",
            "is_history": (section_step is not None and step_num < section_step),
        }

    image_match = re.match(r"IMAGE\s+(\d+)$", label, flags=re.I)
    if image_match:
        image_num = int(image_match.group(1))
        ref = (
            seen_image_refs[image_num - 1]
            if 0 < image_num <= len(seen_image_refs)
            else {}
        )
        return {
            "path": ref.get("path"),
            "label": f"FYI same screenshot as Image {image_num}",
            "source": ref.get("source"),
            "tutorial_index": ref.get("tutorial_index"),
            "is_history": ref.get("is_history", False),
        }

    return {
        "path": None,
        "label": f"FYI same screenshot as {label}",
        "is_history": False,
    }


def _screenshot_fingerprint(
    result_dir: Optional[str],
    path: Optional[str],
    *,
    fingerprint_cache: dict[str, Optional[str]],
) -> Optional[str]:
    if not result_dir or not path:
        return None
    if path in fingerprint_cache:
        return fingerprint_cache[path]
    full_path = path if os.path.isabs(path) else os.path.join(result_dir, path)
    if not os.path.isfile(full_path):
        fingerprint_cache[path] = None
        return None
    digest = hashlib.sha256()
    try:
        with open(full_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        fingerprint_cache[path] = None
        return None
    fingerprint = "sha256:" + digest.hexdigest()
    fingerprint_cache[path] = fingerprint
    return fingerprint


def _prompt_screenshot_dedupe_enabled(result_dir: Optional[str]) -> bool:
    run_dir = _find_run_result_dir(result_dir)
    if not run_dir:
        return True
    args_path = os.path.join(run_dir, "args.json")
    try:
        with open(args_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return True
    if not isinstance(data, dict) or "dedup_screenshots" not in data:
        return True
    return _coerce_bool(data.get("dedup_screenshots"), default=True)


_RUN_IMAGE_PIXEL_CONFIG_CACHE: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}
_RUN_IMAGE_PIXEL_CONFIG_CACHE_MAXSIZE = 64
_GTA1_EXPLICIT_OPTIONS_KEY = "_gta1_explicit_options"
_PARSER_DEFAULT_MAX_IMAGE_HISTORY_PIXELS = 200_000
# Runs whose args.json holds the old 2e5 parser default got the yaml model
# override applied at launch, not saved. These are the overrides as they were
# before ecdf28c0 (2026-10-02) removed them; reading today's yaml would show
# the new 1e6 default for those old runs. Policy match wins over judge match.
_LEGACY_HISTORY_PIXELS_BY_MODEL = {
    "qwen3-vl-32b-instruct-awq": 500_000,
    "qwen3-vl-8b": 1_000_000,
}


def _legacy_history_pixels(data: dict[str, Any]) -> int:
    for model in (data.get("planner_model") or data.get("policy_model"), data.get("judge_model")):
        if not isinstance(model, str):
            continue
        for pattern, pixels in _LEGACY_HISTORY_PIXELS_BY_MODEL.items():
            if pattern in model.casefold():
                return pixels
    return _PARSER_DEFAULT_MAX_IMAGE_HISTORY_PIXELS


def _positive_int(value: Any) -> Optional[int]:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _run_image_pixel_config(result_dir: Optional[str]) -> Optional[dict[str, Any]]:
    """Return {max_image_pixels, max_image_history_pixels, resize_factor} as
    actually applied to the run's LLM messages, read from the run's args.json.
    Used to make inline prompt-log screenshots reflect what the model actually
    received instead of always showing the full-resolution original."""
    if get_resize_factor is None:
        return None
    run_dir = _find_run_result_dir(result_dir)
    if not run_dir:
        return None
    args_path = os.path.join(run_dir, "args.json")
    try:
        mtime = os.stat(args_path).st_mtime
    except OSError:
        return None
    cached = _RUN_IMAGE_PIXEL_CONFIG_CACHE.get(args_path)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        with open(args_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    config: Optional[dict[str, Any]] = None
    if isinstance(data, dict):
        resolved = dict(data)
        explicit_options = data.get(_GTA1_EXPLICIT_OPTIONS_KEY)
        history_pixels_explicit = (
            isinstance(explicit_options, (list, tuple, set))
            and "max_image_history_pixels" in explicit_options
        )
        should_reconstruct_history_pixels = "max_image_history_pixels" not in data or (
            not history_pixels_explicit
            and _positive_int(data.get("max_image_history_pixels"))
            == _PARSER_DEFAULT_MAX_IMAGE_HISTORY_PIXELS
        )
        if should_reconstruct_history_pixels:
            resolved["max_image_history_pixels"] = _legacy_history_pixels(data)
        model_name = data.get("planner_model") or data.get("policy_model")
        config = {
            "max_image_pixels": _positive_int(data.get("max_image_pixels")),
            "max_image_history_pixels": _positive_int(
                resolved.get("max_image_history_pixels")
            ),
            "resize_factor": get_resize_factor(model_name)
            if isinstance(model_name, str)
            else None,
        }
    _RUN_IMAGE_PIXEL_CONFIG_CACHE[args_path] = (mtime, config)
    while len(_RUN_IMAGE_PIXEL_CONFIG_CACHE) > _RUN_IMAGE_PIXEL_CONFIG_CACHE_MAXSIZE:
        _RUN_IMAGE_PIXEL_CONFIG_CACHE.pop(next(iter(_RUN_IMAGE_PIXEL_CONFIG_CACHE)))
    return config


def _find_run_result_dir(result_dir: Optional[str]) -> Optional[str]:
    if not result_dir:
        return None
    current = os.path.abspath(result_dir)
    for _ in range(5):
        if os.path.isfile(os.path.join(current, "args.json")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent
    return None


def _coerce_bool(value: Any, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
    return default


def _nearest_prompt_step(context: str) -> Optional[int]:
    matches = list(_STEP_HEADER_RE.finditer(context or ""))
    if not matches:
        return None
    return _coerce_int(matches[-1].group(1))


def _sectionless_current_step(context: str) -> Optional[int]:
    footer_matches = list(_CURRENT_STEP_FOOTER_RE.finditer(context or ""))
    if footer_matches:
        return _coerce_int(footer_matches[-1].group(1))
    return _nearest_prompt_step(context)


def _last_match(pattern: str, text: str) -> Optional[re.Match[str]]:
    matches = list(re.finditer(pattern, text or ""))
    return matches[-1] if matches else None


def _label_for_step_context(context: str, *, default: str) -> str:
    prompt_step = _nearest_prompt_step(context)
    if prompt_step is not None:
        return f"Step {prompt_step} screenshot"
    return default


def _step_screenshot(
    step_num: int,
    steps: dict[int, dict[str, Any]],
    result_dir: Optional[str],
) -> Optional[str]:
    step_data = steps.get(step_num) or {}
    path = step_data.get("screenshot_file")
    if path:
        # Trajectories record the ``.png`` spelling; the archive converter may
        # have rewritten the file to lossless WebP under the same stem.
        resolved = resolve_image_variant(result_dir, path) if result_dir else None
        return resolved or path
    if not result_dir:
        return None
    matches = []
    for suffix in ("png", "webp"):
        matches += glob.glob(os.path.join(result_dir, f"step_{step_num}_*.{suffix}"))
    if matches:
        return os.path.relpath(sorted(matches)[0], result_dir)
    for suffix in ("png", "webp"):
        simple = os.path.join(result_dir, f"step_{step_num}.{suffix}")
        if os.path.isfile(simple):
            return os.path.basename(simple)
    return None


def _candidate_rollout_path(
    rollouts: Any,
    candidate_idx: int,
    rollout_step: int,
) -> Optional[str]:
    candidate = _list_item(rollouts, candidate_idx)
    if isinstance(candidate, list):
        return _list_item(candidate, rollout_step)
    return candidate if isinstance(candidate, str) else None


def _list_item(value: Any, idx: int) -> Any:
    if isinstance(value, (list, tuple)) and 0 <= idx < len(value):
        return value[idx]
    return None


def _coerce_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _path_exists(result_dir: Optional[str], path: Optional[str]) -> bool:
    if not path:
        return False
    if os.path.isabs(path):
        return os.path.isfile(path)
    if not result_dir:
        return False
    return os.path.isfile(os.path.join(result_dir, path))


def _is_absolute_path(path: Optional[str]) -> bool:
    return bool(path and os.path.isabs(path))
