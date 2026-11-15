from __future__ import annotations

import json
import os
import re

from flask import jsonify, request

from model_args import get_default_config
from run_utils import get_results_path

_STEP_EXEC_FAIL_RE = re.compile(
    r"Step (?:execution )?attempt (\d+)/(\d+) failed[^:]*:\s*(.*)"
)


def _categorize_retry_error(error_message: str) -> str:
    em = error_message.lower()
    if "element not found" in em or "not visible on the current screen" in em:
        return "Grounding: element not found"
    if "description argument" in em or "missing the description" in em:
        return "Grounding: missing description arg"
    if "parse" in em or "failed to parse" in em:
        return "Parsing: failed to parse action"
    if "errno" in em or "too many open files" in em:
        return "System: OS error"
    if not em:
        return "Unknown (no error message)"
    return "Other"


def _collect_retry_errors(results_path: str, max_errors: int = 500):
    errors = []
    try:
        for task_type in sorted(os.listdir(results_path)):
            task_type_path = os.path.join(results_path, task_type)
            if not os.path.isdir(task_type_path) or task_type == "args.json":
                continue
            for task_id in sorted(os.listdir(task_type_path)):
                task_dir = os.path.join(task_type_path, task_id)
                traj_file = os.path.join(task_dir, "traj.jsonl")
                if not os.path.isfile(traj_file):
                    continue

                runtime_errors = []
                runtime_log = os.path.join(task_dir, "runtime.log")
                if os.path.isfile(runtime_log):
                    try:
                        with open(
                            runtime_log, "r", encoding="utf-8", errors="replace"
                        ) as f:
                            for line in f:
                                m = _STEP_EXEC_FAIL_RE.search(line)
                                if m:
                                    runtime_errors.append(m.group(3).strip()[:400])
                    except OSError:
                        pass

                err_idx = 0
                try:
                    with open(traj_file, "r", encoding="utf-8", errors="replace") as f:
                        for ln in f:
                            ln = ln.strip()
                            if not ln:
                                continue
                            try:
                                step = json.loads(ln)
                            except Exception:
                                continue
                            sea = step.get("step_execution_attempt_actions")
                            if not sea or len(sea) < 2:
                                continue
                            step_num = step.get("step_num", "?")
                            for attempt_idx, action in enumerate(sea[:-1]):
                                err_msg = ""
                                if err_idx < len(runtime_errors):
                                    err_msg = runtime_errors[err_idx]
                                err_idx += 1
                                errors.append(
                                    {
                                        "task_type": task_type,
                                        "task_id": task_id,
                                        "step": step_num,
                                        "attempt": attempt_idx + 1,
                                        "total_attempts": len(sea),
                                        "failed_action": str(
                                            action or "(no valid action)"
                                        )[:500],
                                        "final_action": str(sea[-1] or "")[:300],
                                        "error": err_msg,
                                    }
                                )
                                if len(errors) >= max_errors:
                                    break
                            if len(errors) >= max_errors:
                                break
                except OSError:
                    continue
                if len(errors) >= max_errors:
                    break
            if len(errors) >= max_errors:
                break
    except OSError:
        pass
    return errors


def _build_retry_errors_payload(results_path: str, max_errors: int = 500) -> dict:
    errors = _collect_retry_errors(results_path, max_errors=max_errors)
    cat_counts: dict[str, int] = {}
    for entry in errors:
        cat = _categorize_retry_error(entry.get("error", ""))
        entry["category"] = cat
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
    return {
        "errors": errors,
        "total": len(errors),
        "capped": len(errors) >= max_errors,
        "categories": cat_counts,
    }


def register_retry_error_routes(app):
    """Register retry-error detail routes."""

    @app.route("/api/retry-errors")
    def api_retry_errors():
        default_config = get_default_config()
        action_space = request.args.get("action_space", default_config["action_space"])
        observation_type = request.args.get(
            "observation_type", default_config["observation_type"]
        )
        model_name = request.args.get("model_name", default_config["model_name"])
        run_id = request.args.get("run_id")

        results_path = get_results_path(
            action_space, observation_type, model_name, run_id
        )
        if not os.path.isdir(results_path):
            return jsonify({"errors": [], "message": "No results directory found."})

        return jsonify(_build_retry_errors_payload(results_path))

    @app.route("/retry-errors")
    def retry_errors_page():
        return RETRY_ERRORS_HTML


RETRY_ERRORS_HTML = """<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<title>Retry Errors — Failed Actions</title>
<style>
body{font-family:monospace;margin:1em;background:#1a1a2e;color:#e0e0e0}
h1{font-size:1.2em;color:#64b5f6}
.summary{margin-bottom:1em;color:#aaa}
table{border-collapse:collapse;width:100%;font-size:0.85em}
th,td{border:1px solid #333;padding:4px 8px;text-align:left;max-width:500px;word-break:break-word}
th{background:#263238;color:#80cbc4;position:sticky;top:0}
tr:nth-child(even){background:#1e2a30}
.failed{color:#ef9a9a}
.errmsg{color:#ffcc80;font-size:0.8em;max-width:400px}
.ok{color:#a5d6a7;font-size:0.8em}
a{color:#64b5f6}
.bar{display:flex;height:24px;border-radius:4px;overflow:hidden;margin:8px 0 4px}
.bar-seg{min-width:2px}
.bar-legend{font-size:0.8em;color:#ccc;margin-bottom:12px}
.dot{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:middle}
</style>
</head><body>
<h1>Policy Retry Errors — Failed Actions</h1>
<div class="summary" id="summary">Loading...</div>
<div id="breakdown"></div>
<table><thead><tr>
<th>#</th><th>Task</th><th>Step</th><th>Attempt</th><th>Category</th><th>Failed Action</th><th>Error</th><th>Final (OK) Action</th>
</tr></thead><tbody id="tbody"></tbody></table>
<script>
const CAT_COLORS = {
  'Grounding: element not found':'#ef9a9a',
  'Grounding: missing description arg':'#ce93d8',
  'Parsing: failed to parse action':'#90caf9',
  'System: OS error':'#fff59d',
  'Unknown (no error message)':'#b0bec5',
  'Other':'#80cbc4'
};
const params = new URLSearchParams(window.location.search);
fetch('/api/retry-errors?' + params.toString())
.then(r=>r.json()).then(data=>{
  document.getElementById('summary').textContent =
    data.total + ' failed attempt(s)' + (data.capped ? ' (capped at 500)' : '');
  const bd = document.getElementById('breakdown');
  if(data.categories && data.total > 0){
    const cats = Object.entries(data.categories).sort((a,b)=>b[1]-a[1]);
    let html = '<div class="bar">';
    cats.forEach(([cat,cnt])=>{
      const pct = (cnt*100/data.total).toFixed(1);
      const col = CAT_COLORS[cat]||'#80cbc4';
      html += `<div class="bar-seg" style="width:${pct}%;background:${col}" title="${cat}: ${cnt} (${pct}%)"></div>`;
    });
    html += '</div><div class="bar-legend">';
    cats.forEach(([cat,cnt])=>{
      const pct = (cnt*100/data.total).toFixed(1);
      const col = CAT_COLORS[cat]||'#80cbc4';
      html += `<span><span class="dot" style="background:${col}"></span>${cat}: ${cnt} (${pct}%)</span>  `;
    });
    html += '</div>';
    bd.innerHTML = html;
  }
  const tb = document.getElementById('tbody');
  if(!data.errors.length){tb.innerHTML='<tr><td colspan=8>No retry errors found.</td></tr>';return;}
  data.errors.forEach((e,i)=>{
    const tr = document.createElement('tr');
    const taskLink = '/?'+params.toString()+'#task-'+e.task_id;
    const catCol = CAT_COLORS[e.category]||'#80cbc4';
    tr.innerHTML = `<td>${i+1}</td>`
      +`<td><a href="${taskLink}" title="${e.task_type}/${e.task_id}">${e.task_type}/${e.task_id.slice(0,8)}</a></td>`
      +`<td>${e.step}</td>`
      +`<td>${e.attempt}/${e.total_attempts}</td>`
      +`<td style="color:${catCol};font-size:0.8em">${esc(e.category)}</td>`
      +`<td class="failed">${esc(e.failed_action)}</td>`
      +`<td class="errmsg">${esc(e.error)}</td>`
      +`<td class="ok">${esc(e.final_action)}</td>`;
    tb.appendChild(tr);
  });
}).catch(e=>{document.getElementById('summary').textContent='Error: '+e;});
function esc(s){const d=document.createElement('div');d.textContent=s;return d.innerHTML;}
</script>
</body></html>"""
