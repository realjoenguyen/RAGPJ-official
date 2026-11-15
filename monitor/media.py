"""Video/screenshot/replay serving helpers."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from email.utils import formatdate, parsedate_to_datetime
from typing import Dict, Optional, Union

from flask import Response, request


# Streaming chunk size for video Range responses. Flask/Werkzeug's default
# FileWrapper uses 8 KiB — for ~300 MB recordings that's ~38k yield+send
# iterations, each paying Python + WSGI overhead. 4 MiB drops that to ~75
# iterations while still keeping per-chunk memory bounded.
_VIDEO_STREAM_CHUNK_SIZE = 4 * 1024 * 1024

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_single_range(range_header: str, file_size: int) -> Optional[tuple[int, int]]:
    """Parse a single-range 'bytes=a-b' header. Returns (start, end) or None."""
    m = _RANGE_RE.match(range_header.strip())
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return None
    if not start_s:
        # suffix range: last N bytes
        suffix = int(end_s)
        if suffix <= 0:
            return None
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
    if start > end or start >= file_size:
        return None
    end = min(end, file_size - 1)
    return start, end


def _send_video_with_range(
    file_path: str,
    mimetype: str = "video/mp4",
    *,
    max_age: int = 3600,
    extra_headers: Optional[Dict[str, str]] = None,
):
    """Send video with efficient HTTP Range support for browser playback.

    Streams in 4 MiB chunks (vs Werkzeug's 8 KiB default) — for a 300 MB
    recording that's the difference between ~38k and ~75 read/yield/send
    iterations, each paying Python + WSGI overhead. Handles conditional GET
    (ETag / If-None-Match, If-Modified-Since) so repeat loads return 304.
    """
    try:
        stat = os.stat(file_path)
    except OSError:
        return "File not found", 404

    file_size = stat.st_size
    mtime = stat.st_mtime
    etag = f'W/"{int(mtime)}-{file_size}"'
    last_modified = formatdate(mtime, usegmt=True)

    def _build_cache_headers(status: int) -> Dict[str, str]:
        h = {
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Last-Modified": last_modified,
            "X-Content-Type-Options": "nosniff",
        }
        if max_age == 0:
            h["Cache-Control"] = "private, no-cache, must-revalidate"
        else:
            h["Cache-Control"] = f"public, max-age={max_age}"
        if extra_headers:
            h.update(extra_headers)
        return h

    # Conditional GET — avoid re-streaming unchanged files.
    if_none_match = request.headers.get("If-None-Match")
    if if_none_match and if_none_match == etag:
        return Response(status=304, headers=_build_cache_headers(304))
    if_modified_since = request.headers.get("If-Modified-Since")
    if if_modified_since and not if_none_match:
        try:
            ims = parsedate_to_datetime(if_modified_since).timestamp()
            if int(mtime) <= int(ims):
                return Response(status=304, headers=_build_cache_headers(304))
        except (TypeError, ValueError):
            pass

    range_header = request.headers.get("Range")
    start, end, status = 0, file_size - 1, 200
    if range_header:
        parsed = _parse_single_range(range_header, file_size)
        if parsed is None:
            headers = _build_cache_headers(416)
            headers["Content-Range"] = f"bytes */{file_size}"
            return Response(status=416, headers=headers)
        start, end = parsed
        status = 206

    content_length = end - start + 1

    def _generate():
        with open(file_path, "rb") as f:
            f.seek(start)
            remaining = content_length
            while remaining > 0:
                data = f.read(min(_VIDEO_STREAM_CHUNK_SIZE, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    headers = _build_cache_headers(status)
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    # For HEAD, skip the generator entirely (would open the file) and return
    # only headers — we still have to declare what GET's body length would be.
    if request.method == "HEAD":
        response = Response(status=status, mimetype=mimetype, headers=headers)
        response.headers["Content-Length"] = str(content_length)
        return response

    headers["Content-Length"] = str(content_length)
    response = Response(
        _generate(),
        status=status,
        mimetype=mimetype,
        headers=headers,
        direct_passthrough=True,
    )
    return response


def _replay_file_usable(replay_path: str) -> bool:
    try:
        return os.path.isfile(replay_path) and os.path.getsize(replay_path) > 0
    except OSError:
        return False


_replay_generation_in_progress: set[str] = set()


def _try_generate_task_replay(
    task_dir: str,
    replay_path: str,
    task_type: str,
    task_id: str,
    *,
    blocking: bool = True,
) -> None:
    """Generate annotated replay. If blocking=False, spawn in a background thread."""
    if not blocking:
        if replay_path in _replay_generation_in_progress:
            return
        _replay_generation_in_progress.add(replay_path)

        def _bg():
            try:
                _try_generate_task_replay(
                    task_dir, replay_path, task_type, task_id, blocking=True
                )
            finally:
                _replay_generation_in_progress.discard(replay_path)

        threading.Thread(target=_bg, daemon=True).start()
        return

    script_path = os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "scripts",
            "python",
            "generate_replay.py",
        )
    )
    if not os.path.isfile(script_path):
        return
    try:
        completed = subprocess.run(
            [sys.executable, script_path, task_dir, "--output", replay_path],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if completed.stdout:
            print(f"[task_recording] replay generated for {task_type}/{task_id}")
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or "").strip()
        print(
            f"[task_recording] replay generation failed for {task_type}/{task_id}: {err}"
        )


_REPLAY_PRECACHE_MAX_WORKERS = 8


def _precache_replays_for_run(results_path: str) -> None:
    """Scan results_path for tasks needing replay generation and generate in parallel."""
    if not results_path or not os.path.isdir(results_path):
        return

    missing: list[tuple[str, str, str, str]] = []
    for task_type in os.listdir(results_path):
        type_dir = os.path.join(results_path, task_type)
        if not os.path.isdir(type_dir) or task_type in (
            "args.json",
            "run_metadata.json",
            "instance_ids.txt",
        ):
            continue
        for task_id in os.listdir(type_dir):
            task_dir = os.path.join(type_dir, task_id)
            if not os.path.isdir(task_dir):
                continue
            replay_path = os.path.join(task_dir, "replay.mp4")
            recording_path = os.path.join(task_dir, "recording.mp4")
            traj_path = os.path.join(task_dir, "traj.jsonl")
            if (
                os.path.isfile(recording_path)
                and os.path.isfile(traj_path)
                and not os.path.exists(replay_path)
            ):
                missing.append((task_dir, replay_path, task_type, task_id))

    if not missing:
        print(f"[replay-precache] All replays already exist under {results_path}")
        return

    print(
        f"[replay-precache] Generating {len(missing)} replays ({_REPLAY_PRECACHE_MAX_WORKERS} workers)..."
    )

    from concurrent.futures import ThreadPoolExecutor

    def _gen(item):
        task_dir, replay_path, task_type, task_id = item
        _try_generate_task_replay(
            task_dir, replay_path, task_type, task_id, blocking=True
        )

    def _run():
        with ThreadPoolExecutor(max_workers=_REPLAY_PRECACHE_MAX_WORKERS) as pool:
            pool.map(_gen, missing)
        print(f"[replay-precache] Done — generated {len(missing)} replays.")

    threading.Thread(target=_run, daemon=True, name="replay-precache").start()


_reencode_in_progress: set[str] = set()


def _reencode_replay_if_needed(
    replay_path: str, task_dir: str, task_type: str, task_id: str
) -> None:
    """Re-encode a non-browser-playable replay.mp4 to H.264 in the background."""
    if replay_path in _reencode_in_progress:
        return
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return

    _reencode_in_progress.add(replay_path)

    def _bg():
        try:
            temp_path = replay_path + ".reencode.mp4"
            cmd = [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-i",
                replay_path,
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                temp_path,
            ]
            subprocess.run(cmd, check=True)
            if os.path.exists(temp_path) and os.path.getsize(temp_path) > 0:
                os.replace(temp_path, replay_path)
                print(f"[task_recording] re-encoded replay for {task_type}/{task_id}")
            else:
                print(
                    f"[task_recording] re-encode produced empty file for {task_type}/{task_id}"
                )
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"[task_recording] re-encode failed for {task_type}/{task_id}: {exc}")
            try:
                os.remove(temp_path)
            except OSError:
                pass
        finally:
            _reencode_in_progress.discard(replay_path)

    threading.Thread(target=_bg, daemon=True).start()


# Cache of ffprobe verdicts keyed by (path, mtime_int, size). Lets us answer
# repeat HEAD /replay hits (one per page load) without re-spawning ffprobe,
# which is ~100–500 ms per call. Entries are invalidated automatically when
# the file changes (mtime or size shift).
_BROWSER_PLAYABLE_CACHE: Dict[tuple[str, int, int], bool] = {}
_BROWSER_PLAYABLE_CACHE_LOCK = threading.Lock()
_BROWSER_PLAYABLE_CACHE_MAX = 4096


def _is_browser_playable_mp4(file_path: str) -> bool:
    """Best-effort check for browser-playable MP4 (prefer H.264). Cached by mtime+size."""
    try:
        stat = os.stat(file_path)
    except OSError:
        return False
    if stat.st_size <= 0:
        return False

    cache_key = (file_path, int(stat.st_mtime), stat.st_size)
    with _BROWSER_PLAYABLE_CACHE_LOCK:
        cached = _BROWSER_PLAYABLE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    verdict = _probe_browser_playable_mp4(file_path)

    with _BROWSER_PLAYABLE_CACHE_LOCK:
        if len(_BROWSER_PLAYABLE_CACHE) >= _BROWSER_PLAYABLE_CACHE_MAX:
            # Simple FIFO-ish eviction; Python dicts preserve insertion order.
            for old_key in list(_BROWSER_PLAYABLE_CACHE.keys())[:256]:
                _BROWSER_PLAYABLE_CACHE.pop(old_key, None)
        _BROWSER_PLAYABLE_CACHE[cache_key] = verdict
    return verdict


def _probe_browser_playable_mp4(file_path: str) -> bool:
    """Spawn ffprobe/ffmpeg to decide if `file_path` is H.264 MP4 with nonzero duration."""
    ffprobe_path = shutil.which("ffprobe")
    ffmpeg_path = shutil.which("ffmpeg")

    if ffprobe_path:
        probe_cmd = [
            ffprobe_path,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_entries",
            "stream=codec_name",
            "-show_entries",
            "format=duration",
            file_path,
        ]
        try:
            result = subprocess.run(
                probe_cmd, check=True, capture_output=True, text=True
            )
            probe = json.loads(result.stdout or "{}")
            streams = probe.get("streams") or []
            codec_name = (streams[0].get("codec_name", "") if streams else "").lower()
            duration = float((probe.get("format") or {}).get("duration") or 0.0)
            return codec_name == "h264" and duration > 0.0
        except (
            OSError,
            subprocess.CalledProcessError,
            ValueError,
            json.JSONDecodeError,
            IndexError,
            TypeError,
        ):
            return False

    if ffmpeg_path:
        try:
            result = subprocess.run(
                [ffmpeg_path, "-i", file_path, "-hide_banner"],
                capture_output=True,
                text=True,
            )
            stderr = result.stderr or ""
            m = re.search(r"Video:\s*(\w+)", stderr)
            if m and m.group(1).lower() == "h264":
                dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)", stderr)
                if dur_match:
                    h, mi, s = (
                        int(dur_match.group(1)),
                        int(dur_match.group(2)),
                        int(dur_match.group(3)),
                    )
                    if h + mi + s > 0:
                        return True
            return False
        except (
            OSError,
            subprocess.CalledProcessError,
            ValueError,
            json.JSONDecodeError,
            IndexError,
            TypeError,
        ):
            return False

    return False


def _send_task_run_video(
    task_type: str,
    task_id: str,
    *,
    replay_only: bool,
    video_max_age: int = 3600,
    get_default_config_fn=None,
    get_results_path_fn=None,
) -> Union[Response, tuple]:
    """Serve raw recordings directly and annotated replays only on demand."""
    from flask import request

    default_config = get_default_config_fn()
    action_space = request.args.get("action_space", default_config["action_space"])
    observation_type = request.args.get(
        "observation_type", default_config["observation_type"]
    )
    model_name = request.args.get("model_name", default_config["model_name"])
    run_id = request.args.get("run_id")

    results_path = get_results_path_fn(action_space, observation_type, model_name, run_id)
    task_dir = os.path.join(results_path, task_type, task_id)
    replay_path = os.path.join(task_dir, "replay.mp4")
    recording_path = os.path.join(task_dir, "recording.mp4")
    traj_path = os.path.join(task_dir, "traj.jsonl")

    if not replay_only:
        if os.path.exists(recording_path):
            return _send_video_with_range(
                recording_path,
                max_age=video_max_age,
                extra_headers={"X-OSWorld-Video-Source": "recording"},
            )
        return "Recording does not exist", 404

    generate = request.args.get("generate") == "1"
    regenerate = request.args.get("regenerate") == "1"
    if regenerate and os.path.exists(replay_path):
        try:
            os.remove(replay_path)
        except OSError:
            pass

    if _is_browser_playable_mp4(replay_path):
        return _send_video_with_range(
            replay_path,
            max_age=video_max_age,
            extra_headers={"X-OSWorld-Video-Source": "replay"},
        )

    should_generate = generate or regenerate
    if should_generate and os.path.isfile(traj_path) and not os.path.exists(replay_path):
        _try_generate_task_replay(
            task_dir, replay_path, task_type, task_id, blocking=False
        )

    if _is_browser_playable_mp4(replay_path):
        return _send_video_with_range(
            replay_path,
            max_age=video_max_age,
            extra_headers={"X-OSWorld-Video-Source": "replay"},
        )

    if (
        should_generate
        and _replay_file_usable(replay_path)
        and not _is_browser_playable_mp4(replay_path)
    ):
        _reencode_replay_if_needed(replay_path, task_dir, task_type, task_id)
        if should_generate and os.path.exists(recording_path):
            return _send_video_with_range(
                recording_path,
                max_age=0,
                extra_headers={"X-OSWorld-Video-Source": "recording-pending-replay"},
            )

    if should_generate and os.path.exists(recording_path):
        return _send_video_with_range(
            recording_path,
            max_age=0,
            extra_headers={"X-OSWorld-Video-Source": "recording-pending-replay"},
        )

    return (
        "Annotated replay not available yet. Press Generate replay to create it "
        "(needs traj.jsonl + successful generate_replay.py; check server logs).",
        404,
    )
