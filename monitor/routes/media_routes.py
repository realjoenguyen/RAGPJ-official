"""Media routes: recording, replay, setup_failure_recording, tutorial."""

import html
import os
import re

from flask import (
    Response,
    request,
    send_file,
    url_for,
)

try:
    import markdown as _markdown_lib
except ImportError:
    _markdown_lib = None

from media import (
    _send_video_with_range,
    _send_task_run_video,
)
from model_args import get_default_config
from run_utils import get_results_path
from task_data import (
    get_tutorial_path_for_task,
    get_tutorial_dir_for_task,
)


def register_media_routes(app):
    """Register media route handlers on the app."""

    @app.route("/task/<task_type>/<task_id>/recording")
    def task_recording(task_type, task_id):
        """Get the raw task recording."""
        return _send_task_run_video(
            task_type, task_id, replay_only=False, video_max_age=3600,
            get_default_config_fn=get_default_config,
            get_results_path_fn=get_results_path,
        )

    @app.route("/task/<task_type>/<task_id>/replay")
    def task_replay_video(task_type, task_id):
        """Annotated replay only (never raw recording)."""
        return _send_task_run_video(
            task_type, task_id, replay_only=True, video_max_age=0,
            get_default_config_fn=get_default_config,
            get_results_path_fn=get_results_path,
        )

    @app.route("/task/<task_type>/<task_id>/setup_failure_recording")
    def task_setup_failure_recording(task_type, task_id):
        """Get setup failure recording video."""
        default_config = get_default_config()
        action_space = request.args.get("action_space", default_config["action_space"])
        observation_type = request.args.get(
            "observation_type", default_config["observation_type"]
        )
        model_name = request.args.get("model_name", default_config["model_name"])
        run_id = request.args.get("run_id")

        results_path = get_results_path(action_space, observation_type, model_name, run_id)
        path = os.path.join(results_path, task_type, task_id, "setup_failure_recording.mp4")
        if os.path.exists(path):
            return _send_video_with_range(path)
        return "Setup failure recording does not exist", 404

    @app.route("/task/<task_type>/<task_id>/runtime_log")
    def task_runtime_log(task_type, task_id):
        """Serve the task's runtime.log as plain text."""
        default_config = get_default_config()
        action_space = request.args.get("action_space", default_config["action_space"])
        observation_type = request.args.get(
            "observation_type", default_config["observation_type"]
        )
        model_name = request.args.get("model_name", default_config["model_name"])
        run_id = request.args.get("run_id")

        results_path = get_results_path(action_space, observation_type, model_name, run_id)
        log_path = os.path.join(results_path, task_type, task_id, "runtime.log")
        if not os.path.isfile(log_path):
            return "runtime.log not found", 404
        return send_file(
            log_path,
            mimetype="text/plain; charset=utf-8",
            as_attachment=False,
        )

    @app.route("/task/<task_type>/<task_id>/tutorial/image/<path:filename>")
    def task_tutorial_image(task_type, task_id, filename):
        """Serve an image from the tutorial's images/ folder."""
        tutorial_dir = get_tutorial_dir_for_task(task_type, task_id)
        if not tutorial_dir:
            return "Tutorial not found", 404
        images_dir = os.path.join(tutorial_dir, "images")
        if not os.path.isdir(images_dir):
            return "Images directory not found", 404
        file_path = os.path.normpath(os.path.join(images_dir, filename))
        try:
            real_file = os.path.realpath(file_path)
            real_images = os.path.realpath(images_dir)
            if not real_file.startswith(real_images + os.sep) and real_file != real_images:
                return "Forbidden", 403
        except Exception:
            return "Bad path", 400
        if not os.path.isfile(file_path):
            return "Image not found", 404
        return send_file(file_path, mimetype=None, as_attachment=False)

    @app.route("/task/<task_type>/<task_id>/tutorial")
    def task_tutorial(task_type, task_id):
        """Serve the tutorial as HTML with markdown rendered."""
        md_path = get_tutorial_path_for_task(task_type, task_id)
        if not md_path or not os.path.isfile(md_path):
            return "Tutorial not found for this task", 404
        try:
            md_content = open(md_path, "r", encoding="utf-8", errors="replace").read()
        except OSError:
            return "Could not read tutorial", 500

        image_base = url_for(
            "task_tutorial_image",
            task_type=task_type,
            task_id=task_id,
            filename="",
        ).rstrip("/")

        if _markdown_lib:
            html_body = _markdown_lib.markdown(
                md_content,
                extensions=["extra", "nl2br", "sane_lists"],
            )

            def _rewrite_img(m: re.Match) -> str:
                pre, path = m.group(1), m.group(2)
                return f'<img{pre}src="{image_base}/{html.escape(path)}"'

            html_body = re.sub(
                r'<img([^>]*?)src\s*=\s*["\']images/([^"\']+)["\']',
                _rewrite_img,
                html_body,
            )
        else:
            def _inline_strong(s: str) -> str:
                """Replace **text** with <strong>text</strong> and escape the rest."""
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

            lines = md_content.splitlines()
            parts: list[str] = []
            img_pattern = re.compile(r"!\[([^\]]*)\]\((images/[^)]+)\)")
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    parts.append("<br>")
                    continue
                segs: list[str] = []
                last_end = 0
                for m in img_pattern.finditer(stripped):
                    if m.start() > last_end:
                        segs.append(_inline_strong(stripped[last_end : m.start()]))
                    alt, path_rel = m.groups()
                    _, _, fname = path_rel.partition("/")
                    img_src = f"{image_base}/{html.escape(fname)}" if fname else image_base
                    segs.append(f'<img src="{img_src}" alt="{html.escape(alt or "")}">')
                    last_end = m.end()
                if last_end < len(stripped):
                    segs.append(_inline_strong(stripped[last_end:]))
                if segs:
                    parts.append("<p>" + " ".join(segs) + "</p>")
                else:
                    parts.append("<p>" + _inline_strong(line) + "</p>")
            html_body = "\n".join(parts)

        html_page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tutorial</title>
<style>
body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 800px; margin: 1rem auto; padding: 0 1rem; line-height: 1.5; color: #333; }}
h1, h2, h3 {{ margin-top: 1.25em; }}
img {{ max-width: 100%; height: auto; border: 1px solid #ddd; border-radius: 4px; margin: 0.5em 0; }}
pre, code {{ background: #f5f5f5; padding: 0.2em 0.4em; border-radius: 3px; font-size: 0.9em; }}
pre {{ overflow-x: auto; padding: 0.75rem; }}
ol, ul {{ margin: 0.5em 0; padding-left: 1.5em; }}
p {{ margin: 0.75em 0; }}
</style>
</head>
<body>
{html_body}
</body>
</html>"""
        return Response(html_page, mimetype="text/html; charset=utf-8")
