#!/usr/bin/env python3
from __future__ import annotations

"""Generate an annotated MP4 replay from a task's recording.mp4 + traj.jsonl.

Slices the recording into time segments (setup + each agent step), deduplicates
frames within each segment, and burns in the action text as an overlay.
If recording.mp4 is unavailable, falls back to an annotated slideshow from
the step screenshots referenced by traj.jsonl.

Segments:
  - Setup:  recording start → step 1 timestamp (unique frames labeled "Setup")
  - Step N: step N timestamp → step N+1 timestamp (unique frames labeled with action)

Usage:
    python scripts/python/generate_replay.py <task_result_dir> [--output replay.mp4] [--duration 2]

Example:
    python scripts/python/generate_replay.py results/pyautogui/screenshot/.../task_id/
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

THUMB_SIZE = (192, 108)  # small thumbnails for fast comparison


def img_to_thumb(img: Image.Image) -> np.ndarray:
    """Convert image to small numpy array for fast comparison."""
    return np.array(img.resize(THUMB_SIZE, Image.BILINEAR), dtype=np.float32)


def _get_video_duration(video_path: Path) -> float:
    """Get video duration in seconds using ffprobe (fast) or OpenCV fallback."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            out = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            return float(out.stdout.strip())
        except Exception:
            pass
    cap = cv2.VideoCapture(str(video_path))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    cap.release()
    return n / fps if n > 0 else 0


def extract_timed_frames(
    video_path: Path, fps: float = 1.0
) -> list[tuple[float, Image.Image]]:
    """Extract frames from video at given fps via OpenCV.

    When the video lives on a network filesystem (NFS), copies it to a local
    tmpfile first so that OpenCV seeking hits local disk instead of NFS random
    I/O — typically 5-10x faster.
    """
    import tempfile

    # Copy to local /tmp if on NFS (heuristic: path starts with /nfs or stat shows nfs)
    local_path = str(video_path)
    tmp_copy = None
    try:
        if str(video_path).startswith("/nfs"):
            fd, tmp_copy = tempfile.mkstemp(suffix=".mp4", prefix="replay_src_")
            os.close(fd)
            shutil.copy2(str(video_path), tmp_copy)
            local_path = tmp_copy

        return _extract_timed_frames_opencv(Path(local_path), fps)
    finally:
        if tmp_copy and os.path.exists(tmp_copy):
            try:
                os.remove(tmp_copy)
            except OSError:
                pass


def _extract_timed_frames_opencv(
    video_path: Path, fps: float
) -> list[tuple[float, Image.Image]]:
    """Extract frames via OpenCV using grab/retrieve.

    grab() advances without full decode; retrieve() only decodes frames we keep.
    This is ~2-3x faster than read() on every frame when fps << video_fps.
    """
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        print(f"Error: cannot open {video_path}", file=sys.stderr)
        sys.exit(1)

    video_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    # How many native frames to skip between captures
    frame_step = max(1, int(round(video_fps / fps)))

    frames = []
    frame_idx = 0
    while cap.grab():
        if frame_idx % frame_step == 0:
            ret, bgr = cap.retrieve()
            if ret:
                t = frame_idx / video_fps
                rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                frames.append((t, Image.fromarray(rgb)))
        frame_idx += 1

    cap.release()
    return frames


def deduplicate_frames(
    frames: list[tuple[float, Image.Image]], threshold: float = 8.0
) -> list[tuple[float, Image.Image]]:
    """Keep frames that differ significantly from the previous kept frame."""
    if not frames:
        return []

    kept = [frames[0]]
    prev_thumb = img_to_thumb(frames[0][1])

    for ts, frame in frames[1:]:
        thumb = img_to_thumb(frame)
        diff = np.mean(np.abs(thumb - prev_thumb))
        if diff > threshold:
            kept.append((ts, frame))
            prev_thumb = thumb

    return kept


def load_steps(traj_path: Path) -> list[dict]:
    """Load step metadata from traj.jsonl."""
    steps = []
    with open(traj_path) as f:
        for line in f:
            entry = json.loads(line)
            if "step_num" not in entry:
                continue
            steps.append({
                "step_num": entry["step_num"],
                "action_timestamp": entry.get("action_timestamp", ""),
                "response": entry.get(
                    "response", entry.get("action", entry.get("Error", ""))
                ),
                "action": entry.get("action", ""),
                "setup_time_s": entry.get("setup_time_s", 0),
                "screenshot_file": entry.get("screenshot_file", ""),
            })
    return steps


def build_screenshot_only_frames(
    task_dir: Path, steps: list[dict]
) -> list[tuple[str, str, str, Image.Image]]:
    """Build replay frames from step screenshots when raw recording is absent."""
    output_frames = []
    for step in steps:
        screenshot_file = step.get("screenshot_file", "")
        if not screenshot_file:
            continue
        screenshot_path = task_dir / screenshot_file
        if not screenshot_path.exists():
            print(f"  Warning: screenshot not found: {screenshot_file}")
            continue
        try:
            with Image.open(screenshot_path) as step_img_src:
                step_img = step_img_src.convert("RGB").copy()
            output_frames.append(
                (
                    f"Step {step['step_num']}",
                    step.get("response", ""),
                    step.get("action", ""),
                    step_img,
                )
            )
        except Exception as e:
            print(f"  Warning: could not load {screenshot_file}: {e}")
    return output_frames


def parse_timestamp(ts_str: str) -> datetime:
    """Parse action_timestamp like '20260318@101024' into datetime."""
    if not ts_str:
        raise ValueError("action_timestamp is empty — step may be missing timestamp data")
    return datetime.strptime(ts_str, "%Y%m%d@%H%M%S")


def compute_step_offsets(steps: list[dict]) -> list[float]:
    """Compute recording time offset (seconds) for each step.

    Step 1 offset = setup_time_s (time from recording start to first action).
    Subsequent steps are computed relative to step 1's timestamp.
    Steps with empty action_timestamp get offset 0.0.
    """
    if not steps:
        return []

    # Find first step with a valid timestamp
    step1_ts = None
    step1_offset = 0
    for step in steps:
        if step.get("action_timestamp"):
            step1_offset = step.get("setup_time_s", 0) or 0
            step1_ts = parse_timestamp(step["action_timestamp"])
            break

    if step1_ts is None:
        # No steps have timestamps — return uniform zero offsets
        return [0.0] * len(steps)

    offsets = []
    for step in steps:
        ts_str = step.get("action_timestamp", "")
        if not ts_str:
            offsets.append(0.0)
            continue
        ts = parse_timestamp(ts_str)
        delta = (ts - step1_ts).total_seconds()
        offsets.append(step1_offset + delta)

    return offsets


def _extract_agent_action(response: str) -> str | None:
    """Extract the agent.xxx(...) call from the policy response."""
    m = re.search(
        r"(agent\.\w+\(.*?\))\s*(?:```|$)",
        response,
        re.DOTALL,
    )
    if m:
        call = m.group(1)
        call = " ".join(call.split())
        return call
    return None


def wrap_action_text(response: str, max_chars: int = 120) -> str:
    """Extract agent action from policy response and wrap for display."""
    text = _extract_agent_action(response) or response.strip()
    if len(text) > max_chars * 3:
        text = text[: max_chars * 3] + "..."
    return "\n".join(textwrap.wrap(text, width=max_chars))


def _extract_click_coords(action: str, img_w: int, img_h: int) -> list[tuple[int, int]]:
    """Extract (x, y) click/moveTo coordinates from pyautogui action code.
    Scales from 1920x1080 source to actual image dimensions."""
    coords = []
    for m in re.finditer(r"pyautogui\.(?:click|moveTo|dragTo)\((\d+),\s*(\d+)", action):
        x, y = int(m.group(1)), int(m.group(2))
        x = int(x * img_w / 1920)
        y = int(y * img_h / 1080)
        coords.append((x, y))
    return coords


def _get_font(w: int) -> ImageFont.FreeTypeFont:
    """Get a bold font scaled to image width."""
    font_size = max(20, w // 60)
    try:
        return ImageFont.truetype("/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf", font_size)
    except (OSError, IOError):
        try:
            return ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", font_size
            )
        except (OSError, IOError):
            return ImageFont.load_default()


def _wrap_text(text: str, font, usable_w: int, draw: ImageDraw.Draw) -> str:
    """Wrap text to fit within usable_w pixels, measuring with the given font."""
    wrapped_lines = []
    for paragraph in text.split("\n"):
        words = paragraph.split()
        if not words:
            wrapped_lines.append("")
            continue
        current_line = words[0]
        for word in words[1:]:
            test = current_line + " " + word
            bbox = draw.textbbox((0, 0), test, font=font)
            if bbox[2] - bbox[0] <= usable_w:
                current_line = test
            else:
                wrapped_lines.append(current_line)
                current_line = word
        wrapped_lines.append(current_line)
    return "\n".join(wrapped_lines)


def measure_bar_height(
    img_w: int, step_label: str, response: str,
) -> int:
    """Compute the bar height needed for this label+response at given image width."""
    font = _get_font(img_w)
    padding = 20
    usable_w = img_w - padding * 2

    raw_text = _extract_agent_action(response) or response.strip()
    if len(raw_text) > 500:
        raw_text = raw_text[:500] + "..."
    full_text = f"{step_label}:  {raw_text}"

    dummy_img = Image.new("RGB", (img_w, 100))
    draw = ImageDraw.Draw(dummy_img)
    label = _wrap_text(full_text, font, usable_w, draw)
    bbox = draw.multiline_textbbox((0, 0), label, font=font)
    text_h = bbox[3] - bbox[1]
    dummy_img.close()
    return text_h + padding * 2


def annotate_frame(
    img: Image.Image, step_label: str, response: str,
    action: str = "", fixed_bar_height: int = 0,
) -> Image.Image:
    """Add a fixed-height dark bar at the top with action text (wrapped to fit),
    and draw a red crosshair at click coordinates on the screenshot."""
    w, h = img.size

    # Draw click marker on the screenshot
    draw_on_img = ImageDraw.Draw(img)
    coords = _extract_click_coords(action, w, h)
    for cx, cy in coords:
        r = 12
        draw_on_img.ellipse(
            [cx - r, cy - r, cx + r, cy + r],
            outline=(255, 50, 50), width=3,
        )
        line_len = 20
        draw_on_img.line([cx - line_len, cy, cx + line_len, cy], fill=(255, 50, 50), width=2)
        draw_on_img.line([cx, cy - line_len, cx, cy + line_len], fill=(255, 50, 50), width=2)

    font = _get_font(w)
    padding = 20
    usable_w = w - padding * 2

    raw_text = _extract_agent_action(response) or response.strip()
    if len(raw_text) > 500:
        raw_text = raw_text[:500] + "..."
    full_text = f"{step_label}:  {raw_text}"
    label = _wrap_text(full_text, font, usable_w, draw_on_img)

    bar_h = fixed_bar_height if fixed_bar_height > 0 else measure_bar_height(w, step_label, response)

    new_img = Image.new("RGB", (w, h + bar_h), (30, 30, 30))
    new_img.paste(img, (0, bar_h))

    draw = ImageDraw.Draw(new_img)
    draw.multiline_text(
        (padding, padding), label,
        fill=(255, 255, 255), font=font,
    )

    return new_img


def _encode_h264_with_ffmpeg(input_path: str, output_path: str, fps: float) -> bool:
    """Transcode to browser-friendly H.264 MP4. Returns True on success.

    Tries libx264 first, falls back to libopenh264 if unavailable.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False

    for encoder in ("libx264", "libopenh264"):
        cmd = [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            input_path,
            "-an",
            "-r",
            f"{fps:.6f}",
            "-c:v",
            encoder,
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            output_path,
        ]
        try:
            subprocess.run(cmd, check=True)
            if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                return True
        except (OSError, subprocess.CalledProcessError):
            continue
    return False


def encode_annotated_video(
    output_frames: list[tuple[str, str, str, Image.Image]],
    segments: list[dict],
    output_path: str,
    duration: float,
) -> None:
    """Annotate frames and encode them into a browser-playable MP4."""
    print("Annotating and encoding...")
    temp_output_path = str(Path(output_path).with_suffix(".raw.mp4"))

    target_w, target_h = output_frames[0][3].size
    max_bar_h = 0
    for seg in segments:
        bh = measure_bar_height(target_w, seg["step_label"], seg["response"])
        if bh > max_bar_h:
            max_bar_h = bh

    out_w = target_w
    out_h = target_h + max_bar_h
    # Ensure even dimensions for h264
    out_w -= out_w % 2
    out_h -= out_h % 2

    output_fps = 1.0 / duration
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(temp_output_path, fourcc, output_fps, (out_w, out_h))

    for step_label, response, action, frame in output_frames:
        frame_for_encode = frame
        if frame_for_encode.size != (target_w, target_h):
            frame_for_encode = frame_for_encode.resize(
                (target_w, target_h), Image.LANCZOS
            )
        annotated = annotate_frame(
            frame_for_encode,
            step_label,
            response,
            action,
            fixed_bar_height=max_bar_h,
        )
        annotated = annotated.resize((out_w, out_h), Image.LANCZOS)
        bgr = cv2.cvtColor(np.array(annotated), cv2.COLOR_RGB2BGR)
        writer.write(bgr)
        if frame_for_encode is not frame:
            frame_for_encode.close()
        frame.close()
        annotated.close()

    writer.release()

    if _encode_h264_with_ffmpeg(temp_output_path, output_path, output_fps):
        try:
            os.remove(temp_output_path)
        except OSError:
            pass
    else:
        os.replace(temp_output_path, output_path)


def main():
    parser = argparse.ArgumentParser(description="Generate annotated MP4 replay from recording")
    parser.add_argument("task_dir", help="Path to task result directory")
    parser.add_argument(
        "--output", "-o", default=None,
        help="Output file (default: <task_dir>/replay.mp4)",
    )
    parser.add_argument(
        "--duration", "-d", type=float, default=3.0,
        help="Seconds per unique frame (default: 3)",
    )
    parser.add_argument(
        "--extract-fps", type=float, default=1.0,
        help="FPS to extract from recording (default: 1). Lower = faster, fewer frames.",
    )
    parser.add_argument(
        "--diff-threshold", type=float, default=8.0,
        help="Mean pixel diff threshold for deduplication (default: 8.0). Higher = fewer frames.",
    )
    args = parser.parse_args()

    task_dir = Path(args.task_dir)
    recording_path = task_dir / "recording.mp4"
    traj_path = task_dir / "traj.jsonl"

    if not traj_path.exists():
        print(f"Error: {traj_path} not found", file=sys.stderr)
        sys.exit(1)
    output_path = args.output or str(task_dir / "replay.mp4")

    # 1. Load steps
    print("Loading steps...")
    steps = load_steps(traj_path)
    if not steps:
        print("Error: No steps found in traj.jsonl", file=sys.stderr)
        sys.exit(1)
    print(f"  {len(steps)} steps loaded")

    if recording_path.exists():
        offsets = compute_step_offsets(steps)
        for step, offset in zip(steps, offsets):
            print(f"  Step {step['step_num']}: t={offset:.1f}s")

        # 2. Extract all frames with timestamps
        print(f"Extracting frames from recording at {args.extract_fps} fps...")
        all_frames = extract_timed_frames(recording_path, fps=args.extract_fps)
        recording_duration = _get_video_duration(recording_path) or (
            all_frames[-1][0] if all_frames else 0
        )
        print(f"  {len(all_frames)} frames extracted ({recording_duration:.1f}s)")

        # 3. Build segments: setup + each step
        # Segment boundaries: [0, step1_offset, step2_offset, ..., recording_end]
        boundaries = [0.0] + offsets + [recording_duration + 1]

        segments = [
            {
                "step_label": "Setup",
                "response": "",
                "action": "",
                "start": boundaries[0],
                "end": boundaries[1],
            }
        ]
        for i, step in enumerate(steps):
            segments.append(
                {
                    "step_label": f"Step {step['step_num']}",
                    "response": step["response"],
                    "action": step["action"],
                    "start": boundaries[i + 1],
                    "end": boundaries[i + 2],
                }
            )

        # 4. For each segment, collect frames in time range, deduplicate,
        #    and inject step screenshot PNGs to capture transient UI states.
        print(f"Deduplicating within segments (threshold={args.diff_threshold})...")
        output_frames = []  # list of (step_label, response, action, image)

        for seg_idx, seg in enumerate(segments):
            seg_frames = [
                (ts, img)
                for ts, img in all_frames
                if seg["start"] <= ts < seg["end"]
            ]

            unique = (
                deduplicate_frames(seg_frames, threshold=args.diff_threshold)
                if seg_frames
                else []
            )

            # Inject the step screenshot PNG as the first frame of this segment.
            # These capture the exact screen the agent observed (including transient
            # UI states like context menus that may vanish between 1fps samples).
            step_idx = seg_idx - 1  # segments[0] is Setup, steps start at segments[1]
            if step_idx >= 0 and step_idx < len(steps):
                screenshot_file = steps[step_idx].get("screenshot_file", "")
                if screenshot_file:
                    screenshot_path = task_dir / screenshot_file
                    if screenshot_path.exists():
                        try:
                            with Image.open(screenshot_path) as step_img_src:
                                step_img = step_img_src.convert("RGB").copy()
                            output_frames.append(
                                (
                                    seg["step_label"],
                                    seg["response"],
                                    seg["action"],
                                    step_img,
                                )
                            )
                        except Exception as e:
                            print(f"  Warning: could not load {screenshot_file}: {e}")

            count_before = len(seg_frames)
            count_after = len(unique)
            has_screenshot = (
                step_idx >= 0
                and step_idx < len(steps)
                and steps[step_idx].get("screenshot_file", "")
            )
            extra = " +screenshot" if has_screenshot else ""
            print(
                f"  {seg['step_label']:20s}  {count_before} -> {count_after} frames  "
                f"({seg['start']:.0f}s-{seg['end']:.0f}s){extra}"
            )

            for ts, img in unique:
                # Copy here so output_frames owns an independent image object.
                # The same extracted source frame can legitimately appear in multiple
                # segments when timestamps collapse or overlap, and those segment-local
                # copies must not share PIL backing state.
                output_frames.append(
                    (seg["step_label"], seg["response"], seg["action"], img.copy())
                )

        # Free remaining frames not in output
        output_imgs = {id(img) for _, _, _, img in output_frames}
        for ts, img in all_frames:
            if id(img) not in output_imgs:
                img.close()
    else:
        print(f"Recording missing: {recording_path}")
        print("Building replay from step screenshots...")
        segments = [
            {
                "step_label": f"Step {step['step_num']}",
                "response": step["response"],
                "action": step["action"],
            }
            for step in steps
        ]
        output_frames = build_screenshot_only_frames(task_dir, steps)

    print(f"  Total: {len(output_frames)} frames")
    if not output_frames:
        print("Error: no replay frames generated", file=sys.stderr)
        sys.exit(1)

    # 5. Annotate and encode
    encode_annotated_video(output_frames, segments, output_path, args.duration)

    size_mb = os.path.getsize(output_path) / (1024 * 1024)
    print(
        f"Done: {output_path} ({size_mb:.1f} MB, "
        f"{len(output_frames)} frames, {args.duration}s each)"
    )


if __name__ == "__main__":
    main()
