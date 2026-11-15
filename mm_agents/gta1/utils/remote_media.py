"""Send prompt screenshots to a remote vLLM server as file:// URLs.

Ported from vmhost (agents/agents/qwen35vl.py). For a vLLM server behind a slow
link, set ``POLICY_REMOTE_MEDIA`` (policy) or ``GTA1_REMOTE_MEDIA`` (grounding)
to ``host:/absolute/dir``, a directory the server reads through
``--allowed-local-media-path``. Each data-URL image is copied there once over
SSH, named by its content hash, and requests refer to it by ``file://`` URL.
The policy then uploads one new screenshot per step instead of resending the
whole screenshot history. PNG screenshots go as lossless WebP: the same pixels
in 15-30% fewer bytes, for ~250 ms of CPU per new screenshot.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import logging
import os
import re
import shlex
import subprocess
import threading
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger("desktopenv.agent")
# vLLM's errors for a file:// URL it cannot read (outside the allowed dir, missing).
_MEDIA_ERROR_RE = re.compile(r"allowed-local-media-path|No such file", re.IGNORECASE)
_SSH_CONNECTIONS = max(1, int(os.environ.get("REMOTE_MEDIA_SSH_CONNECTIONS", "8")))

_UPLOADED: Dict[str, set] = {}


def _to_webp(data: bytes) -> Optional[bytes]:
    """Lossless WebP of an image (identical pixels, fewer bytes), else None."""
    try:
        from PIL import Image

        image = Image.open(io.BytesIO(data))
        # Other modes (16-bit, palette, tRNS transparency) would not round-trip
        # exactly, so they keep the PNG. Screenshots are plain RGB.
        if image.mode not in ("RGB", "RGBA") or "transparency" in image.info:
            return None
        out = io.BytesIO()
        image.save(out, "WEBP", lossless=True, exact=True)
        return out.getvalue()
    except Exception:
        return None


class RemoteMedia:
    def __init__(self, target: str):
        host, _, remote_dir = target.partition(":")
        if not host or not remote_dir.startswith("/"):
            raise ValueError(f"remote media must be host:/absolute/dir, got {target!r}")
        self.host = host
        self.remote_dir = remote_dir.rstrip("/")
        self.enabled = True
        # Remote paths already copied; shared by instances with the same target
        # (policy and judge), so a screenshot goes up once per process.
        self._uploaded: set = _UPLOADED.setdefault(target, set())
        self._lock = threading.Lock()
        self._path_locks: Dict[str, threading.Lock] = {}

    def _upload(self, data: bytes, remote_path: str) -> bool:
        # One upload per path: threads sending the same screenshot wait for it.
        with self._lock:
            path_lock = self._path_locks.setdefault(remote_path, threading.Lock())
        with path_lock:
            return self._upload_once(data, remote_path)

    def _upload_once(self, data: bytes, remote_path: str) -> bool:
        if remote_path in self._uploaded:
            return True
        # Write to a temp name and rename, so vLLM never reads a half-written
        # file that another worker is uploading under the same content hash.
        tmp = shlex.quote(f"{remote_path}.{uuid.uuid4().hex}.tmp")
        command = (
            f"mkdir -p {shlex.quote(self.remote_dir)} && cat > {tmp} "
            f"&& mv {tmp} {shlex.quote(remote_path)}"
        )
        try:
            # The ControlPersist master keeps inherited pipes open, so
            # stdout/stderr go to DEVNULL, not PIPE, or run() would hang.
            # Worker processes share REMOTE_MEDIA_SSH_CONNECTIONS masters (by
            # pid): one connection caps every upload at one TCP window over the
            # long link, and one per worker trips the login node's sshd limit
            # on concurrent handshakes (Connection reset by peer).
            subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                 "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
                 "-o", "ControlMaster=auto", "-o", f"ControlPath=~/.ssh/cm-%C-ragpj{os.getpid() % _SSH_CONNECTIONS}",
                 "-o", "ControlPersist=10m", self.host, command],
                input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                check=True, timeout=30,
            )
        except Exception as exc:
            logger.warning("Remote media upload to %s failed, sending a data URL: %r", self.host, exc)
            return False
        self._uploaded.add(remote_path)
        return True

    def _file_url(self, url: str) -> str:
        head, sep, b64 = url.partition(";base64,")
        if not sep or not head.startswith("data:image/"):
            return url
        ext = head[len("data:image/"):] or "png"
        stem = f"{self.remote_dir}/{hashlib.sha1(b64.encode()).hexdigest()}"
        if ext == "png":
            # Checked first so a history screenshot is not re-encoded every step.
            if f"{stem}.webp" in self._uploaded:
                return f"file://{stem}.webp"
            webp = _to_webp(base64.b64decode(b64))
            if webp is not None:
                if self._upload(webp, f"{stem}.webp"):
                    return f"file://{stem}.webp"
                # The data URL crosses the same slow link, so it goes as WebP too.
                return "data:image/webp;base64," + base64.b64encode(webp).decode()
        remote_path = f"{stem}.{ext}"
        if not self._upload(base64.b64decode(b64), remote_path):
            return url
        return f"file://{remote_path}"

    def rewrite(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Return messages with data-URL images swapped for uploaded file:// URLs."""
        if not self.enabled:
            return messages
        messages = copy.deepcopy(messages)
        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                image_url = part.get("image_url") if isinstance(part, dict) else None
                if isinstance(image_url, dict) and isinstance(image_url.get("url"), str):
                    image_url["url"] = self._file_url(image_url["url"])
        return messages


_instances: Dict[str, Optional[RemoteMedia]] = {}
_instances_lock = threading.Lock()


def remote_media_for(env_var: str) -> Optional[RemoteMedia]:
    """Process-wide RemoteMedia for the target in ``env_var``, or None when unset."""
    with _instances_lock:
        if env_var not in _instances:
            target = os.environ.get(env_var, "").strip()
            if not target and env_var == "JUDGE_REMOTE_MEDIA":
                # The judge runs in the policy's job and reads the same dir; its
                # own instance keeps a judge-side fallback from disabling the policy's.
                target = os.environ.get("POLICY_REMOTE_MEDIA", "").strip()
            _instances[env_var] = RemoteMedia(target) if target else None
        return _instances[env_var]


def create_with_remote_media(client: Any, media: Optional[RemoteMedia] = None, **kwargs: Any) -> Any:
    """chat.completions.create, with screenshots as uploaded file:// URLs.

    ``media`` defaults to the ``JUDGE_REMOTE_MEDIA`` target (else the
    ``POLICY_REMOTE_MEDIA`` one); without one it is a plain call.
    """
    import openai

    from mm_agents.gta1.components.vllm_context_restart import parse_context_length_error

    if media is None:
        media = remote_media_for("JUDGE_REMOTE_MEDIA")
    if media is None or not media.enabled:
        return client.chat.completions.create(**kwargs)
    try:
        return client.chat.completions.create(
            **{**kwargs, "messages": media.rewrite(kwargs["messages"])}
        )
    except openai.APIStatusError as exc:
        # vLLM answers 400 for a file outside --allowed-local-media-path and
        # 500 for a missing file or flag. A context overflow is also a 400,
        # but data URLs cannot fix it.
        if exc.status_code < 500 and exc.status_code != 400:
            raise
        if parse_context_length_error(str(exc)) is not None:
            raise
        response = client.chat.completions.create(**kwargs)
        # Only a file the server cannot read disables uploads; an overload
        # 5xx that the data-URL retry happened to survive must not.
        if not _MEDIA_ERROR_RE.search(str(exc)):
            return response
        media.enabled = False
        logger.warning(
            "Request with file:// screenshots failed but data URLs worked; "
            "remote media uploads to %s disabled: %s",
            media.host,
            exc,
        )
        return response


if __name__ == "__main__":
    # Self-check: rewrite swaps only data-URL images and leaves the input untouched.
    rm = RemoteMedia("host:/media/")
    rm._upload_once = lambda data, path: data == b"png-bytes"  # type: ignore[method-assign]
    good = "data:image/png;base64,cG5nLWJ5dGVz"
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "hi"},
        {"type": "image_url", "image_url": {"url": good}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,b3RoZXI="}},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
    ]}, {"role": "system", "content": "plain"}]
    out = rm.rewrite(msgs)
    urls = [p["image_url"]["url"] for p in out[0]["content"][1:]]
    assert urls[0] == f"file:///media/{hashlib.sha1(b'cG5nLWJ5dGVz').hexdigest()}.png", urls
    assert urls[1:] == ["data:image/png;base64,b3RoZXI=", "https://x/y.png"], urls
    assert msgs[0]["content"][1]["image_url"]["url"] == good
    # Fallback: an overload error keeps uploads on, a file error turns them off.
    import httpx
    import openai
    from types import SimpleNamespace

    def _err(code, text):
        resp = httpx.Response(code, request=httpx.Request("POST", "http://x"))
        return openai.APIStatusError(text, response=resp, body=None)

    for text, still_enabled in [("Service Unavailable", True),
                                ("The file path /x must be a subpath of `--allowed-local-media-path /m`.", False)]:
        rm.enabled = True
        sent = []
        def create(**kw):
            sent.append(kw["messages"])
            if len(sent) == 1:
                raise _err(503 if still_enabled else 400, text)
            return "ok"
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        assert create_with_remote_media(client, rm, messages=msgs) == "ok"
        assert sent[1] is msgs and rm.enabled is still_enabled, (text, rm.enabled)
    # A real PNG goes up as lossless WebP; a failed upload sends it as a WebP data URL.
    import numpy as np
    from PIL import Image

    pixels = np.random.default_rng(0).integers(0, 256, (8, 8, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(pixels).save(buf, "PNG")
    png_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    stem = f"/media/{hashlib.sha1(png_url.partition(';base64,')[2].encode()).hexdigest()}"
    for ok in (True, False):
        got = {}
        rm.enabled = True
        rm._upload_once = lambda data, path: got.update({path: data}) or ok  # type: ignore[method-assign]
        url = rm._file_url(png_url)
        assert list(got) == [f"{stem}.webp"], got
        assert np.array_equal(np.asarray(Image.open(io.BytesIO(got[f"{stem}.webp"]))), pixels)
        assert url == (f"file://{stem}.webp" if ok else
                       "data:image/webp;base64," + base64.b64encode(got[f"{stem}.webp"]).decode()), url
    rm.enabled = False
    assert rm.rewrite(msgs) is msgs
    try:
        RemoteMedia("host:relative")
        raise AssertionError("relative dir accepted")
    except ValueError:
        pass
    print("ok")
