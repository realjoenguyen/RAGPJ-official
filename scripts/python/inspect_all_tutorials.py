#!/usr/bin/env python3
"""
Inspect all tutorials: list every task (like monitor "Total Tasks") and for each task
show Instruction + Tutorial (text + images), same content as the monitor tutorial page
(e.g. http://127.0.0.1:8081/task/chrome/<task_id>/tutorial).

Static report:
  python scripts/python/inspect_all_tutorials.py
  python scripts/python/inspect_all_tutorials.py --task-config ... --output my_report

Serve on localhost (like monitor; use SSH port-forward from MacBook to access):
  python scripts/python/inspect_all_tutorials.py --serve
  python scripts/python/inspect_all_tutorials.py --serve --port 8082 --host 0.0.0.0
  # From MacBook: ssh -L 8082:localhost:8082 user@cluster  then open http://localhost:8082
"""

import argparse
import csv
import html
from html.parser import HTMLParser
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from threading import Lock
from pathlib import Path
from urllib.parse import unquote, urlparse
from typing import Callable, Dict, List, Optional, Tuple

import requests
import sys as _sys

_sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
)
from task_helpers import resolve_task_config  # noqa: E402

_IMAGE_MD_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
# Unwrap linked images: [![alt](img_url)](any_url) -> ![alt](img_url)
_LINK_WRAPPED_IMAGE_RE = re.compile(
    r"\[\s*(!\[[^\]]*\]\(\s*[^)\s]+\s*\))\s*\]\s*\(\s*[^)\s]+\s*\)"
)
# Normalize heading links: ## [Title](url) -> ## Title
_HEADING_LINK_RE = re.compile(r"^(\s*#{1,6}\s*)\[(.*?)\]\(\s*[^)]+\s*\)\s*$")
_SOURCE_TYPE_ALLOWED = {"human_with_url", "ai_generated"}
_SOURCE_TYPE_ALIASES = {
    "human": "human_with_url",
    "human_with_url": "human_with_url",
    "ai": "ai_generated",
    "ai_generated": "ai_generated",
}
# Host is attacker-controlled, so same-origin writes must also use a
# configured browser-visible hostname.  The localhost defaults preserve the
# SSH -L 8082 workflow; add a remote name with INSPECT_TUTORIALS_TRUSTED_HOSTS.
_TUTORIAL_TRUSTED_HOST_DEFAULTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _configured_trusted_hosts(env_var: str) -> frozenset:
    configured = os.getenv(env_var)
    if configured is None:
        return _TUTORIAL_TRUSTED_HOST_DEFAULTS

    hosts = set()
    for raw_host in configured.split(","):
        raw_host = raw_host.strip()
        if not raw_host:
            continue
        if "://" not in raw_host:
            raw_host = f"//{raw_host}"
        try:
            parsed = urlparse(raw_host)
            if (
                parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.params
                or parsed.query
                or parsed.fragment
                or parsed.hostname is None
            ):
                continue
            parsed.port  # Validate an optional configured port.
        except ValueError:
            continue
        hosts.add(parsed.hostname.rstrip(".").lower())
    return frozenset(hosts)


_TUTORIAL_EDITOR_TRUSTED_HOSTS = _configured_trusted_hosts(
    "INSPECT_TUTORIALS_TRUSTED_HOSTS"
)
_TUTORIAL_HTML_TAGS = {
    "a",
    "abbr",
    "b",
    "blockquote",
    "br",
    "code",
    "dd",
    "del",
    "div",
    "dl",
    "dt",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "i",
    "img",
    "kbd",
    "li",
    "ol",
    "p",
    "pre",
    "q",
    "s",
    "span",
    "strong",
    "sub",
    "sup",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "u",
    "ul",
}
_TUTORIAL_HTML_DROP_TAGS = {
    "audio",
    "base",
    "button",
    "canvas",
    "embed",
    "form",
    "iframe",
    "input",
    "link",
    "meta",
    "noscript",
    "object",
    "script",
    "select",
    "style",
    "svg",
    "template",
    "textarea",
    "video",
}
_TUTORIAL_HTML_VOID_TAGS = {"br", "hr", "img"}
_TUTORIAL_HTML_EVENT_ATTR_RE = re.compile(
    r"\s+on[a-z][a-z0-9:_-]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]*))?",
    re.IGNORECASE,
)
_TUTORIAL_HTML_TAG_RE = re.compile(r"<[^>]*>")


def _strip_tutorial_event_attributes(markdown_text: str) -> str:
    """Remove event-handler attributes before optional Markdown parsing."""

    return _TUTORIAL_HTML_TAG_RE.sub(
        lambda match: _TUTORIAL_HTML_EVENT_ATTR_RE.sub("", match.group(0)),
        markdown_text,
    )


def _safe_tutorial_url(value: str, attribute: str) -> Optional[str]:
    value = html.unescape(value or "").strip()
    if not value or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return None
    if value.startswith("//"):
        return None
    try:
        scheme = urlparse(value).scheme.lower()
    except ValueError:
        return None
    if not scheme:
        return value
    allowed = {"http", "https"}
    if attribute == "href":
        allowed.add("mailto")
    return value if scheme in allowed else None


def _origin_parts(scheme: str, netloc: str):
    scheme = str(scheme or "").lower()
    if scheme not in {"http", "https"}:
        return None
    try:
        parsed = urlparse(f"//{netloc}")
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.params
            or parsed.query
            or parsed.fragment
            or parsed.hostname is None
        ):
            return None
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, parsed.hostname.rstrip(".").lower(), port


def _is_same_origin_request(request_obj) -> bool:
    """Require a same-origin write on an explicitly trusted editor host."""

    request_origin = _origin_parts(request_obj.scheme, request_obj.host)
    if not request_origin or request_origin[1] not in _TUTORIAL_EDITOR_TRUSTED_HOSTS:
        return False

    headers = request_obj.headers
    seen = False
    for header_name in ("Origin", "Referer"):
        value = headers.get(header_name)
        if not value:
            continue
        seen = True
        parsed = urlparse(value)
        if header_name == "Origin" and (
            parsed.path or parsed.params or parsed.query or parsed.fragment
        ):
            return False
        if _origin_parts(parsed.scheme, parsed.netloc) != request_origin:
            return False
    return seen


class _TutorialHTMLSanitizer(HTMLParser):
    """Keep Markdown formatting while dropping executable HTML."""

    _ALLOWED_ATTRS = {
        "alt",
        "height",
        "href",
        "src",
        "title",
        "width",
        "colspan",
        "rowspan",
        "start",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: List[str] = []
        self._drop_stack: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if self._drop_stack:
            if tag in _TUTORIAL_HTML_DROP_TAGS:
                self._drop_stack.append(tag)
            return
        if tag in _TUTORIAL_HTML_DROP_TAGS:
            self._drop_stack.append(tag)
            return
        if tag not in _TUTORIAL_HTML_TAGS:
            return
        rendered_attrs = []
        for name, value in attrs:
            name = (name or "").lower()
            if name not in self._ALLOWED_ATTRS or value is None:
                continue
            if name in {"href", "src"}:
                value = _safe_tutorial_url(value, name)
                if value is None:
                    continue
            rendered_attrs.append(f' {name}="{html.escape(value, quote=True)}"')
        self.parts.append(f"<{tag}{''.join(rendered_attrs)}>")

    def handle_startendtag(
        self, tag: str, attrs: List[Tuple[str, Optional[str]]]
    ) -> None:
        tag = tag.lower()
        if tag in _TUTORIAL_HTML_DROP_TAGS:
            return
        self.handle_starttag(tag, attrs)
        if tag in _TUTORIAL_HTML_TAGS and tag not in _TUTORIAL_HTML_VOID_TAGS:
            self.parts.append(f"</{tag}>")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._drop_stack:
            if tag in self._drop_stack:
                self._drop_stack = self._drop_stack[: self._drop_stack.index(tag)]
            return
        if tag in _TUTORIAL_HTML_TAGS and tag not in _TUTORIAL_HTML_VOID_TAGS:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._drop_stack:
            self.parts.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if not self._drop_stack:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._drop_stack:
            self.parts.append(f"&#{name};")

    def get_html(self) -> str:
        return "".join(self.parts)


def _sanitize_tutorial_html(rendered_html: str) -> str:
    sanitizer = _TutorialHTMLSanitizer()
    sanitizer.feed(rendered_html or "")
    sanitizer.close()
    return sanitizer.get_html()


def _port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("", port))
            return True
        except OSError:
            return False


def _wait_for_port_available(port: int, timeout_s: float = 6.0) -> bool:
    deadline = time.time() + max(0.1, timeout_s)
    while time.time() < deadline:
        if _port_available(port):
            return True
        time.sleep(0.2)
    return _port_available(port)


def _ensure_serve_port(port: int, *, fail_if_in_use: bool = False) -> bool:
    if _port_available(port):
        return True
    if fail_if_in_use:
        print(f"Error: port {port} is in use; refusing to replace its listener.")
        return False
    # Under --reload, we may be the reloader child; the parent holds the port.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        for _ in range(10):
            time.sleep(0.5)
            if _port_available(port):
                return True
        print(
            f"Error: port {port} still in use after reload. Run without --reload or use --port <number>."
        )
        return False
    print(f"Port {port} is in use, freeing it...")
    if not _kill_process_on_port(port):
        print(
            f"Error: could not free port {port}. Kill the process manually or use --port <number>."
        )
        return False
    return True


def _pids_from_lsof(port: int) -> List[int]:
    try:
        out = subprocess.run(
            ["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if out.returncode != 0:
        return []
    pids: List[int] = []
    for tok in (out.stdout or "").split():
        if tok.isdigit():
            pids.append(int(tok))
    return pids


def _pids_from_ss(port: int) -> List[int]:
    try:
        out = subprocess.run(
            ["ss", "-ltnp", f"( sport = :{port} )"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if out.returncode != 0:
        return []
    return [int(m.group(1)) for m in re.finditer(r"pid=(\d+)", out.stdout or "")]


def _pids_from_fuser(port: int) -> List[int]:
    try:
        out = subprocess.run(
            ["fuser", "-n", "tcp", str(port)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    text = "\n".join([out.stdout or "", out.stderr or ""])
    pids: List[int] = []
    for line in text.splitlines():
        payload = line.split(":", 1)[1] if ":" in line else line
        for tok in payload.split():
            if tok.isdigit():
                pids.append(int(tok))
    return pids


def _listening_inodes_for_port(port: int) -> set:
    inodes = set()
    for proc_path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(proc_path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 10:
                continue
            local_addr = parts[1]
            state = parts[3]
            inode = parts[9]
            if state != "0A":  # LISTEN
                continue
            if ":" not in local_addr:
                continue
            try:
                local_port = int(local_addr.split(":", 1)[1], 16)
            except ValueError:
                continue
            if local_port == port:
                inodes.add(inode)
    return inodes


def _pids_from_proc(port: int) -> List[int]:
    inodes = _listening_inodes_for_port(port)
    if not inodes:
        return []
    pids: List[int] = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        fd_dir = os.path.join("/proc", name, "fd")
        try:
            fd_names = os.listdir(fd_dir)
        except OSError:
            continue
        found = False
        for fd_name in fd_names:
            fd_path = os.path.join(fd_dir, fd_name)
            try:
                link = os.readlink(fd_path)
            except OSError:
                continue
            if not link.startswith("socket:[") or not link.endswith("]"):
                continue
            inode = link[len("socket:[") : -1]
            if inode in inodes:
                pids.append(int(name))
                found = True
                break
        if found:
            continue
    return pids


def _kill_process_on_port(port: int) -> bool:
    """Try to free the port by killing the process using it. Returns True if port is available afterward."""
    if _port_available(port):
        return True

    pids = set()
    for getter in (_pids_from_lsof, _pids_from_ss, _pids_from_fuser, _pids_from_proc):
        try:
            pids.update(getter(port))
        except Exception:
            continue

    # Last-resort compatibility path if we couldn't resolve any PID.
    if not pids:
        try:
            subprocess.run(
                ["fuser", "-k", f"{port}/tcp"],
                capture_output=True,
                timeout=5,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        return _wait_for_port_available(port, timeout_s=4.0)

    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in sorted(pids):
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                continue
        if _wait_for_port_available(port, timeout_s=3.0):
            return True

    return _wait_for_port_available(port, timeout_s=1.5)


def _project_root(script_dir: str) -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(script_dir)))


def _normalize_instruction(s: str) -> str:
    if not s:
        return ""
    return " ".join((s or "").split())


def load_task_list(path: str) -> dict:
    """Load { task_type: [task_id, ...], ... } from JSON."""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _normalize_source_type(value: str) -> str:
    v = (value or "").strip().lower()
    return _SOURCE_TYPE_ALIASES.get(v, "")


def _normalize_tutorial_urls(raw) -> List[str]:
    """Normalize URL input to a deduplicated ordered list."""
    out: List[str] = []
    seen = set()
    items: List[str] = []
    if isinstance(raw, str):
        # Support newline/comma/semicolon separated values from UI input.
        items = re.split(r"[\n,;]+", raw)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                items.append(item)
    for item in items:
        s = (item or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _get_tutorial_urls_from_meta(meta: dict) -> List[str]:
    """Read tutorial URLs from meta, supporting old and new formats."""
    if not isinstance(meta, dict):
        return []
    urls = _normalize_tutorial_urls(meta.get("urls"))
    if urls:
        return urls
    # Backward compatibility with older single-url field.
    return _normalize_tutorial_urls(meta.get("url"))


def _set_tutorial_urls_in_meta(meta: dict, urls: List[str]) -> None:
    """
    Persist tutorial URLs in meta.
    Keep legacy `url` for compatibility, while `urls` is the canonical field.
    """
    norm_urls = _normalize_tutorial_urls(urls)
    meta["urls"] = norm_urls
    meta["url"] = norm_urls[0] if norm_urls else ""


def load_task_rows(
    *,
    task_config_path: Optional[str],
    task_csv_path: Optional[str],
    examples_base: str,
) -> List[Dict[str, str]]:
    """
    Load task rows as [{task_type, task_id, instruction}, ...].
    If task_csv_path is set, it overrides task_config_path.
    """
    rows: List[Dict[str, str]] = []
    seen = set()
    if task_csv_path:
        with open(task_csv_path, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                task_type = (row.get("category") or "").strip()
                task_id = (row.get("task_id") or "").strip()
                if not task_type or not task_id:
                    continue
                key = (task_type, task_id)
                if key in seen:
                    continue
                seen.add(key)
                instruction = (row.get("task_instruction") or "").strip()
                if not instruction:
                    task_info = get_task_info(examples_base, task_type, task_id)
                    instruction = (
                        (task_info.get("instruction") if task_info else "")
                        or "No instruction"
                    ).strip()
                rows.append(
                    {
                        "task_type": task_type,
                        "task_id": task_id,
                        "instruction": instruction,
                    }
                )
        return rows

    if not task_config_path:
        return rows
    task_list = load_task_list(task_config_path)
    for task_type, task_ids in sorted(task_list.items()):
        for task_id in task_ids:
            key = (task_type, task_id)
            if key in seen:
                continue
            seen.add(key)
            task_info = get_task_info(examples_base, task_type, task_id)
            instruction = (
                (task_info.get("instruction") if task_info else "") or "No instruction"
            ).strip()
            rows.append(
                {
                    "task_type": task_type,
                    "task_id": task_id,
                    "instruction": instruction,
                }
            )
    return rows


def get_task_info(examples_base: str, task_type: str, task_id: str) -> Optional[dict]:
    """Load task example JSON to get instruction etc."""
    path = resolve_task_config(task_type, task_id, os.path.dirname(examples_base))
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def build_tutorial_index(tutorial_base: str) -> dict:
    """Build task_type -> list of (normalized_instruction, abs_md_path)."""
    index = {}
    for task_type in os.listdir(tutorial_base):
        type_dir = os.path.join(tutorial_base, task_type)
        if not os.path.isdir(type_dir):
            continue
        index[task_type] = []
        for name in os.listdir(type_dir):
            meta_path = os.path.join(type_dir, name, "meta.json")
            md_path = os.path.join(type_dir, name, "article_markdown.md")
            if not os.path.isfile(meta_path) or not os.path.isfile(md_path):
                continue
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                instr = (meta.get("instruction") or "").strip()
                if instr:
                    index[task_type].append(
                        (_normalize_instruction(instr), os.path.abspath(md_path))
                    )
            except Exception:
                pass
    return index


def get_tutorial_path_for_task(
    task_type: str,
    task_id: str,
    task_instruction: str,
    tutorial_index: dict,
) -> Optional[str]:
    """Return absolute path to article_markdown.md for this task, or None."""
    norm = _normalize_instruction(task_instruction)
    if not norm or task_type not in tutorial_index:
        return None
    for cand_norm, md_path in tutorial_index[task_type]:
        if cand_norm == norm:
            return md_path
    return None


def resolve_tutorial_markdown_path(
    tutorial_base: str,
    tutorial_index: dict,
    task_type: str,
    task_id: str,
    instruction: str,
) -> Optional[str]:
    """Resolve tutorial markdown path using canonical location, then fallback index."""
    expected_tutorial_dir = os.path.join(tutorial_base, task_type, task_id)
    md_path = os.path.join(expected_tutorial_dir, "article_markdown.md")
    if os.path.isfile(md_path):
        return _contained_tutorial_markdown_path(md_path, tutorial_base)

    # Fallback: resolve by tutorial meta id (meta may not contain instruction).
    # Many tutorials are stored under non-task-id folder names; meta.json stores the task id as `id`.
    type_dir = os.path.join(tutorial_base, task_type)
    if os.path.isdir(type_dir) and task_id:
        try:
            for name in os.listdir(type_dir):
                meta_path = os.path.join(type_dir, name, "meta.json")
                cand_md_path = os.path.join(type_dir, name, "article_markdown.md")
                if not os.path.isfile(meta_path) or not os.path.isfile(cand_md_path):
                    continue
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        meta = json.load(f) or {}
                    meta_id = (meta.get("id") or meta.get("task_id") or "").strip()
                    if meta_id and meta_id == task_id:
                        return _contained_tutorial_markdown_path(
                            cand_md_path, tutorial_base
                        )
                except Exception:
                    continue
        except Exception:
            pass

    # Fallback to instruction-based lookup for older/non-standard tutorial layouts.
    md_path = get_tutorial_path_for_task(
        task_type, task_id, instruction, tutorial_index
    )
    if md_path and os.path.isfile(md_path):
        return _contained_tutorial_markdown_path(md_path, tutorial_base)
    return None


def load_tutorial_content(md_path: Optional[str]) -> dict:
    """Load markdown + metadata for an existing tutorial markdown file."""
    if not md_path or not os.path.isfile(md_path):
        return {
            "tutorial_dir": None,
            "tutorial_markdown": "",
            "tutorial_urls": [],
            "tutorial_source_type": "human_with_url",
        }

    tutorial_dir = os.path.dirname(md_path)
    tutorial_markdown = ""
    with open(md_path, "r", encoding="utf-8", errors="replace") as f:
        tutorial_markdown = f.read()

    tutorial_urls: List[str] = []
    tutorial_source_type = "human_with_url"
    meta_path = os.path.join(tutorial_dir, "meta.json")
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f) or {}
            tutorial_urls = _get_tutorial_urls_from_meta(meta)
            source_type = _normalize_source_type(meta.get("source_type") or "")
            if source_type:
                tutorial_source_type = source_type
        except Exception:
            tutorial_urls = []

    return {
        "tutorial_dir": tutorial_dir,
        "tutorial_markdown": tutorial_markdown,
        "tutorial_urls": tutorial_urls,
        "tutorial_source_type": tutorial_source_type,
    }


def _inline_strong(s: str) -> str:
    """Replace **text** with <strong>text</strong> and escape the rest for HTML."""
    out = []
    rest = html.escape(s)
    while True:
        m = re.search(r"\*\*([^*]+)\*\*", rest)
        if not m:
            out.append(rest)
            break
        out.append(rest[: m.start()])
        out.append("<strong>")
        out.append(m.group(1))
        out.append("</strong>")
        rest = rest[m.end() :]
    return "".join(out)


def markdown_to_html(md_content: str, image_prefix: str) -> str:
    """
    Render markdown to HTML. image_prefix is the URL prefix for images (e.g. "/tutorial_images/chrome/<id>/").
    Rewrites all image src to use image_prefix so they load in --serve or static report.
    """
    # Normalize nested/link-wrapped markdown images so renderers can parse them.
    md_content = _strip_tutorial_event_attributes(
        _unwrap_link_wrapped_images(md_content or "")
    )
    try:
        import markdown

        html_body = markdown.markdown(
            md_content,
            extensions=["extra", "nl2br", "sane_lists"],
        )
        # Rewrite img src="images/foo" or src='images/foo' so images load (relative images/ would 404)
        html_body = re.sub(
            r'<img([^>]*?)src=["\']images/([^"\']+)["\']',
            lambda m: f'<img{m.group(1)}src="{image_prefix}{html.escape(m.group(2))}"',
            html_body,
        )
        return _sanitize_tutorial_html(html_body)
    except ImportError:
        pass

    # Fallback when markdown lib not installed: lightweight line parser with image support.
    # Supports:
    #   - inline images: ![alt](url)
    #   - reference images: ![alt][ref] + [ref]: url
    lines = md_content.splitlines()
    parts = []

    # Build markdown reference map: [ref]: url
    ref_def_pattern = re.compile(r"^\s*\[([^\]]+)\]:\s*(\S+)\s*$")
    ref_map: Dict[str, str] = {}
    for ln in lines:
        m = ref_def_pattern.match(ln)
        if m:
            ref_map[m.group(1).strip().lower()] = m.group(2).strip()

    inline_img_pattern = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
    ref_img_pattern = re.compile(r"!\[([^\]]*)\]\[([^\]]*)\]")

    def _to_img_src(path_or_url: str) -> str:
        p = (path_or_url or "").strip()
        if not p:
            return image_prefix.rstrip("/")
        p = p.strip("<>")
        if p.startswith(("http://", "https://", "data:")):
            return p
        if p.startswith("images/"):
            _, _, fname = p.partition("/")
            return (
                f"{image_prefix}{html.escape(fname)}"
                if fname
                else image_prefix.rstrip("/")
            )
        # Other relative paths (e.g. "foo.png", "./foo.png")
        return f"{image_prefix}{html.escape(p.lstrip('./'))}"

    for line in lines:
        # Skip reference definition lines (already consumed in ref_map)
        if ref_def_pattern.match(line):
            continue
        stripped = line.strip()
        if not stripped:
            parts.append("<br>")
            continue
        segs = []
        pos = 0

        # Scan for both inline and reference image patterns in appearance order.
        matches = []
        matches.extend(
            [
                ("inline", m.start(), m.end(), m)
                for m in inline_img_pattern.finditer(stripped)
            ]
        )
        matches.extend(
            [("ref", m.start(), m.end(), m) for m in ref_img_pattern.finditer(stripped)]
        )
        matches.sort(key=lambda x: x[1])

        for kind, start, end, m in matches:
            if start < pos:
                continue
            prefix_text = stripped[pos:start].rstrip()
            if prefix_text:
                segs.append(_inline_strong(prefix_text))

            if kind == "inline":
                alt, path_or_url = m.group(1), m.group(2)
            else:
                alt = m.group(1)
                ref_key = (m.group(2) or alt or "").strip().lower()
                path_or_url = ref_map.get(ref_key, "")
            if path_or_url:
                img_src = _to_img_src(path_or_url)
                segs.append(f'<img src="{img_src}" alt="{html.escape(alt or "")}">')
            else:
                segs.append(_inline_strong(m.group(0)))
            pos = end

        suffix_text = stripped[pos:].strip()
        if suffix_text:
            segs.append(_inline_strong(suffix_text))
        if segs:
            parts.append("<p>" + " ".join(segs) + "</p>")
        else:
            parts.append("<p>" + _inline_strong(line) + "</p>")
    return _sanitize_tutorial_html("\n".join(parts))


def _is_remote_url(url: str) -> bool:
    return (url or "").startswith("http://") or (url or "").startswith("https://")


def _is_safe_task_component(value: str) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and "\x00" not in value
    )


def _is_allowed_task_key(task_type: str, task_id: str, allowed_task_keys: set) -> bool:
    return (
        _is_safe_task_component(task_type)
        and _is_safe_task_component(task_id)
        and (task_type, task_id) in allowed_task_keys
    )


def _path_is_within(path: str, root: str) -> bool:
    try:
        resolved_root = os.path.realpath(root)
        return (
            os.path.commonpath((os.path.realpath(path), resolved_root)) == resolved_root
        )
    except (OSError, ValueError):
        return False


def _contained_tutorial_markdown_path(
    path: Optional[str], tutorial_base: str
) -> Optional[str]:
    if not path or os.path.basename(path) != "article_markdown.md":
        return None
    resolved = os.path.realpath(path)
    if not _path_is_within(resolved, tutorial_base):
        return None
    return resolved


def _sanitize_filename(name: str, fallback: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]", "_", (name or "").strip())
    return base or fallback


def _unwrap_link_wrapped_images(md_content: str) -> str:
    """Normalize [![alt](img)](link) to ![alt](img), including nested repeats."""
    s = md_content or ""
    while True:
        new_s = _LINK_WRAPPED_IMAGE_RE.sub(r"\1", s)
        if new_s == s:
            break
        s = new_s
    return s


def _strip_heading_links(md_content: str) -> str:
    """Normalize heading links so URLs are not shown in Tutorial headers."""
    if not md_content:
        return md_content
    out_lines: List[str] = []
    for line in md_content.splitlines():
        m = _HEADING_LINK_RE.match(line)
        if m:
            out_lines.append(f"{m.group(1)}{m.group(2)}")
        else:
            out_lines.append(line)
    return "\n".join(out_lines)


def build_start_state_html(task_info: Optional[dict]) -> str:
    """
    Build HTML summary for all setup/config steps in task order.
    Returns empty string if no config is present.
    """
    if not isinstance(task_info, dict):
        return ""
    config = task_info.get("config")
    if not isinstance(config, list):
        return ""

    lines: List[str] = []
    for i, step in enumerate(config, start=1):
        if not isinstance(step, dict):
            continue
        step_type = (step.get("type") or "").strip()
        raw_params = step.get("parameters")
        params: Dict[str, object] = raw_params if isinstance(raw_params, dict) else {}
        base_label = f"Step {i}: {step_type or 'unknown'}"

        if step_type == "chrome_open_tabs":
            urls = params.get("urls_to_open")
            if isinstance(urls, list) and urls:
                lines.append(base_label)
                for u in urls:
                    u_str = (u or "").strip() if isinstance(u, str) else str(u)
                    if u_str:
                        lines.append(f"  - url: {u_str}")
            else:
                lines.append(base_label)
        elif step_type == "download":
            files = params.get("files")
            if isinstance(files, list) and files:
                lines.append(base_label)
                for item in files:
                    if not isinstance(item, dict):
                        continue
                    path = (item.get("path") or "").strip()
                    url = (item.get("url") or "").strip()
                    if path:
                        lines.append(f"  - path: {path}")
                    if url:
                        lines.append(f"  - url: {url}")
            else:
                lines.append(base_label)
        else:
            if params:
                try:
                    params_text = json.dumps(params, ensure_ascii=False, sort_keys=True)
                except Exception:
                    params_text = str(params)
                lines.append(f"{base_label} | params: {params_text}")
            else:
                lines.append(base_label)

    if not lines:
        return ""
    lis = "".join(f"<li><code>{html.escape(line)}</code></li>" for line in lines)
    return f"<ul>{lis}</ul>"


def is_task_infeasible(task_info: Optional[dict]) -> bool:
    """Return True when task evaluator is explicitly marked as infeasible."""
    if not isinstance(task_info, dict):
        return False
    evaluator = task_info.get("evaluator")
    if isinstance(evaluator, dict):
        func = evaluator.get("func")
        if isinstance(func, str):
            return func.strip() == "infeasible"
        if isinstance(func, list):
            for item in func:
                if isinstance(item, str) and item.strip() == "infeasible":
                    return True
    return False


def _download_images_and_rewrite_markdown(
    md_content: str,
    task_dir: str,
    timeout_s: int = 20,
    *,
    download_remote_images: bool = True,
) -> Tuple[str, Dict]:
    """Clean markdown and optionally download remote images to local paths."""
    if not md_content:
        return md_content, {
            "extracted_count": 0,
            "downloaded_count": 0,
            "failed_count": 0,
            "downloaded": [],
            "failed": [],
        }

    # Normalize heading links so article_markdown.md does not keep header URLs.
    md_content = _strip_heading_links(md_content)
    # Then flatten markdown forms like [![...](...)](...) so image URLs are extractable.
    md_content = _unwrap_link_wrapped_images(md_content)

    if not download_remote_images:
        return md_content, {
            "extracted_count": 0,
            "downloaded_count": 0,
            "failed_count": 0,
            "downloaded": [],
            "failed": [],
        }

    images_dir = Path(task_dir) / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    url_to_local: Dict[str, str] = {}
    downloaded: List[Dict[str, str]] = []
    failed: List[str] = []
    extracted_count = 0

    def repl(match: re.Match) -> str:
        nonlocal extracted_count
        alt = match.group(1)
        raw_url = (match.group(2) or "").strip()
        if not _is_remote_url(raw_url):
            return match.group(0)
        extracted_count += 1

        if raw_url in url_to_local:
            return f"![{alt}]({url_to_local[raw_url]})"

        try:
            parsed = urlparse(raw_url)
            basename = unquote(os.path.basename(parsed.path or "")).strip()
            if not basename:
                basename = f"image_{len(downloaded)}.jpg"
            basename = _sanitize_filename(basename, f"image_{len(downloaded)}.jpg")
            stem, ext = os.path.splitext(basename)
            ext = ext or ".jpg"

            # Reuse existing file names when possible, otherwise avoid collisions.
            candidate = f"{stem}{ext}"
            dest = images_dir / candidate
            idx = 1
            while dest.exists() and raw_url not in url_to_local:
                candidate = f"{stem}_{idx}{ext}"
                dest = images_dir / candidate
                idx += 1

            if not dest.exists():
                resp = session.get(raw_url, timeout=timeout_s)
                resp.raise_for_status()
                with open(dest, "wb") as f:
                    f.write(resp.content)

            local_ref = f"images/{dest.name}"
            url_to_local[raw_url] = local_ref
            downloaded.append({"url": raw_url, "path": str(dest)})
            return f"![{alt}]({local_ref})"
        except Exception:
            failed.append(raw_url)
            return match.group(0)

    rewritten = _IMAGE_MD_RE.sub(repl, md_content)
    failed_unique = sorted(set(failed))
    return rewritten, {
        "extracted_count": extracted_count,
        "downloaded_count": len(downloaded),
        "failed_count": len(failed_unique),
        "downloaded": downloaded,
        "failed": failed_unique,
    }


def build_sections(
    task_rows: List[Dict[str, str]],
    examples_base: str,
    tutorial_base: str,
    tutorial_index: dict,
    get_image_prefix: Callable[[str, str], str],
    out_images_dir: Optional[str] = None,
) -> Tuple[List[dict], int, int, List[Tuple[str, str, str]]]:
    """
    Build list of section dicts (task_type, task_id, instruction, tutorial_html, tutorial_dir).
    get_image_prefix(task_type, task_id) returns the URL or path prefix for images.
    If out_images_dir is set, copy tutorial images there under images/<task_type>/<task_id>/.
    Returns (sections, total, with_tutorial, without_tutorial_list).
    """
    sections: List[dict] = []
    total = 0
    with_tutorial = 0
    without_tutorial: List[Tuple[str, str, str]] = []

    for row in task_rows:
        task_type = row["task_type"]
        task_id = row["task_id"]
        instruction = (row.get("instruction") or "No instruction").strip()
        task_info = get_task_info(examples_base, task_type, task_id)
        start_state_html = build_start_state_html(task_info)
        is_infeasible = is_task_infeasible(task_info)
        total += 1

        md_path = resolve_tutorial_markdown_path(
            tutorial_base=tutorial_base,
            tutorial_index=tutorial_index,
            task_type=task_type,
            task_id=task_id,
            instruction=instruction,
        )
        if not md_path:
            without_tutorial.append((task_type, task_id, instruction))
            tutorial_html = ""
            tutorial_dir = None
            md_content = ""
            tutorial_urls: List[str] = []
            tutorial_source_type = "human_with_url"
        else:
            with_tutorial += 1
            tutorial_data = load_tutorial_content(md_path)
            tutorial_dir = tutorial_data["tutorial_dir"]
            md_content = tutorial_data["tutorial_markdown"]
            tutorial_urls = tutorial_data["tutorial_urls"]
            tutorial_source_type = tutorial_data["tutorial_source_type"]

            image_prefix = get_image_prefix(task_type, task_id)
            if out_images_dir:
                dest_img_dir = os.path.join(out_images_dir, task_type, task_id)
                src_images = os.path.join(tutorial_dir, "images")
                if os.path.isdir(src_images):
                    os.makedirs(dest_img_dir, exist_ok=True)
                    for fname in os.listdir(src_images):
                        src = os.path.join(src_images, fname)
                        if os.path.isfile(src):
                            shutil.copy2(src, os.path.join(dest_img_dir, fname))

            tutorial_html = markdown_to_html(md_content, image_prefix)

        section_id = f"{task_type}_{task_id}"
        sections.append(
            {
                "id": section_id,
                "task_type": task_type,
                "task_id": task_id,
                "instruction": instruction,
                "start_state_html": start_state_html,
                "is_infeasible": is_infeasible,
                "tutorial_html": tutorial_html,
                "tutorial_dir": tutorial_dir,
                "tutorial_markdown": md_content,
                "tutorial_urls": tutorial_urls,
                "tutorial_source_type": tutorial_source_type,
            }
        )

    return (sections, total, with_tutorial, without_tutorial)


def backfill_source_type_for_existing_tutorials(
    task_rows: List[Dict[str, str]], tutorial_base: str
) -> int:
    """
    Normalize source_type in meta.json for all existing tutorials.

    Rule:
      - If tutorial has at least one URL (url / urls in meta) -> human_with_url
      - Otherwise -> ai_generated

    Returns number of meta files updated.
    """
    updated = 0
    for row in task_rows:
        task_type = row["task_type"]
        task_id = row["task_id"]
        task_dir = os.path.join(tutorial_base, task_type, task_id)
        md_path = os.path.join(task_dir, "article_markdown.md")
        if not os.path.isfile(md_path):
            continue
        meta_path = os.path.join(task_dir, "meta.json")
        meta = {}
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f) or {}
            except Exception:
                meta = {}
        urls = _get_tutorial_urls_from_meta(meta)
        desired = "human_with_url" if urls else "ai_generated"
        current = _normalize_source_type(meta.get("source_type") or "")
        if current == desired:
            continue
        meta["id"] = task_id
        meta["category"] = task_type
        meta["source_type"] = desired
        if "fetched_at_unix" not in meta:
            meta["fetched_at_unix"] = int(time.time())
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
            f.write("\n")
        updated += 1
    return updated


def rewrite_images_for_existing_tutorials(tutorial_base: str) -> Tuple[int, int, int]:
    """
    For all existing tutorials under tutorial_base, rewrite markdown so that any remote
    image URLs are downloaded into tutorial_dir/images/ and rewritten to local
    images/<filename> paths (using _download_images_and_rewrite_markdown).

    Returns (tutorial_count, total_downloaded, total_failed).
    """
    tutorial_count = 0
    total_downloaded = 0
    total_failed = 0
    for root, dirs, files in os.walk(tutorial_base):
        if "article_markdown.md" not in files:
            continue
        task_dir = root
        md_path = os.path.join(task_dir, "article_markdown.md")
        try:
            with open(md_path, "r", encoding="utf-8") as f:
                md_content = f.read()
        except Exception:
            continue
        if not md_content:
            continue
        saved_markdown, image_stats = _download_images_and_rewrite_markdown(
            md_content, task_dir
        )
        # If nothing changed and no images were processed, skip writing.
        if saved_markdown == md_content and not image_stats.get("downloaded"):
            continue
        try:
            with open(md_path, "w", encoding="utf-8") as f:
                f.write(saved_markdown)
        except Exception:
            continue
        tutorial_count += 1
        total_downloaded += image_stats.get("downloaded_count", 0)
        total_failed += image_stats.get("failed_count", 0)

        # Merge image stats into images.json (best-effort; ignore errors).
        images_json_path = os.path.join(task_dir, "images.json")
        existing_images: Dict = {}
        if os.path.isfile(images_json_path):
            try:
                with open(images_json_path, "r", encoding="utf-8") as f:
                    existing_images = json.load(f) or {}
            except Exception:
                existing_images = {}
        existing_downloaded = existing_images.get("downloaded") or []
        existing_failed = existing_images.get("failed") or []
        existing_keys = {
            (d.get("url"), d.get("path"))
            for d in existing_downloaded
            if isinstance(d, dict)
        }
        merged_downloaded = list(existing_downloaded)
        for item in image_stats.get("downloaded", []):
            key = (item.get("url"), item.get("path"))
            if key not in existing_keys:
                merged_downloaded.append(item)
                existing_keys.add(key)
        merged_failed = sorted(
            set(existing_failed) | set(image_stats.get("failed", []))
        )
        try:
            with open(images_json_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "downloaded": merged_downloaded,
                        "failed": merged_failed,
                        "extracted_count": image_stats.get("extracted_count", 0),
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
                f.write("\n")
        except Exception:
            # Non-fatal; markdown has already been updated.
            pass

    return tutorial_count, total_downloaded, total_failed


def _group_sections_by_category(sections: List[dict]) -> List[Tuple[str, List[dict]]]:
    """Group section dicts by task_type. Returns list of (task_type, sections) in order."""
    from collections import OrderedDict

    grouped: OrderedDict[str, List[dict]] = OrderedDict()
    for s in sections:
        tt = s["task_type"]
        if tt not in grouped:
            grouped[tt] = []
        grouped[tt].append(s)
    return list(grouped.items())


def _data_attr_escape(s: str) -> str:
    """Escape string for safe use in HTML data attribute."""
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _json_for_script(value: object) -> str:
    """Serialize JSON without allowing a value to close an inline script tag."""

    return (
        json.dumps(value, ensure_ascii=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_index_html(
    sections: List[dict],
    total: int,
    with_tutorial: int,
    without_tutorial_count: int,
    task_config_display: str,
) -> str:
    """Render the full index HTML page. List view (categories + task cards); task detail view with Instruction/Tutorial boxes and N/P shortcuts."""
    grouped = _group_sections_by_category(sections)

    # Build TASK_ORDER for prev/next navigation (same order as sections)
    task_order = []
    category_html_parts = []
    for task_type, type_sections in grouped:
        n = len(type_sections)
        type_header = (
            f'<div class="task-type-header">'
            f'<span class="task-type-name"><i class="fas fa-layer-group"></i> {html.escape(task_type)}</span>'
            f'<div class="task-type-stats">'
            f'<span class="task-stat"><i class="fas fa-tasks"></i> {n} total</span>'
            f"</div></div>"
        )
        task_cards = []
        for s in type_sections:
            task_order.append({"task_type": s["task_type"], "task_id": s["task_id"]})
            task_id = html.escape(s["task_id"])
            instruction = s["instruction"]
            instruction_escaped = html.escape(instruction)
            data_instruction = _data_attr_escape(instruction)
            tutorial_html = _sanitize_tutorial_html(s["tutorial_html"])
            has_tutorial = bool((s.get("tutorial_markdown") or "").strip())
            is_infeasible = bool(s.get("is_infeasible"))
            infeasible_text = "Infeasible" if is_infeasible else "Feasible"
            infeasible_cls = "infeasible" if is_infeasible else "feasible"
            feasibility_badge = (
                f'<span class="task-feasibility-badge {infeasible_cls}">{html.escape(infeasible_text)}</span>'
                if is_infeasible
                else ""
            )
            task_card_cls = "task-card" + ("" if has_tutorial else " task-card-missing")
            tutorial_body_cls = "tutorial-body" + (
                "" if has_tutorial else " tutorial-missing"
            )
            tutorial_body_content = (
                tutorial_html
                if has_tutorial
                else (
                    '<div class="tutorial-missing-note">No tutorial yet. Paste one below in Tutorial Editor.</div>'
                    f'<div class="tutorial-missing-subnote {infeasible_cls}">{html.escape(infeasible_text)}</div>'
                )
            )
            task_cards.append(
                f'<div class="{task_card_cls}" id="{html.escape(s["id"])}" data-task-type="{html.escape(s["task_type"])}" data-task-id="{task_id}" data-instruction="{data_instruction}">'
                f'<div class="task-header">'
                f'<div class="task-title"><i class="fas fa-tasks"></i> Task ID: <span class="task-id-link">{task_id}</span>{feasibility_badge}</div>'
                f"</div>"
                f'<div class="task-instruction"><strong><i class="fas fa-info-circle"></i> Instruction:</strong> {instruction_escaped}</div>'
                f'<details class="task-tutorial-details"><summary>Tutorial</summary>'
                f'<div class="{tutorial_body_cls}">{tutorial_body_content}</div>'
                f"</details></div>"
            )
        tasks_container = f'<div class="tasks-container">{"".join(task_cards)}</div>'
        category_html_parts.append(
            f'<div class="task-type" data-task-type="{html.escape(task_type)}">'
            f"{type_header}{tasks_container}"
            f"</div>"
        )

    categories_html = "\n".join(category_html_parts)
    task_order_json = _json_for_script(task_order)
    task_editor_data = {}
    for s in sections:
        key = f"{s['task_type']}/{s['task_id']}"
        task_editor_data[key] = {
            "task_type": s["task_type"],
            "task_id": s["task_id"],
            "instruction": s["instruction"],
            "start_state_html": s.get("start_state_html", ""),
            "is_infeasible": bool(s.get("is_infeasible")),
            "markdown": s.get("tutorial_markdown", ""),
            "tutorial_urls": s.get("tutorial_urls", []),
            "source_type": s.get("tutorial_source_type", "human_with_url"),
        }
    task_editor_data_json = _json_for_script(task_editor_data)

    # CSS: list view (index) + task detail view (monitor task_detail.css style)
    monitor_css = """
body { font-family: 'Segoe UI', Arial, sans-serif; margin: 0; padding: 0; background: linear-gradient(135deg, #f4f6fa 0%, #e9f0f9 100%); }
.layout-container { position: relative; max-width: 1200px; margin: 20px auto; padding: 0 20px; }
.main-content { background: #fff; border-radius: 14px; box-shadow: 0 8px 32px rgba(0,0,0,0.1); padding: 36px 44px; }
html.route-pending .layout-container { opacity: 0; }
#list-view { }
#detail-view { display: none; }
#detail-view.active { display: block; }
#list-view.hidden { display: none !important; }
h1 { font-size: 2em; margin-bottom: 24px; color: #1a237e; position: relative; }
h1:after { content: ''; display: block; width: 70px; height: 4px; background: linear-gradient(90deg, #007bff, #00c6ff); margin: 12px 0 0; border-radius: 2px; }
.detail-h1 .task-id { font-size: 0.5em; font-weight: normal; background: linear-gradient(135deg, #e3f2fd, #bbdefb); color: #0d47a1; padding: 5px 12px; border-radius: 20px; margin-left: 10px; vertical-align: middle; }
.summary { background: #f8faff; padding: 1rem 1.25rem; border-radius: 10px; margin-bottom: 1.5rem; border: 1px solid #e0eaf5; }
.summary p { margin: 0.35rem 0; }
.task-type { margin-bottom: 24px; position: relative; background: #ffffff; border-radius: 16px; box-shadow: 0 6px 24px rgba(0,0,0,0.06); overflow: hidden; transition: all 0.4s; }
.task-type-header { display: flex; justify-content: space-between; align-items: center; padding: 18px 24px; background: linear-gradient(90deg, #f8faff 0%, #eef5ff 100%); border-bottom: 1px solid #e0eaf5; cursor: pointer; transition: all 0.3s; }
.task-type-header:hover { background: linear-gradient(90deg, #e9f3ff 0%, #d8eaff 100%); }
.task-type-name { font-size: 1.3em; font-weight: 600; color: #0056b3; }
.task-type-name i { margin-right: 12px; }
.task-type-stats { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.task-stat { font-size: 0.9em; padding: 4px 10px; border-radius: 20px; background: #f0f4f8; color: #566b8c; }
.task-stat i { margin-right: 5px; }
.tasks-container { padding: 20px; transition: all 0.4s cubic-bezier(.4,0,.2,1); opacity: 1; max-height: none; overflow-y: auto; }
.task-type.collapsed .tasks-container { max-height: 0 !important; opacity: 0; padding: 0; overflow: hidden; }
.task-type.collapsed .task-type-header { border-bottom: none; }
.task-card { border: none; background: #f8faff; padding: 22px; margin-bottom: 16px; border-radius: 12px; box-shadow: 0 3px 10px rgba(0,0,0,0.04); transition: all 0.3s ease; position: relative; z-index: 2; cursor: pointer; }
.task-card:last-child { margin-bottom: 5px; }
.task-card:hover { box-shadow: 0 10px 30px rgba(0,123,255,0.12); transform: translateY(-3px); }
.task-card.task-card-missing {
  background: #fff7f7;
  border: 1px solid #fecaca;
  box-shadow: 0 3px 10px rgba(239,68,68,0.08);
}
.task-card.task-card-missing:hover {
  box-shadow: 0 10px 26px rgba(239,68,68,0.18);
}
.task-header { display: flex; justify-content: space-between; margin-bottom: 14px; align-items: center; }
.task-title { font-size: 1.2em; font-weight: 600; color: #1a237e; }
.task-id-link { color: #5e35b1; }
.task-feasibility-badge {
  display: inline-block;
  margin-left: 10px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 0.78em;
  font-weight: 600;
  letter-spacing: 0.02em;
}
.task-feasibility-badge.feasible {
  background: #e0f7ec;
  color: #0b7040;
}
.task-feasibility-badge.infeasible {
  background: #fee2e2;
  color: #b91c1c;
}
.task-instruction { margin-bottom: 12px; color: #333; font-size: 1.05em; }
.task-tutorial-details { margin-top: 12px; }
.task-tutorial-details summary { cursor: pointer; font-weight: 600; color: #0056b3; }
.tutorial-body { margin-top: 0.5rem; }
.tutorial-body img { max-width: 100%; height: auto; border: 1px solid #ddd; border-radius: 4px; margin: 0.5em 0; }
.tutorial-body p { margin: 0.75em 0; }
.tutorial-body strong { font-weight: 600; }
.instruction-category-label { font-weight: 600; color: #0056b3; margin-right: 4px; }
.instruction-category { margin-top: 4px; font-size: 0.98em; color: #3f4c6b; }
/* Task detail view nav (same as monitor task_detail) */
.nav-links-row { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 20px; margin-bottom: 28px; }
.back-link { display: inline-block; color: #fff; background: linear-gradient(135deg, #007bff, #0056b3); padding: 10px 24px; border-radius: 30px; font-weight: 600; font-size: 1.1em; text-decoration: none; box-shadow: 0 4px 12px rgba(0, 123, 255, 0.18); transition: all 0.3s; }
.back-link:hover { background: linear-gradient(135deg, #0056b3, #0078d7); color: #fff; box-shadow: 0 6px 18px rgba(0, 123, 255, 0.28); transform: translateY(-2px); }
.task-nav-buttons { display: flex; align-items: center; gap: 10px; }
.task-nav-link { display: inline-flex; align-items: center; gap: 6px; padding: 8px 16px; border-radius: 8px; font-weight: 600; font-size: 0.95em; text-decoration: none; transition: all 0.2s; border: 1px solid rgba(0, 86, 179, 0.4); color: #0056b3; background: rgba(0, 123, 255, 0.08); }
.task-nav-link:hover { background: rgba(0, 123, 255, 0.18); color: #004494; }
.task-nav-link .shortcut { font-size: 0.8em; opacity: 0.85; margin-left: 2px; }
.task-nav-link.hidden { display: none !important; }
/* Instruction and Tutorial boxes (monitor screenshot-nav-instruction style) */
.screenshot-nav-instruction, .screenshot-nav-tutorial { margin-bottom: 24px; padding: 16px 20px; background: #f8fafc; border-radius: 8px; border-left: 4px solid #007bff; scroll-margin-top: 20px; }
.screenshot-nav-instruction h2, .screenshot-nav-tutorial h2 { margin-top: 0; margin-bottom: 10px; font-size: 1.2em; color: #0056b3; }
.screenshot-nav-instruction .instruction-text, .screenshot-nav-tutorial .tutorial-content { margin: 0; font-size: 1.05em; line-height: 1.5; color: #333; }
.screenshot-nav-start-state ul { margin: 0; padding-left: 1.2em; }
.screenshot-nav-start-state li { margin: 0.35em 0; }
.screenshot-nav-tutorial .tutorial-content img { max-width: 100%; height: auto; border: 1px solid #ddd; border-radius: 4px; margin: 0.5em 0; }
.screenshot-nav-tutorial.tutorial-panel-missing { border-left-color: #ef4444; background: #fff7f7; }
.screenshot-nav-tutorial.tutorial-panel-missing h2 { color: #b42318; }
.tutorial-missing {
  border: 1px solid #ef4444;
  background: #fff1f2;
  border-radius: 8px;
  padding: 10px 12px;
  min-height: 42px;
}
.tutorial-missing-note { color: #991b1b; font-weight: 600; }
.tutorial-missing-subnote { margin-top: 6px; font-size: 0.93em; font-weight: 600; }
.tutorial-missing-subnote.feasible { color: #166534; }
.tutorial-missing-subnote.infeasible { color: #991b1b; }
.tutorial-editor-box { margin-top: 22px; padding: 16px 20px; background: #f8fafc; border-radius: 8px; border-left: 4px solid #22a06b; }
.tutorial-editor-box h2 { margin-top: 0; margin-bottom: 10px; font-size: 1.2em; color: #116149; }
.tutorial-editor-box .hint { margin: 0 0 12px; color: #3f536e; font-size: 0.95em; }
.tutorial-editor-box label { display: block; font-weight: 600; margin: 10px 0 6px; color: #1f2d3d; }
.tutorial-editor-box input[type="url"], .tutorial-editor-box textarea {
  width: 100%; box-sizing: border-box; border: 1px solid #cfd9e6; border-radius: 8px;
  padding: 10px 12px; font-family: inherit; font-size: 0.98em; background: #fff;
}
.tutorial-editor-box textarea { resize: vertical; line-height: 1.4; }
#tutorial-urls-input { min-height: 84px; }
#tutorial-markdown-input { min-height: 220px; }
.tutorial-source-buttons { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 2px; }
.tutorial-source-btn {
  border: 1px solid #cfd9e6; border-radius: 8px; padding: 8px 12px; font-weight: 600;
  cursor: pointer; background: #fff; color: #1f2d3d; transition: all 0.15s ease-in-out;
}
.tutorial-source-btn.active { background: #e9f3ff; border-color: #2a7de1; color: #0d47a1; }
.tutorial-editor-actions { margin-top: 12px; display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.tutorial-editor-btn {
  border: none; border-radius: 8px; padding: 9px 14px; font-weight: 600; cursor: pointer;
  background: linear-gradient(135deg, #14a46f, #0f7f55); color: #fff; box-shadow: 0 2px 6px rgba(0,0,0,0.12);
}
.tutorial-editor-btn.secondary { background: #e9f0f9; color: #124; box-shadow: none; border: 1px solid #cfd9e6; }
.tutorial-editor-status { font-size: 0.92em; color: #3f536e; }
.tutorial-editor-status.ok { color: #0f7f55; }
.tutorial-editor-status.err { color: #b42318; }
"""
    toggle_script = """
document.querySelectorAll('.task-type').forEach(function(section) {
  var header = section.querySelector('.task-type-header');
  var container = section.querySelector('.tasks-container');
  if (!header || !container) return;
  header.addEventListener('click', function(e) { if (!e.target.closest('.task-card')) { section.classList.toggle('collapsed'); container.setAttribute('aria-hidden', section.classList.contains('collapsed')); } });
});
"""
    detail_script = (
        """
var TASK_ORDER = """
        + task_order_json
        + """;
var TASK_EDITOR_DATA = """
        + task_editor_data_json
        + """;
var listView = document.getElementById('list-view');
var detailView = document.getElementById('detail-view');
var detailTitle = document.getElementById('detail-task-id');
var detailInstruction = document.getElementById('detail-instruction');
var detailCategory = document.getElementById('detail-category');
var detailStartStateBox = document.getElementById('detail-start-state-box');
var detailStartState = document.getElementById('detail-start-state-content');
var detailTutorial = document.getElementById('detail-tutorial-content');
var editUrlsInput = document.getElementById('tutorial-urls-input');
var editSourceTypeInput = document.getElementById('tutorial-source-type-input');
var sourceHumanBtn = document.getElementById('tutorial-source-human');
var sourceAiBtn = document.getElementById('tutorial-source-ai');
var editMarkdownInput = document.getElementById('tutorial-markdown-input');
var statusEl = document.getElementById('tutorial-editor-status');
var prevLinks = Array.prototype.slice.call(document.querySelectorAll('.task-nav-prev'));
var nextLinks = Array.prototype.slice.call(document.querySelectorAll('.task-nav-next'));
var currentTask = null;
var autoSaveTimer = null;
var autoSaveSeq = 0;

function getTaskIndex(type, id) {
  for (var i = 0; i < TASK_ORDER.length; i++) {
    if (TASK_ORDER[i].task_type === type && TASK_ORDER[i].task_id === id) return i;
  }
  return -1;
}
function getCard(type, id) {
  return document.getElementById(type + '_' + id);
}
function isSafeTutorialUrl(value, attribute) {
  var normalized = String(value || '').trim();
  if (!normalized || normalized.indexOf('//') === 0) return false;
  var compact = normalized.toLowerCase().replace(/[\x00-\x20]+/g, '');
  var match = compact.match(/^([a-z][a-z0-9+.-]*):/);
  if (!match) return true;
  return match[1] === 'http' || match[1] === 'https'
    || (attribute === 'href' && match[1] === 'mailto');
}
function sanitizeTutorialHtml(htmlContent) {
  if (typeof DOMParser === 'undefined') return '';
  var parsed = new DOMParser().parseFromString(String(htmlContent || ''), 'text/html');
  var allowedTags = {
    a:1, abbr:1, b:1, blockquote:1, br:1, code:1, dd:1, del:1, div:1, dl:1, dt:1,
    em:1, h1:1, h2:1, h3:1, h4:1, h5:1, h6:1, hr:1, i:1, img:1, kbd:1, li:1,
    ol:1, p:1, pre:1, q:1, s:1, span:1, strong:1, sub:1, sup:1, table:1, tbody:1,
    td:1, tfoot:1, th:1, thead:1, tr:1, u:1, ul:1
  };
  var blockedTags = {
    audio:1, base:1, button:1, canvas:1, embed:1, form:1, iframe:1, input:1, link:1,
    meta:1, noscript:1, object:1, script:1, select:1, style:1, svg:1, template:1,
    textarea:1, video:1
  };
  var allowedAttrs = { alt:1, colspan:1, height:1, href:1, rowspan:1, src:1, start:1, title:1, width:1 };
  Array.prototype.slice.call(parsed.body.querySelectorAll('*')).forEach(function(el) {
    var tag = (el.tagName || '').toLowerCase();
    if (blockedTags[tag]) {
      el.remove();
      return;
    }
    if (!allowedTags[tag]) {
      var textNode = parsed.createTextNode(el.textContent || '');
      if (el.parentNode) el.parentNode.replaceChild(textNode, el);
      return;
    }
    Array.prototype.slice.call(el.attributes).forEach(function(attr) {
      var name = (attr.name || '').toLowerCase();
      if (!allowedAttrs[name] || ((name === 'href' || name === 'src') && !isSafeTutorialUrl(attr.value, name))) {
        el.removeAttribute(attr.name);
      }
    });
  });
  return parsed.body.innerHTML;
}
function setTutorialHtml(targetEl, htmlContent, isInfeasible) {
  if (!targetEl) return;
  var content = sanitizeTutorialHtml(htmlContent);
  var isMissing = !content.trim();
  var panel = targetEl.closest('.screenshot-nav-tutorial');
  var taskCard = targetEl.closest('.task-card');
  if (panel) panel.classList.toggle('tutorial-panel-missing', isMissing);
  if (taskCard) taskCard.classList.toggle('task-card-missing', isMissing);
  targetEl.classList.toggle('tutorial-missing', isMissing);
  var infeasibleText = isInfeasible ? 'Infeasible' : 'Feasible';
  var infeasibleCls = isInfeasible ? 'infeasible' : 'feasible';
  targetEl.innerHTML = isMissing
    ? '<div class="tutorial-missing-note">No tutorial yet. Paste one below in Tutorial Editor.</div>'
      + '<div class="tutorial-missing-subnote ' + infeasibleCls + '">' + infeasibleText + '</div>'
    : content;
}
async function refreshTaskFromServer(type, id) {
  try {
    var resp = await fetch('/api/tutorial/task?task_type=' + encodeURIComponent(type) + '&task_id=' + encodeURIComponent(id));
    var data = await resp.json();
    if (!resp.ok || !data.ok) return null;
    var key = type + '/' + id;
    if (!TASK_EDITOR_DATA[key]) TASK_EDITOR_DATA[key] = { task_type: type, task_id: id };
    TASK_EDITOR_DATA[key].markdown = data.tutorial_markdown || '';
    TASK_EDITOR_DATA[key].tutorial_urls = normalizeTutorialUrls(data.tutorial_urls || data.tutorial_url || []);
    TASK_EDITOR_DATA[key].source_type = data.tutorial_source_type || 'human_with_url';
    TASK_EDITOR_DATA[key].start_state_html = data.start_state_html || '';
    TASK_EDITOR_DATA[key].is_infeasible = !!data.is_infeasible;
    var card = getCard(type, id);
    if (card && typeof data.tutorial_html === 'string') {
      var cardTutorial = card.querySelector('.tutorial-body');
      setTutorialHtml(cardTutorial, data.tutorial_html, !!data.is_infeasible);
    }
    return data;
  } catch (err) {
    return null;
  }
}
function setSourceTypeUI(value) {
  var v = (value === 'ai_generated') ? 'ai_generated' : 'human_with_url';
  if (editSourceTypeInput) editSourceTypeInput.value = v;
  if (sourceHumanBtn) sourceHumanBtn.classList.toggle('active', v === 'human_with_url');
  if (sourceAiBtn) sourceAiBtn.classList.toggle('active', v === 'ai_generated');
}
function sourceTypeFromUrls(urls) {
  return normalizeTutorialUrls(urls).length > 0 ? 'human_with_url' : 'ai_generated';
}
function normalizeTutorialUrls(raw) {
  var items = [];
  if (Array.isArray(raw)) {
    items = raw.slice();
  } else if (typeof raw === 'string') {
    items = raw.split(/[\\n,;]+/);
  }
  var out = [];
  var seen = {};
  for (var i = 0; i < items.length; i++) {
    var u = (items[i] || '').trim();
    if (!u || seen[u]) continue;
    seen[u] = true;
    out.push(u);
  }
  return out;
}
function tutorialUrlsToText(urls) {
  return normalizeTutorialUrls(urls).join('\\n');
}
function updateNavLinks(idx) {
  prevLinks.forEach(function(link) {
    if (!link) return;
    var disable = idx <= 0;
    link.classList.toggle('hidden', disable);
    link.href = !disable && idx > 0
      ? '#task/' + encodeURIComponent(TASK_ORDER[idx-1].task_type) + '/' + encodeURIComponent(TASK_ORDER[idx-1].task_id)
      : 'javascript:void(0)';
  });
  nextLinks.forEach(function(link) {
    if (!link) return;
    var disable = (idx < 0 || idx >= TASK_ORDER.length - 1);
    link.classList.toggle('hidden', disable);
    link.href = !disable && idx >= 0 && idx < TASK_ORDER.length - 1
      ? '#task/' + encodeURIComponent(TASK_ORDER[idx+1].task_type) + '/' + encodeURIComponent(TASK_ORDER[idx+1].task_id)
      : 'javascript:void(0)';
  });
}
function showDetail(type, id) {
  var card = getCard(type, id);
  if (!card) return;
  var instruction = card.getAttribute('data-instruction') || '';
  var tutorialEl = card.querySelector('.tutorial-body');
  var tutorialHtml = tutorialEl ? tutorialEl.innerHTML : '';
  var editorKey = type + '/' + id;
  var editorData = TASK_EDITOR_DATA[editorKey] || {};
  detailTitle.textContent = id;
  detailInstruction.textContent = instruction;
  if (detailCategory) {
    detailCategory.textContent = '';
    var categoryLabel = document.createElement('span');
    categoryLabel.className = 'instruction-category-label';
    categoryLabel.textContent = 'Category (software):';
    detailCategory.appendChild(categoryLabel);
    detailCategory.appendChild(document.createTextNode(type));
  }
  var startStateHtml = (editorData.start_state_html || '');
  if (detailStartStateBox && detailStartState) {
    if (startStateHtml) {
      detailStartState.innerHTML = sanitizeTutorialHtml(startStateHtml);
      detailStartStateBox.style.display = '';
    } else {
      detailStartState.innerHTML = '';
      detailStartStateBox.style.display = 'none';
    }
  }
  setTutorialHtml(detailTutorial, tutorialHtml, !!editorData.is_infeasible);
  currentTask = { task_type: type, task_id: id };
  if (editUrlsInput) editUrlsInput.value = tutorialUrlsToText(editorData.tutorial_urls || []);
  setSourceTypeUI(sourceTypeFromUrls(editorData.tutorial_urls || []));
  if (editMarkdownInput) editMarkdownInput.value = editorData.markdown || '';
  if (statusEl) { statusEl.textContent = ''; statusEl.className = 'tutorial-editor-status'; }
  var idx = getTaskIndex(type, id);
  updateNavLinks(idx);
  listView.classList.add('hidden');
  detailView.classList.add('active');
  refreshTaskFromServer(type, id).then(function(data) {
    if (!data || !currentTask || currentTask.task_type !== type || currentTask.task_id !== id) return;
    setTutorialHtml(detailTutorial, data.tutorial_html || '', !!data.is_infeasible);
    if (editMarkdownInput) editMarkdownInput.value = data.tutorial_markdown || '';
    if (editUrlsInput) editUrlsInput.value = tutorialUrlsToText(data.tutorial_urls || data.tutorial_url || []);
    setSourceTypeUI(sourceTypeFromUrls(data.tutorial_urls || data.tutorial_url || []));
    if (detailStartStateBox && detailStartState) {
      if (data.start_state_html) {
        detailStartState.innerHTML = sanitizeTutorialHtml(data.start_state_html);
        detailStartStateBox.style.display = '';
      } else {
        detailStartState.innerHTML = '';
        detailStartStateBox.style.display = 'none';
      }
    }
  });
}
function showList() {
  listView.classList.remove('hidden');
  detailView.classList.remove('active');
}
function onHashChange() {
  var hash = window.location.hash;
  if (!hash || hash === '#' || !/^#task\\//.test(hash)) {
    showList();
    document.documentElement.classList.remove('route-pending');
    return;
  }
  var parts = hash.slice(1).split('/');
  if (parts.length >= 3) {
    var type = decodeURIComponent(parts[1]);
    var id = decodeURIComponent(parts.slice(2).join('/'));
    showDetail(type, id);
  }
  document.documentElement.classList.remove('route-pending');
}
document.addEventListener('DOMContentLoaded', function() {
  window.addEventListener('hashchange', onHashChange);
  if (window.__initialTaskHash && (!window.location.hash || window.location.hash === '#')) {{
    window.location.hash = window.__initialTaskHash;
    return;
  }}
  onHashChange();
  document.querySelectorAll('.task-card').forEach(function(card) {
    card.addEventListener('click', function() {
      var type = card.getAttribute('data-task-type');
      var id = card.getAttribute('data-task-id');
      if (type && id) window.location.hash = '#task/' + encodeURIComponent(type) + '/' + encodeURIComponent(id);
    });
  });
  document.addEventListener('keydown', function(e) {
    if (!detailView.classList.contains('active')) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    var tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : '';
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || e.target.isContentEditable) return;
    var idx = -1;
    var hash = window.location.hash;
    if (/^#task\\//.test(hash)) {
      var parts = hash.slice(1).split('/');
      if (parts.length >= 3) idx = getTaskIndex(decodeURIComponent(parts[1]), decodeURIComponent(parts.slice(2).join('/')));
    }
    if ((e.key === 'n' || e.key === 'N') && idx >= 0 && idx < TASK_ORDER.length - 1) {
      e.preventDefault();
      window.location.hash = '#task/' + encodeURIComponent(TASK_ORDER[idx+1].task_type) + '/' + encodeURIComponent(TASK_ORDER[idx+1].task_id);
    } else if ((e.key === 'p' || e.key === 'P') && idx > 0) {
      e.preventDefault();
      window.location.hash = '#task/' + encodeURIComponent(TASK_ORDER[idx-1].task_type) + '/' + encodeURIComponent(TASK_ORDER[idx-1].task_id);
    }
  });
  async function saveTutorialNow(payload) {
    var mySeq = ++autoSaveSeq;
    if (statusEl) { statusEl.textContent = 'Auto-saving...'; statusEl.className = 'tutorial-editor-status'; }
    try {
      var resp = await fetch('/api/tutorial/update', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      var data = await resp.json();
      if (!resp.ok || !data.ok) {
        throw new Error((data && data.error) ? data.error : ('HTTP ' + resp.status));
      }
      // Ignore stale responses if a newer autosave was queued.
      if (mySeq !== autoSaveSeq) return;
      var editorKey = payload.task_type + '/' + payload.task_id;
      if (TASK_EDITOR_DATA[editorKey]) {
        // Persist the rewritten markdown that uses local images/ paths,
        // so future edits operate on the local version instead of remote URLs.
        TASK_EDITOR_DATA[editorKey].markdown = (typeof data.saved_markdown === 'string')
          ? data.saved_markdown
          : (payload.tutorial_markdown || '');
        TASK_EDITOR_DATA[editorKey].tutorial_urls = normalizeTutorialUrls(data.saved_tutorial_urls || payload.tutorial_urls || []);
        TASK_EDITOR_DATA[editorKey].source_type = (typeof data.saved_source_type === 'string' && data.saved_source_type)
          ? data.saved_source_type
          : (payload.tutorial_source_type || 'human_with_url');
      }
      if (
        editMarkdownInput &&
        currentTask &&
        currentTask.task_type === payload.task_type &&
        currentTask.task_id === payload.task_id &&
        typeof data.saved_markdown === 'string'
      ) {
        // Replace the editor contents with the saved markdown that has local image paths.
        editMarkdownInput.value = data.saved_markdown;
      }
      if (
        detailTutorial &&
        currentTask &&
        currentTask.task_type === payload.task_type &&
        currentTask.task_id === payload.task_id &&
        typeof data.tutorial_html === 'string'
      ) {
        setTutorialHtml(detailTutorial, data.tutorial_html, !!(TASK_EDITOR_DATA[editorKey] && TASK_EDITOR_DATA[editorKey].is_infeasible));
      }
      var card = getCard(payload.task_type, payload.task_id);
      if (card && typeof data.tutorial_html === 'string') {
        var cardTutorial = card.querySelector('.tutorial-body');
        setTutorialHtml(cardTutorial, data.tutorial_html, !!(TASK_EDITOR_DATA[editorKey] && TASK_EDITOR_DATA[editorKey].is_infeasible));
      }
      if (statusEl) {
        statusEl.textContent = 'Auto-saved. Images downloaded: ' + (data.downloaded_count || 0) + ', failed: ' + (data.failed_count || 0) + '.';
        statusEl.className = 'tutorial-editor-status ok';
      }
    } catch (err) {
      if (statusEl) {
        statusEl.textContent = 'Auto-save failed: ' + (err && err.message ? err.message : String(err));
        statusEl.className = 'tutorial-editor-status err';
      }
    }
  }

  function scheduleAutoSave() {
    if (!currentTask || !editMarkdownInput || !editUrlsInput || !editSourceTypeInput) return;
    var tutorialUrls = normalizeTutorialUrls(editUrlsInput.value || '');
    setSourceTypeUI(sourceTypeFromUrls(tutorialUrls));
    var payload = {
      task_type: currentTask.task_type,
      task_id: currentTask.task_id,
      tutorial_markdown: editMarkdownInput.value || '',
      tutorial_urls: tutorialUrls,
      tutorial_source_type: editSourceTypeInput.value || 'ai_generated'
    };
    if (autoSaveTimer) clearTimeout(autoSaveTimer);
    autoSaveTimer = setTimeout(function() { saveTutorialNow(payload); }, 700);
  }

  if (editMarkdownInput) {
    editMarkdownInput.addEventListener('input', scheduleAutoSave);
    editMarkdownInput.addEventListener('paste', scheduleAutoSave);
  }
  if (editUrlsInput) {
    editUrlsInput.addEventListener('input', scheduleAutoSave);
    editUrlsInput.addEventListener('paste', scheduleAutoSave);
    editUrlsInput.addEventListener('change', scheduleAutoSave);
  }
  if (editSourceTypeInput) {
    editSourceTypeInput.addEventListener('change', scheduleAutoSave);
  }
  if (sourceHumanBtn) {
    sourceHumanBtn.addEventListener('click', function() {
      setSourceTypeUI('human_with_url');
      scheduleAutoSave();
    });
  }
  if (sourceAiBtn) {
    sourceAiBtn.addEventListener('click', function() {
      setSourceTypeUI('ai_generated');
      scheduleAutoSave();
    });
  }
});
"""
    )

    detail_view_html = """
  <div id="detail-view" class="main-content">
    <div class="nav-links-row">
      <a href="javascript:void(0)" class="back-link" id="back-to-home"><i class="fas fa-arrow-left"></i> Back to Home</a>
      <span class="task-nav-buttons">
        <a id="prev-task-link" href="javascript:void(0)" class="task-nav-link task-nav-prev" title="Previous task (P)"><i class="fas fa-chevron-left"></i> Previous Task <span class="shortcut">P</span></a>
        <a id="next-task-link" href="javascript:void(0)" class="task-nav-link task-nav-next" title="Next task (N)">Next Task <i class="fas fa-chevron-right"></i> <span class="shortcut">N</span></a>
      </span>
    </div>
    <h1 class="detail-h1">Task Detail <span class="task-id" id="detail-task-id"></span></h1>
    <div id="nav-instruction" class="screenshot-nav-instruction">
      <h2><i class="fas fa-tasks"></i> Instruction</h2>
      <p class="instruction-text" id="detail-instruction"></p>
      <p class="instruction-category" id="detail-category"></p>
    </div>
    <div class="screenshot-nav-instruction screenshot-nav-start-state" id="detail-start-state-box" style="display:none;">
      <h2><i class="fas fa-play-circle"></i> Start State</h2>
      <div class="instruction-text" id="detail-start-state-content"></div>
    </div>
    <div class="screenshot-nav-tutorial">
      <h2><i class="fas fa-book"></i> Tutorial</h2>
      <div class="tutorial-content" id="detail-tutorial-content"></div>
    </div>
    <div class="tutorial-editor-box">
      <h2><i class="fas fa-pen-square"></i> Tutorial Editor</h2>
      <p class="hint">Paste a better markdown tutorial and set one or more source URLs. Changes are auto-saved. Remote image URLs in markdown are auto-downloaded into local <code>images/</code>.</p>
      <label for="tutorial-urls-input">Tutorial URLs (one per line)</label>
      <textarea id="tutorial-urls-input" placeholder="https://example.com/tutorial-1&#10;https://example.com/tutorial-2"></textarea>
      <label for="tutorial-markdown-input">Tutorial Markdown</label>
      <textarea id="tutorial-markdown-input" placeholder="Paste markdown here..."></textarea>
      <label for="tutorial-source-type-input">Tutorial Source Type</label>
      <input id="tutorial-source-type-input" type="hidden" value="ai_generated">
      <div class="tutorial-source-buttons">
        <button id="tutorial-source-human" class="tutorial-source-btn" type="button">Human written (with URL)</button>
        <button id="tutorial-source-ai" class="tutorial-source-btn active" type="button">AI generated</button>
      </div>
      <div class="tutorial-editor-actions">
        <span id="tutorial-editor-status" class="tutorial-editor-status"></span>
      </div>
    </div>
    <div class="nav-links-row">
      <a href="javascript:void(0)" class="back-link" id="back-to-home"><i class="fas fa-arrow-left"></i> Back to Home</a>
      <span class="task-nav-buttons">
        <a id="prev-task-link" href="javascript:void(0)" class="task-nav-link task-nav-prev" title="Previous task (P)"><i class="fas fa-chevron-left"></i> Previous Task <span class="shortcut">P</span></a>
        <a id="next-task-link" href="javascript:void(0)" class="task-nav-link task-nav-next" title="Next task (N)">Next Task <i class="fas fa-chevron-right"></i> <span class="shortcut">N</span></a>
      </span>
    </div>
  </div>
"""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Inspect all tutorials</title>
<script>
(function(){{
  var h = window.location.hash;
  if (h && h !== '#' && /^#task\\//.test(h)) {{
    window.__initialTaskHash = h;
    document.documentElement.classList.add('route-pending');
  }}
}})();
</script>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/5.15.4/css/all.min.css">
<style>
{monitor_css}
</style>
</head>
<body>
<div class="layout-container">
  <div id="list-view">
  <div class="main-content">
    <h1>Inspect all tutorials</h1>
    <div class="summary">
      <p><strong>Total tasks:</strong> {total} &nbsp;|&nbsp; <strong>With tutorial:</strong> {with_tutorial} &nbsp;|&nbsp; <strong>Without tutorial:</strong> {without_tutorial_count}</p>
      <p>Task source: <code>{html.escape(task_config_display)}</code></p>
    </div>
    <div id="task-container">
{categories_html}
    </div>
  </div>
  </div>
{detail_view_html}
</div>
<script>
{toggle_script}
{detail_script}
document.getElementById('back-to-home').addEventListener('click', function(e) {{ e.preventDefault(); window.location.hash = ''; }});
</script>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(
        description="Inspect all tasks with Instruction + Tutorial (text + images)."
    )
    parser.add_argument(
        "--task-config",
        default="evaluation_examples/test_all_tutorial_RWoM.json",
        help="JSON file with { task_type: [task_id, ...] } (default: test_all_tutorial_RWoM.json)",
    )
    parser.add_argument(
        "--task-csv",
        default=None,
        help="CSV file with columns category,task_id,task_instruction. If set, overrides --task-config.",
    )
    parser.add_argument(
        "--rewrite-images",
        action="store_true",
        help="For all existing tutorials under OSTutorial/human, rewrite markdown to use local images/* paths (download remote images).",
    )
    parser.add_argument(
        "--output",
        default="inspect_tutorials_out",
        help="Output directory for index.html and images when not using --serve (default: inspect_tutorials_out)",
    )
    parser.add_argument(
        "--project-root",
        default=None,
        help="Project root (default: auto-detect from script location)",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Run a local web server (like monitor) so you can open in browser or SSH port-forward from MacBook",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Host to bind when --serve (default: 0.0.0.0). Use 0.0.0.0 so SSH -L works from another machine.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port when --serve (default: 8082 or INSPECT_TUTORIALS_PORT env)",
    )
    parser.add_argument(
        "--fail-if-port-in-use",
        dest="fail_if_port_in_use",
        action="store_true",
        help="Fail instead of replacing an existing listener on the serve port",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Auto-reload server when Python source files change (dev mode).",
    )
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = args.project_root or _project_root(script_dir)
    os.chdir(project_root)

    examples_base = os.path.join(project_root, "evaluation_examples", "examples")
    tutorial_base = os.path.join(project_root, "OSTutorial", "human")
    tutorial_index = build_tutorial_index(tutorial_base)
    task_config_path = None
    task_csv_path = None
    task_source_display = ""
    if args.task_csv:
        task_csv_path = os.path.join(project_root, args.task_csv)
        if not os.path.isfile(task_csv_path):
            print(f"Error: task csv not found: {task_csv_path}")
            return 1
        task_source_display = args.task_csv
    else:
        task_config_path = os.path.join(project_root, args.task_config)
        if not os.path.isfile(task_config_path):
            print(f"Error: task config not found: {task_config_path}")
            return 1
        task_source_display = args.task_config

    loaded_task_rows = load_task_rows(
        task_config_path=task_config_path,
        task_csv_path=task_csv_path,
        examples_base=examples_base,
    )
    allowed_task_keys = {
        (row["task_type"], row["task_id"])
        for row in loaded_task_rows
        if _is_safe_task_component(row["task_type"])
        and _is_safe_task_component(row["task_id"])
    }
    task_rows = [
        row
        for row in loaded_task_rows
        if (row["task_type"], row["task_id"]) in allowed_task_keys
    ]
    updated_source_count = backfill_source_type_for_existing_tutorials(
        task_rows, tutorial_base
    )
    if updated_source_count:
        print(
            f"Backfilled source_type=human_with_url for {updated_source_count} existing tutorials."
        )

    if args.rewrite_images:
        count, downloaded, failed = rewrite_images_for_existing_tutorials(tutorial_base)
        print(
            f"Rewrote images for {count} tutorials (downloaded={downloaded}, failed={failed}) under {tutorial_base}"
        )
        return 0

    if args.serve:
        try:
            from flask import (
                Flask as _Flask,
                request as _request,
                jsonify as _jsonify,
                send_file as _send_file,
            )
        except ImportError:
            print(
                "Error: Flask is required for --serve. Install with: pip install flask"
            )
            return 1
        host = (
            args.host
            if args.host is not None
            else os.getenv("INSPECT_TUTORIALS_HOST", "0.0.0.0")
        )
        port = (
            args.port
            if args.port is not None
            else int(os.getenv("INSPECT_TUTORIALS_PORT", "8082"))
        )
        if not _ensure_serve_port(port, fail_if_in_use=args.fail_if_port_in_use):
            return 1

        def get_image_prefix_serve(tt: str, tid: str) -> str:
            return f"/tutorial_images/{tt}/{tid}/"

        sections: List[dict] = []
        total = 0
        with_tutorial = 0
        without_tutorial: List[Tuple[str, str, str]] = []
        tutorial_dirs: Dict[Tuple[str, str], str] = {}
        sections_lock = Lock()

        def rebuild_sections_state() -> None:
            nonlocal sections, total, with_tutorial, without_tutorial, tutorial_dirs
            new_sections, new_total, new_with_tutorial, new_without_tutorial = (
                build_sections(
                    task_rows=task_rows,
                    examples_base=examples_base,
                    tutorial_base=tutorial_base,
                    tutorial_index=tutorial_index,
                    get_image_prefix=get_image_prefix_serve,
                    out_images_dir=None,
                )
            )
            new_tutorial_dirs: Dict[Tuple[str, str], str] = {}
            for s in new_sections:
                td = s.get("tutorial_dir")
                if td and _path_is_within(td, tutorial_base):
                    new_tutorial_dirs[(s["task_type"], s["task_id"])] = td

            sections = new_sections
            total = new_total
            with_tutorial = new_with_tutorial
            without_tutorial = new_without_tutorial
            tutorial_dirs = new_tutorial_dirs

        rebuild_sections_state()

        # Cache index HTML to avoid full rebuild on every request (e.g. opening #task/... or refresh).
        _index_cache: List = []  # [timestamp, html_page]
        _INDEX_CACHE_TTL = 30  # seconds

        app = _Flask(__name__)

        @app.route("/")
        def index():
            now = time.time()
            with sections_lock:
                if _index_cache and (now - _index_cache[0]) < _INDEX_CACHE_TTL:
                    return _index_cache[1]
                rebuild_sections_state()
                html_page = render_index_html(
                    sections,
                    total,
                    with_tutorial,
                    len(without_tutorial),
                    task_source_display,
                )
                _index_cache[:] = [now, html_page]
            return html_page

        @app.route("/tutorial_images/<task_type>/<task_id>/<path:filename>")
        def serve_tutorial_image(task_type: str, task_id: str, filename: str):
            if not _is_allowed_task_key(task_type, task_id, allowed_task_keys):
                return "Not found", 404
            key = (task_type, task_id)
            with sections_lock:
                tutorial_dir = tutorial_dirs.get(key)
            if not tutorial_dir or not _path_is_within(tutorial_dir, tutorial_base):
                return "Not found", 404
            tutorial_dir = os.path.realpath(tutorial_dir)
            allowed_dir = os.path.realpath(os.path.join(tutorial_dir, "images"))
            if not _path_is_within(allowed_dir, tutorial_dir) or not _path_is_within(
                allowed_dir, tutorial_base
            ):
                return "Not found", 404
            img_path = os.path.realpath(os.path.join(allowed_dir, filename))
            if not _path_is_within(img_path, allowed_dir) or not os.path.isfile(
                img_path
            ):
                return "Not found", 404
            return _send_file(img_path, mimetype=None, as_attachment=False)

        @app.route("/api/tutorial/update", methods=["POST"])
        def update_tutorial():
            try:
                if not _is_same_origin_request(_request):
                    return _jsonify({"ok": False, "error": "same-origin required"}), 403
                payload = _request.get_json(silent=True) or {}
                if not isinstance(payload, dict):
                    return _jsonify({"ok": False, "error": "invalid payload"}), 400
                task_type = payload.get("task_type")
                task_id = payload.get("task_id")
                if not isinstance(task_type, str) or not isinstance(task_id, str):
                    return _jsonify(
                        {"ok": False, "error": "task_type and task_id are required"}
                    ), 400
                task_type = task_type.strip()
                task_id = task_id.strip()
                if not _is_allowed_task_key(task_type, task_id, allowed_task_keys):
                    return _jsonify({"ok": False, "error": "task not found"}), 400
                tutorial_markdown = payload.get("tutorial_markdown")
                tutorial_urls = _normalize_tutorial_urls(
                    payload.get("tutorial_urls")
                    if payload.get("tutorial_urls") is not None
                    else payload.get("tutorial_url", "")
                )
                tutorial_source_type = _normalize_source_type(
                    payload.get("tutorial_source_type") or ""
                )
                if tutorial_markdown is None:
                    tutorial_markdown = ""
                if not isinstance(tutorial_markdown, str):
                    tutorial_markdown = str(tutorial_markdown)
                tutorial_markdown = tutorial_markdown.strip()
                if tutorial_source_type not in _SOURCE_TYPE_ALLOWED:
                    tutorial_source_type = "human_with_url"

                task_dir = os.path.realpath(
                    os.path.join(tutorial_base, task_type, task_id)
                )
                if not _path_is_within(task_dir, tutorial_base):
                    return _jsonify({"ok": False, "error": "task not found"}), 400
                images_dir = os.path.join(task_dir, "images")
                if os.path.lexists(images_dir) and not _path_is_within(
                    images_dir, task_dir
                ):
                    return _jsonify(
                        {"ok": False, "error": "invalid tutorial path"}
                    ), 400
                for name in ("article_markdown.md", "meta.json", "images.json"):
                    if not _path_is_within(os.path.join(task_dir, name), task_dir):
                        return _jsonify(
                            {"ok": False, "error": "invalid tutorial path"}
                        ), 400
                os.makedirs(task_dir, exist_ok=True)
                # Ensure newly created tutorials can serve /tutorial_images immediately.
                with sections_lock:
                    tutorial_dirs[(task_type, task_id)] = task_dir
                md_path = os.path.join(task_dir, "article_markdown.md")
                saved_markdown, image_stats = _download_images_and_rewrite_markdown(
                    tutorial_markdown, task_dir, download_remote_images=False
                )
                with open(md_path, "w", encoding="utf-8") as f:
                    f.write(saved_markdown)

                meta_path = os.path.join(task_dir, "meta.json")
                meta = {}
                if os.path.isfile(meta_path):
                    try:
                        with open(meta_path, "r", encoding="utf-8") as f:
                            meta = json.load(f) or {}
                    except Exception:
                        meta = {}
                meta["id"] = task_id
                meta["category"] = task_type
                _set_tutorial_urls_in_meta(meta, tutorial_urls)
                meta["source_type"] = tutorial_source_type
                if "fetched_at_unix" not in meta:
                    meta["fetched_at_unix"] = int(time.time())
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump(meta, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                images_json_path = os.path.join(task_dir, "images.json")
                existing_images = {}
                if os.path.isfile(images_json_path):
                    try:
                        with open(images_json_path, "r", encoding="utf-8") as f:
                            existing_images = json.load(f) or {}
                    except Exception:
                        existing_images = {}
                existing_downloaded = existing_images.get("downloaded") or []
                existing_failed = existing_images.get("failed") or []
                existing_keys = {
                    (d.get("url"), d.get("path"))
                    for d in existing_downloaded
                    if isinstance(d, dict)
                }
                merged_downloaded = list(existing_downloaded)
                for item in image_stats.get("downloaded", []):
                    key = (item.get("url"), item.get("path"))
                    if key not in existing_keys:
                        merged_downloaded.append(item)
                        existing_keys.add(key)
                merged_failed = sorted(
                    set(existing_failed) | set(image_stats.get("failed", []))
                )
                with open(images_json_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "downloaded": merged_downloaded,
                            "failed": merged_failed,
                            "extracted_count": image_stats.get("extracted_count", 0),
                        },
                        f,
                        ensure_ascii=False,
                        indent=2,
                    )
                    f.write("\n")
                image_prefix = f"/tutorial_images/{task_type}/{task_id}/"
                tutorial_html = markdown_to_html(saved_markdown, image_prefix)
                _index_cache.clear()
                return _jsonify(
                    {
                        "ok": True,
                        "saved_markdown": saved_markdown,
                        "saved_tutorial_urls": tutorial_urls,
                        "saved_source_type": tutorial_source_type,
                        "tutorial_html": tutorial_html,
                        "downloaded_count": image_stats.get("downloaded_count", 0),
                        "failed_count": image_stats.get("failed_count", 0),
                    }
                )
            except Exception:
                return _jsonify(
                    {"ok": False, "error": "could not update tutorial"}
                ), 500

        @app.route("/api/tutorial/task", methods=["GET"])
        def get_task_tutorial():
            try:
                task_type = (_request.args.get("task_type") or "").strip()
                task_id = (_request.args.get("task_id") or "").strip()
                if not _is_allowed_task_key(task_type, task_id, allowed_task_keys):
                    return _jsonify({"ok": False, "error": "task not found"}), 404

                task_info = get_task_info(examples_base, task_type, task_id)
                instruction = (
                    (task_info.get("instruction") if task_info else "")
                    or "No instruction"
                ).strip()
                start_state_html = build_start_state_html(task_info)
                is_infeasible = is_task_infeasible(task_info)

                md_path = resolve_tutorial_markdown_path(
                    tutorial_base=tutorial_base,
                    tutorial_index=tutorial_index,
                    task_type=task_type,
                    task_id=task_id,
                    instruction=instruction,
                )

                tutorial_markdown = ""
                tutorial_urls: List[str] = []
                tutorial_source_type = "human_with_url"
                if md_path:
                    tutorial_data = load_tutorial_content(md_path)
                    tutorial_dir = tutorial_data["tutorial_dir"]
                    if tutorial_dir and _path_is_within(tutorial_dir, tutorial_base):
                        with sections_lock:
                            tutorial_dirs[(task_type, task_id)] = os.path.realpath(
                                tutorial_dir
                            )
                        tutorial_markdown = tutorial_data["tutorial_markdown"]
                        tutorial_urls = tutorial_data["tutorial_urls"]
                        tutorial_source_type = tutorial_data["tutorial_source_type"]
                        image_prefix = f"/tutorial_images/{task_type}/{task_id}/"
                        tutorial_html = markdown_to_html(
                            tutorial_markdown, image_prefix
                        )
                    else:
                        tutorial_html = ""
                else:
                    tutorial_html = ""

                return _jsonify(
                    {
                        "ok": True,
                        "task_type": task_type,
                        "task_id": task_id,
                        "tutorial_markdown": tutorial_markdown,
                        "tutorial_url": tutorial_urls[0] if tutorial_urls else "",
                        "tutorial_urls": tutorial_urls,
                        "tutorial_source_type": tutorial_source_type,
                        "tutorial_html": tutorial_html,
                        "start_state_html": start_state_html,
                        "is_infeasible": is_infeasible,
                    }
                )
            except Exception:
                return _jsonify({"ok": False, "error": "could not load tutorial"}), 500

        print(f"Inspect tutorials server: http://{host}:{port}/")
        print(
            f"From MacBook: ssh -L {port}:localhost:{port} <user>@<cluster> then open http://localhost:{port}"
        )
        app.run(
            host=host,
            port=port,
            debug=bool(args.reload),
            use_reloader=bool(args.reload),
            threaded=True,
        )
        return 0

    # Static report: copy images and write index.html
    out_dir = os.path.join(project_root, args.output)
    images_out = os.path.join(out_dir, "images")

    def get_image_prefix_static(tt: str, tid: str) -> str:
        return f"images/{tt}/{tid}/"

    sections, total, with_tutorial, without_tutorial = build_sections(
        task_rows=task_rows,
        examples_base=examples_base,
        tutorial_base=tutorial_base,
        tutorial_index=tutorial_index,
        get_image_prefix=get_image_prefix_static,
        out_images_dir=images_out,
    )

    os.makedirs(out_dir, exist_ok=True)
    html_page = render_index_html(
        sections, total, with_tutorial, len(without_tutorial), task_source_display
    )
    index_path = os.path.join(out_dir, "index.html")
    with open(index_path, "w", encoding="utf-8") as f:
        f.write(html_page)

    print(f"Total tasks: {total}")
    print(f"With tutorial: {with_tutorial}")
    print(f"Without tutorial: {len(without_tutorial)}")
    print(f"Report written to: {index_path}")
    print(f"Open in browser: file://{os.path.abspath(index_path)}")
    if without_tutorial:
        print("\nTasks without tutorial:")
        for task_type, task_id, instr in without_tutorial[:10]:
            print(f"  {task_type} {task_id}: {instr[:60]}...")
        if len(without_tutorial) > 10:
            print(f"  ... and {len(without_tutorial) - 10} more")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
