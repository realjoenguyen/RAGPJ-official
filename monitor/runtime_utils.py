#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import ast
import json
import os
import re
from typing import Optional


def is_agent_select_rationale(text: str) -> bool:
    """True if text looks like agent/judge selection rationale, not evaluation failure."""
    if not text:
        return False
    t = text.strip().lower()
    return (
        "explaining:" in t
        or ("index" in t and "is the best" in t)
        or ("index" in t and "best choice" in t)
    )


def is_internal_debug_text(text: str) -> bool:
    """True if text is internal/debug output (e.g. single-call-k parse), not user-facing evaluation reason."""
    if not text:
        return False
    t = text.strip().lower()
    return "single-call-k parse" in t or "single-call-k errors" in t


def is_score_only(text: str) -> bool:
    """True if text is just 'Score: X' with no useful failure reason."""
    if not text:
        return True
    stripped = text.strip()
    if not stripped:
        return True
    lines = [ln.strip() for ln in stripped.split("\n") if ln.strip()]
    if len(lines) <= 1 and stripped.lower().startswith("score:"):
        return True
    return False


def split_selection_decision_into_paragraphs(text: Optional[str]) -> list[str]:
    """Split selection-decision text into paragraph-sized chunks for monitor display."""
    if text is None:
        return []

    if not isinstance(text, str):
        text = str(text)

    stripped = text.strip()
    if not stripped:
        return []

    heading_pattern = re.compile(
        r"(Failed actions:|Evaluations:|Reason:)\s*",
        re.IGNORECASE,
    )
    matches = list(heading_pattern.finditer(stripped))

    if not matches:
        return [
            part.strip() for part in re.split(r"\n\s*\n+", stripped) if part.strip()
        ]

    paragraphs: list[str] = []
    prefix = stripped[: matches[0].start()].strip()
    if prefix:
        paragraphs.append(prefix)

    for idx, match in enumerate(matches):
        label = match.group(1)
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(stripped)
        body = stripped[start:end].strip()
        normalized_label = {
            "failed actions:": "Failed actions:",
            "evaluations:": "Evaluations:",
            "reason:": "Reason:",
        }.get(label.lower(), label)

        if label.lower().startswith("evaluations:"):
            entries = [entry.strip() for entry in body.split(" | ") if entry.strip()]
            if entries:
                paragraphs.append(normalized_label)
                paragraphs.extend(entries)
            else:
                paragraphs.append(normalized_label)
        elif body:
            paragraphs.append(f"{normalized_label} {body}")
        else:
            paragraphs.append(normalized_label)

    return paragraphs


def extract_single_call_k_retry_actions(
    text: Optional[str],
) -> tuple[Optional[str], Optional[list]]:
    """Split inline single-call-k retry JSON from an error text."""
    if text is None:
        return None, None
    if not isinstance(text, str):
        return str(text), None

    marker = "SINGLE_CALL_K_RETRY_ACTIONS_JSON:"
    if marker not in text:
        return text, None

    prefix, payload = text.split(marker, 1)
    cleaned_text = prefix.strip()
    retry_actions = None
    trailing = ""

    payload_str = (payload or "").lstrip()
    try:
        parsed, end = json.JSONDecoder().raw_decode(payload_str)
        trailing = payload_str[end:].strip()
        if isinstance(parsed, list):
            normalized = []
            for attempt in parsed:
                if isinstance(attempt, list):
                    cleaned_attempt = [
                        str(a).strip() for a in attempt if str(a).strip()
                    ]
                    normalized.append(cleaned_attempt)
                elif isinstance(attempt, str):
                    s = attempt.strip()
                    normalized.append([s] if s else [])
            if normalized or parsed == []:
                retry_actions = normalized
    except Exception:
        retry_actions = None

    if trailing:
        cleaned_text = (
            f"{cleaned_text} {trailing}".strip() if cleaned_text else trailing
        )

    return cleaned_text, retry_actions


def parse_selected_action_from_log_line(line: str) -> Optional[str]:
    """Parse a 'Selected action ...' runtime.log line into a readable action string."""
    if not line:
        return None
    m = re.search(r"Selected action(?: \(attempt \d+/\d+\))?:\s*(.+)$", line.strip())
    if not m:
        return None

    raw = (m.group(1) or "").strip()
    if not raw:
        return None

    try:
        parsed = ast.literal_eval(raw)
        if isinstance(parsed, list):
            for item in parsed:
                s = str(item).strip()
                if s:
                    return s
        s = str(parsed).strip()
        if s:
            return s
    except Exception:
        pass

    return raw


def extract_retry_attempt_actions_from_log(log_lines: list[str]) -> Optional[list[str]]:
    """Extract per-attempt selected actions for the last failed step from runtime.log lines."""
    if not log_lines:
        return None

    fail_pattern = re.compile(r"Step execution attempt (\d+)/(\d+) failed")
    fail_entries: list[tuple[int, int, int]] = []
    for idx, line in enumerate(log_lines):
        m = fail_pattern.search(line)
        if m:
            try:
                fail_entries.append((idx, int(m.group(1)), int(m.group(2))))
            except Exception:
                continue
    if not fail_entries:
        return None

    groups: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = []
    for entry in fail_entries:
        if entry[1] == 1 and cur:
            groups.append(cur)
            cur = [entry]
        else:
            cur.append(entry)
    if cur:
        groups.append(cur)
    if not groups:
        return None

    group = groups[-1]
    actions: list[str] = []
    prev_fail_idx = -1

    for fail_idx, _attempt_num, _attempt_total in group:
        selected_action = None
        for i in range(fail_idx - 1, prev_fail_idx, -1):
            parsed = parse_selected_action_from_log_line(log_lines[i])
            if parsed:
                selected_action = parsed
                break
        actions.append(selected_action or "(none)")
        prev_fail_idx = fail_idx

    if any(a != "(none)" for a in actions):
        return actions
    return None


def get_fallback_failure_reason(result_dir: str, steps: list, log_file: str):
    """Extract failure reason from traj Error field or runtime.log when evaluation_details is empty."""
    if steps:
        last_step = steps[-1]
        err = last_step.get("Error")
        if err:
            return str(err)
        info = last_step.get("info")
        if isinstance(info, dict) and info.get("evaluation_feedback"):
            return str(info["evaluation_feedback"])
        if isinstance(info, str) and info:
            return info
    if log_file and os.path.exists(log_file):
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-50:]
            for line in reversed(lines):
                line = line.strip()
                if line and (
                    "error" in line.lower()
                    or "exception" in line.lower()
                    or "failed" in line.lower()
                    or "traceback" in line.lower()
                ):
                    return line
        except Exception:
            pass
    return None


def format_duration(seconds: Optional[float]) -> Optional[str]:
    """Format seconds into a human-friendly duration string."""
    if seconds is None:
        return None
    try:
        seconds_float = max(0.0, float(seconds))
    except Exception:
        return None
    if 0.0 < seconds_float < 1.0:
        if seconds_float < 0.01:
            return "<0.01s"
        return f"{seconds_float:.2f}s"
    total = int(round(seconds_float))
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def extract_vnc_url_from_runtime_log(log_file: str) -> Optional[str]:
    """Best-effort extract noVNC URL from a task's runtime.log."""
    if not log_file or not os.path.exists(log_file):
        return None
    try:
        with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-300:]
        url = None
        pattern = re.compile(r"(https?://[^\s]+:\d+/vnc\.html[^\s]*)")
        for line in lines:
            m = pattern.search(line)
            if m:
                url = m.group(1).rstrip(").,]\"'")
        return url
    except Exception:
        return None


def maybe_rewrite_vnc_host(url: str, provider_name: Optional[str]) -> str:
    """Rewrite VNC URL host to localhost for docker/singularity tunnel use."""
    try:
        if not url:
            return url
        if provider_name not in ("docker", "singularity"):
            return url
        m = re.match(r"^(https?://)([^:/]+)(:\d+/vnc\.html[^\s]*)$", url)
        if not m:
            return url
        scheme, _host, rest = m.groups()
        return f"{scheme}localhost{rest}"
    except Exception:
        return url


def get_vnc_url_for_result_dir(
    result_dir: str, provider_name: Optional[str] = None
) -> Optional[str]:
    """Get VNC URL for a task: prefer vnc_url.txt then runtime.log."""
    vnc_txt = os.path.join(result_dir, "vnc_url.txt")
    if os.path.exists(vnc_txt):
        try:
            with open(vnc_txt, "r", encoding="utf-8") as f:
                line = f.read().strip()
            if line and re.match(r"https?://[^\s]+:\d+/vnc\.html", line):
                return maybe_rewrite_vnc_host(line.strip(), provider_name)
        except Exception:
            pass
    log_file = os.path.join(result_dir, "runtime.log")
    url = extract_vnc_url_from_runtime_log(log_file)
    if url:
        return maybe_rewrite_vnc_host(url, provider_name)
    return None
