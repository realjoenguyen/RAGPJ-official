from __future__ import annotations

import csv
import hashlib
import json
import os
import re

# Stored tutorial paths (images.json, meta.json) are relative to the repo root.
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _tutorial_slug(instruction: str, max_len: int = 80) -> str:
    """Same as crawl_with_firecrawl _slug for consistent tutorial paths."""
    s = instruction.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return (s[:max_len] or "task").strip("-")


def _tutorial_row_id(category: str, instruction: str, url: str) -> str:
    """Same as crawl_with_firecrawl _row_id for consistent tutorial paths."""
    raw = f"{category}\n{instruction}\n{url}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def build_tutorial_lookup(
    csv_path: str,
    tutorial_root: str,
) -> dict[tuple[str, str], dict]:
    """Build (domain, task_id) -> tutorial artifact info with absolute paths."""
    lookup: dict[tuple[str, str], dict] = {}
    if not os.path.isfile(csv_path):
        return lookup
    tutorial_root = os.path.abspath(tutorial_root)
    repo_root = REPO_ROOT

    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            cat = (row.get("category") or "").strip()
            tid = (row.get("task_id") or "").strip()
            instruction = (row.get("task_instruction") or "").strip()
            url = (row.get("url") or "").strip()
            if not cat or not tid:
                continue
            rid = _tutorial_row_id(cat, instruction, url)
            slug = _tutorial_slug(instruction)
            # Support both naming conventions: rid_slug (legacy) and task_id only.
            task_dir = os.path.join(tutorial_root, cat, f"{rid}_{slug}")
            md_path = os.path.join(task_dir, "article_markdown.md")
            if not os.path.isfile(md_path):
                task_dir = os.path.join(tutorial_root, cat, tid)
                md_path = os.path.join(task_dir, "article_markdown.md")
            if not os.path.isfile(md_path):
                continue
            image_paths: list[str] = []
            images_json = os.path.join(task_dir, "images.json")
            if os.path.isfile(images_json):
                try:
                    with open(images_json, "r", encoding="utf-8") as ij:
                        data = json.load(ij)
                    for item in data.get("downloaded", []):
                        path = item.get("path")
                        if path:
                            abs_path = os.path.join(repo_root, path)
                            if os.path.isfile(abs_path):
                                image_paths.append(abs_path)
                except Exception:
                    pass
            lookup[(cat, tid)] = {"md_path": md_path, "image_paths": image_paths}
    return lookup


def _existing_image_paths(paths: list, base_dir: str | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in paths or []:
        if not raw:
            continue
        path = str(raw)
        candidates = [path]
        if base_dir and not os.path.isabs(path):
            candidates.append(os.path.join(base_dir, path))
        for candidate in candidates:
            abs_path = os.path.realpath(candidate)
            if os.path.isfile(abs_path) and abs_path not in seen:
                seen.add(abs_path)
                out.append(abs_path)
                break
    return out


def build_retrieved_context_lookup(
    jsonl_path: str,
    max_images: int | None = None,
) -> dict[tuple[str, str], dict]:
    """Build (domain, task_id) -> retrieved RAG context from JSONL export."""
    lookup: dict[tuple[str, str], dict] = {}
    if not jsonl_path or not os.path.isfile(jsonl_path):
        return lookup

    base_dir = os.path.dirname(os.path.abspath(jsonl_path))
    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue

            cat = (row.get("category") or row.get("domain") or "").strip()
            tid = (row.get("task_id") or "").strip()
            context = row.get("context")
            if not cat or not tid or not isinstance(context, str) or not context.strip():
                continue

            image_paths = row.get("image_paths") or []
            if not image_paths:
                for item in row.get("retrieved") or []:
                    if isinstance(item, dict):
                        image_paths.extend(item.get("image_paths") or [])
            image_paths = _existing_image_paths(image_paths, base_dir=base_dir)
            if max_images is not None and max_images >= 0:
                image_paths = image_paths[:max_images]

            lookup[(cat, tid)] = {
                "context": context,
                "image_paths": image_paths,
                "source_type": "retrieved_context_jsonl",
                "retrieved": row.get("retrieved") or [],
            }
    return lookup


_MD_IMAGE_PATTERN = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")


def build_interleaved_rag_parts(
    markdown_text: str,
    images_json_path: str,
    repo_root: str,
    task_dir: str | None = None,
) -> list[dict]:
    """
    Build tutorial content parts with screenshots interleaved in markdown order.

    Returns a list of:
    - {"type": "text", "text": str}
    - {"type": "image", "path": str}
    """
    if not os.path.isfile(images_json_path):
        return []
    if not task_dir:
        task_dir = os.path.dirname(images_json_path)
    try:
        with open(images_json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []

    downloaded = data.get("downloaded") or []
    url_to_paths: dict[str, list[str]] = {}
    for item in downloaded:
        url = (item.get("url") or "").strip()
        path = item.get("path")
        if not url or not path:
            continue
        abs_path = os.path.normpath(os.path.join(repo_root, path))
        url_to_paths.setdefault(url, []).append(abs_path)

    matches = list(_MD_IMAGE_PATTERN.finditer(markdown_text))
    if not matches:
        return []

    ordered_paths: list[tuple[int, int, str | None]] = []
    for match in matches:
        ref = match.group(1).strip()
        if ref.startswith("http://") or ref.startswith("https://"):
            path = (
                url_to_paths[ref].pop(0)
                if ref in url_to_paths and url_to_paths[ref]
                else None
            )
        else:
            path = os.path.normpath(os.path.join(task_dir, ref)) if task_dir else None
        if path and not os.path.isfile(path):
            path = None
        ordered_paths.append((match.start(), match.end(), path))

    parts: list[dict] = []
    last_end = 0
    for start, end, path in ordered_paths:
        text_seg = markdown_text[last_end:start]
        if text_seg.strip():
            parts.append({"type": "text", "text": text_seg})
        if path and os.path.isfile(path):
            parts.append({"type": "image", "path": path})
        last_end = end
    if last_end < len(markdown_text):
        tail = markdown_text[last_end:]
        if tail.strip():
            parts.append({"type": "text", "text": tail})
    return parts
