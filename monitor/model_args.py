"""Model args loading and default config resolution."""

import os
import json
import re
import glob
from collections import OrderedDict
from functools import cache
from typing import Optional

from state import (
    RESULTS_BASE_PATH,
    benchmark_base,
    MAX_STEPS,
    MODEL_ARGS_CACHE,
)
from run_utils import get_results_path, is_run_dir_entry, is_run_id_name

PROMPT_COMPONENT_ORDER = [
    "policy",
    "judge",
    "gt_judge",
    "gt_horizon_policy",
    "grounding",
    "rwom_rollout",
    "rwom_judge",
    "webdreamer_world_model",
    "webdreamer_value",
]
PROMPT_COMPONENT_LABELS = {
    "policy": "Policy",
    "judge": "Judge",
    "gt_judge": "GT Judge",
    "gt_horizon_policy": "Rollout Policy",
    "grounding": "Grounding",
    "rwom_rollout": "Rollout",
    "rwom_judge": "R-WoM Judge",
    "webdreamer_world_model": "WebDreamer World Model",
    "webdreamer_value": "WebDreamer Value",
}
TASK_PROMPT_DEFAULT_SECTION_LIMIT = 10
TASK_PROMPT_FILE_PREFIX = "task_prompt_"
TASK_PROMPT_FILE_SUFFIX = ".log"

_TASK_PROMPT_INDEX_CACHE_MAXSIZE = 8
_TASK_PROMPT_INDEX_CACHE = OrderedDict()
_PROMPT_SECTION_SPLIT_RE = re.compile(r"\n={50,}\n")
_PROMPT_HEADER_RE = re.compile(r"^(\w+)(?:\s+\(step\s+(\d+)\))?$")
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
_HISTORY_START_RE = re.compile(
    r"^\s*#\s*HISTORY\s*$|HERE\s+IS\s+THE\s+HISTORY\s+UNTIL\s+NOW:",
    flags=re.I | re.M,
)


def _find_worker0_prompt_log(run_id: Optional[str]) -> Optional[str]:
    """Locate the worker 0 prompt log for a run."""
    if not run_id:
        return None
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    log_dir = os.path.join(project_root, "logs")
    candidates = [
        os.path.join(log_dir, f"normal-{run_id}_worker0_prompts.log"),
    ]
    candidates.extend(
        sorted(glob.glob(os.path.join(log_dir, f"*{run_id}*worker0*prompts*")))
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _task_prompt_log_path(result_dir: Optional[str], component: str) -> Optional[str]:
    """Return the canonical task-local prompt file path for a component."""
    if not result_dir or not component:
        return None
    component = str(component).strip().lower()
    if not component:
        return None
    return os.path.join(
        result_dir, f"{TASK_PROMPT_FILE_PREFIX}{component}{TASK_PROMPT_FILE_SUFFIX}"
    )


def _count_prompt_sections(content: str) -> int:
    """Count prompt sections in a saved prompt artifact."""
    try:
        return sum(1 for _ in _iter_prompt_sections(content))
    except Exception:
        return 0


def infer_max_image_history_length_from_prompt_log(
    run_id: Optional[str],
) -> Optional[int]:
    """Infer max_image_history_length from worker 0 policy prompts.

    We count how many prior steps still include a screenshot placeholder in the
    prompt log. The maximum observed count across policy steps is the effective
    history length used for that run.
    """
    prompt_log = _find_worker0_prompt_log(run_id)
    if not prompt_log:
        return None
    try:
        with open(prompt_log, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(500_000)
    except OSError:
        return None

    policy_sections = re.finditer(
        r"\n={50,}\nPOLICY \(step (\d+)\)\n={50,}\n(.*?)(?=\n={50,}\n[A-Z_]+(?: \(step \d+\))?\n={50,}\n|\Z)",
        content,
        flags=re.S,
    )

    inferred_max = 0
    saw_history = False
    for match in policy_sections:
        current_step = int(match.group(1))
        if current_step <= 1:
            continue
        body = match.group(2)
        history_match = _HISTORY_START_RE.search(body)
        if history_match is None:
            continue
        saw_history = True
        history_text = body[history_match.start() :]
        included = 0
        for prior_step in range(1, current_step):
            match = re.search(
                rf"\bStep\s+{prior_step}:\s*Screenshot:",
                history_text,
                flags=re.S,
            )
            if match is None:
                continue
            window = history_text[match.start() : match.start() + 300]
            if "[screenshot]" in window:
                included += 1
        inferred_max = max(inferred_max, included)

    if not saw_history:
        return None
    return inferred_max


def _normalize_prompt_task_instruction(text: Optional[str]) -> str:
    """Normalize task-instruction text for prompt-log matching."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _extract_task_instruction_from_prompt_body(body: str) -> Optional[str]:
    """Extract the task instruction embedded inside a prompt section body."""
    match = _TASK_INSTRUCTION_RE.search(body or "")
    if not match:
        return None
    instruction = match.group(1).strip()
    return instruction or None


def _iter_prompt_sections(content: str):
    """Yield prompt-log sections in file order."""
    parts = _PROMPT_SECTION_SPLIT_RE.split(content)
    i = 1  # Skip preamble before the first separator.
    while i < len(parts) - 1:
        header_block = parts[i].strip()
        body = (parts[i + 1] if i + 1 < len(parts) else "").strip()
        header_line = header_block.splitlines()[0].strip() if header_block else ""
        match = _PROMPT_HEADER_RE.match(header_line)
        component = match.group(1).lower() if match else "unknown"
        step = int(match.group(2)) if match and match.group(2) else None
        yield {
            "component": component,
            "header": header_block,
            "body": body,
            "step": step,
        }
        i += 2


def _load_task_prompt_index(
    prompt_log_path: str,
    *,
    max_sections_per_component: int = TASK_PROMPT_DEFAULT_SECTION_LIMIT,
) -> dict[str, dict[str, list[dict]]]:
    """Index a worker-0 prompt log by normalized task instruction."""
    try:
        stat = os.stat(prompt_log_path)
    except OSError:
        return {}

    cache_key = (
        prompt_log_path,
        stat.st_mtime_ns,
        stat.st_size,
        int(max_sections_per_component),
    )
    cached = _TASK_PROMPT_INDEX_CACHE.get(cache_key)
    if cached is not None:
        _TASK_PROMPT_INDEX_CACHE.move_to_end(cache_key)
        return cached

    try:
        with open(prompt_log_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError:
        return {}

    indexed: dict[str, dict[str, list[dict]]] = {}
    current_instruction_key: Optional[str] = None

    for section in _iter_prompt_sections(content):
        section_instruction = _extract_task_instruction_from_prompt_body(
            section["body"]
        )
        if section_instruction:
            current_instruction_key = _normalize_prompt_task_instruction(
                section_instruction
            )
        if not current_instruction_key:
            continue

        task_components = indexed.setdefault(current_instruction_key, {})
        component_sections = task_components.setdefault(section["component"], [])
        if len(component_sections) >= max_sections_per_component:
            continue
        component_sections.append(
            {
                "header": section["header"],
                "body": section["body"],
                "step": section["step"],
            }
        )

    _TASK_PROMPT_INDEX_CACHE[cache_key] = indexed
    while len(_TASK_PROMPT_INDEX_CACHE) > _TASK_PROMPT_INDEX_CACHE_MAXSIZE:
        _TASK_PROMPT_INDEX_CACHE.popitem(last=False)
    return indexed


def get_task_prompt_components(
    run_id: Optional[str],
    task_instruction: Optional[str],
    *,
    max_sections_per_component: int = TASK_PROMPT_DEFAULT_SECTION_LIMIT,
) -> list[dict]:
    """Return available worker-0 prompt components for a task."""
    prompt_log_path = _find_worker0_prompt_log(run_id)
    instruction_key = _normalize_prompt_task_instruction(task_instruction)
    if not prompt_log_path or not instruction_key:
        return []

    prompt_index = _load_task_prompt_index(
        prompt_log_path,
        max_sections_per_component=max_sections_per_component,
    )
    task_components = prompt_index.get(instruction_key, {})
    if not task_components:
        return []

    out = []
    seen = set()
    for component in PROMPT_COMPONENT_ORDER:
        sections = task_components.get(component)
        if not sections:
            continue
        seen.add(component)
        out.append(
            {
                "name": component,
                "label": PROMPT_COMPONENT_LABELS.get(component, component),
                "count": len(sections),
            }
        )
    for component in sorted(task_components):
        if component in seen:
            continue
        sections = task_components.get(component) or []
        out.append(
            {
                "name": component,
                "label": PROMPT_COMPONENT_LABELS.get(component, component),
                "count": len(sections),
            }
        )
    return out


def get_task_prompt_component_content(
    run_id: Optional[str],
    task_instruction: Optional[str],
    component: str,
    *,
    max_sections_per_component: int = TASK_PROMPT_DEFAULT_SECTION_LIMIT,
) -> Optional[dict]:
    """Return the raw prompt text for one task/component slice."""
    prompt_log_path = _find_worker0_prompt_log(run_id)
    instruction_key = _normalize_prompt_task_instruction(task_instruction)
    component = (component or "").strip().lower()
    if not prompt_log_path or not instruction_key or not component:
        return None

    prompt_index = _load_task_prompt_index(
        prompt_log_path,
        max_sections_per_component=max_sections_per_component,
    )
    task_components = prompt_index.get(instruction_key, {})
    sections = task_components.get(component) or []
    if not sections:
        return None

    label = PROMPT_COMPONENT_LABELS.get(component, component)
    lines = [
        f"# Worker 0 {label} prompts",
        f"# Run: {run_id}",
        f"# First {len(sections)} section(s) shown (limit {max_sections_per_component})",
        "",
    ]
    for section in sections:
        lines.append("=" * 60)
        lines.append(section["header"])
        lines.append("=" * 60)
        lines.append(section["body"])
        lines.append("")

    return {
        "component": component,
        "section_count": len(sections),
        "path": os.path.basename(prompt_log_path),
        "content": "\n".join(lines).rstrip() + "\n",
    }


def get_task_local_prompt_components(result_dir: Optional[str]) -> list[dict]:
    """Return available task-local prompt components from a task result dir."""
    if not result_dir or not os.path.isdir(result_dir):
        return []
    discovered: dict[str, str] = {}
    try:
        for name in os.listdir(result_dir):
            if not (
                name.startswith(TASK_PROMPT_FILE_PREFIX)
                and name.endswith(TASK_PROMPT_FILE_SUFFIX)
            ):
                continue
            component = (
                name[len(TASK_PROMPT_FILE_PREFIX) : -len(TASK_PROMPT_FILE_SUFFIX)]
                .strip()
                .lower()
            )
            if not component:
                continue
            path = os.path.join(result_dir, name)
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                discovered[component] = path
    except OSError:
        return []

    out = []
    seen = set()
    for component in PROMPT_COMPONENT_ORDER:
        path = discovered.get(component)
        if not path:
            continue
        seen.add(component)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        out.append(
            {
                "name": component,
                "label": PROMPT_COMPONENT_LABELS.get(component, component),
                "count": _count_prompt_sections(content),
            }
        )
    for component in sorted(discovered):
        if component in seen:
            continue
        path = discovered[component]
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        out.append(
            {
                "name": component,
                "label": PROMPT_COMPONENT_LABELS.get(component, component),
                "count": _count_prompt_sections(content),
            }
        )
    return out


def get_task_local_prompt_component_content(
    result_dir: Optional[str], component: str
) -> Optional[dict]:
    """Return the saved task-local prompt content for one component."""
    path = _task_prompt_log_path(result_dir, component)
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError:
        return None
    if not content.strip():
        return None
    component = str(component).strip().lower()
    return {
        "component": component,
        "section_count": _count_prompt_sections(content),
        "path": os.path.basename(path),
        "content": content,
    }


def _apply_run_arg_recovery(parsed: dict, run_id: Optional[str]) -> dict:
    """Recover missing run args that older GTA1 runs did not persist."""
    if not isinstance(parsed, dict):
        return parsed
    if parsed.get("max_image_history_length") is None:
        inferred = infer_max_image_history_length_from_prompt_log(run_id)
        if inferred is not None:
            parsed["max_image_history_length"] = inferred
    return parsed


def _get_model_args_fallback(results_path: str):
    """When args.json is missing, try run_metadata.json (flags only), then sibling run args.json."""
    if not results_path or not os.path.isdir(results_path):
        return None
    # 1) run_metadata.json in this run dir (minimal flags written by run_multienv_gta1.py)
    meta_file = os.path.join(results_path, "run_metadata.json")
    if os.path.isfile(meta_file):
        try:
            with open(meta_file, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if isinstance(meta, dict) and meta:
                return meta
        except Exception:
            pass
    # 2) Sibling run: most recent other run in same model dir that has args.json
    parent_dir = os.path.dirname(results_path)
    if not os.path.isdir(parent_dir):
        return None
    current_run = os.path.basename(os.path.normpath(results_path))
    best_mtime = 0
    fallback_args = None
    for name in os.listdir(parent_dir):
        if name == current_run or not is_run_id_name(name):
            continue
        sibling_dir = os.path.join(parent_dir, name)
        if not os.path.isdir(sibling_dir):
            continue
        sibling_args = os.path.join(sibling_dir, "args.json")
        if not os.path.isfile(sibling_args):
            continue
        try:
            st = os.stat(sibling_args)
            if st.st_mtime_ns > best_mtime:
                with open(sibling_args, "r", encoding="utf-8") as f:
                    fallback_args = json.load(f)
                if isinstance(fallback_args, dict):
                    best_mtime = st.st_mtime_ns
        except Exception:
            continue
    return fallback_args


def _infer_vllm_host_from_configs(cfgs: dict) -> str:
    """Best-effort host inference from saved vLLM configs."""
    if not isinstance(cfgs, dict):
        return ""
    fallback_host = ""
    for label, cfg in cfgs.items():
        if not isinstance(cfg, dict):
            continue
        host = str(cfg.get("hostname", "") or "").strip()
        if not host:
            continue
        if label.startswith("policy "):
            return host
        if not fallback_host:
            fallback_host = host
    return fallback_host


def _enrich_vllm_configs(parsed: dict) -> dict:
    """If vllm_server_configs is empty, populate it from .vllm_server_configs/ JSON files on disk."""
    if not isinstance(parsed, dict):
        return parsed
    cfgs = parsed.get("vllm_server_configs")
    if cfgs:
        if not parsed.get("vllm_server_host"):
            inferred_host = _infer_vllm_host_from_configs(cfgs)
            if inferred_host:
                parsed["vllm_server_host"] = inferred_host
        return parsed  # already populated

    # Find .vllm_server_configs/ relative to the project root
    # (same location the GTA1_server_*.sh scripts write to)
    vllm_host = parsed.get("vllm_server_host") or ""
    config_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        ".vllm_server_configs",
    )
    if not os.path.isdir(config_dir):
        return parsed

    # Extract expected ports from args to match config files by port.
    # vLLM may run on a different host than current_server.
    current_server = parsed.get("current_server") or ""
    expected_ports = set()
    for url_key in ("vllm_planner_base_url", "vllm_judge_base_url"):
        url = parsed.get(url_key) or ""
        import re

        m = re.search(r":(\d+)", url)
        if m:
            expected_ports.add(m.group(1))
    # Grounding is always port 8001
    expected_ports.add("8001")

    # Find config file for each port — prefer current_server match, then newest.
    port_candidates = {}  # port -> (priority, mtime, cfg, cfg_host)
    for fname in os.listdir(config_dir):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(config_dir, fname)
        try:
            with open(fpath, "r") as f:
                cfg = json.load(f)
            port = str(cfg.get("port", ""))
            if port not in expected_ports:
                continue
            mtime = os.path.getmtime(fpath)
            # Prefer the known vLLM host first, then the execution host, then the
            # newest config for this port as a last resort.
            cfg_host = cfg.get("hostname", "") or fname.rsplit(f"_{port}.json", 1)[0]
            host_priority = 0
            if vllm_host and cfg_host == vllm_host:
                host_priority = 2
            elif current_server and cfg_host == current_server:
                host_priority = 1
            prev = port_candidates.get(port)
            if prev is None or (host_priority, mtime) > (prev[0], prev[1]):
                port_candidates[port] = (host_priority, mtime, cfg, cfg_host)
        except Exception:
            continue

    new_cfgs = {}
    inferred_host = ""
    for port, (_, _, cfg, cfg_host) in port_candidates.items():
        service = cfg.get("service", "unknown")
        key = f"{service} (port {port})"
        new_cfgs[key] = cfg
        if service == "policy" and cfg_host:
            inferred_host = cfg_host
        elif not inferred_host and cfg_host:
            inferred_host = cfg_host

    if new_cfgs:
        parsed["vllm_server_configs"] = new_cfgs
        if not parsed.get("vllm_server_host") and inferred_host:
            parsed["vllm_server_host"] = inferred_host
    return parsed


def get_model_args(action_space, observation_type, model_name, run_id=None):
    """Get model arguments from args.json file.

    args.json is written by run_multienv_gta1.py at run start. It can be missing if:
    - The run was started by an older version that did not write it into the run dir,
    - The process was killed or crashed after creating the run dir but before writing,
    - Or the write failed (e.g. non-JSON-serializable value, permission, NFS issue).
    When missing, fallback: run_metadata.json (flags only) in run dir, then sibling run args.json.
    """
    results_path = get_results_path(action_space, observation_type, model_name, run_id)
    args_file = os.path.join(results_path, "args.json")
    if os.path.exists(args_file):
        try:
            st = os.stat(args_file)
            mtime_ns = st.st_mtime_ns
            size = st.st_size
            cached = MODEL_ARGS_CACHE.get(args_file)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                return cached[2]
            with open(args_file, "r", encoding="utf-8") as f:
                parsed = json.load(f)
            parsed = _apply_run_arg_recovery(parsed, run_id)
            parsed = _enrich_vllm_configs(parsed)
            MODEL_ARGS_CACHE[args_file] = (mtime_ns, size, parsed)
            return parsed
        except Exception as e:
            print(f"Error reading args.json: {e}")
    fallback = _get_model_args_fallback(results_path)
    if isinstance(fallback, dict):
        fallback = _apply_run_arg_recovery(fallback, run_id)
        fallback = _enrich_vllm_configs(fallback)
    return fallback


@cache
def get_default_config():
    """
    Pick a default configuration for the monitor.

    Preference order:
    1. Configuration whose latest run (run_*) has the most recent mtime.
    2. If no runs exist, fall back to the first configuration found.
    3. If no configs exist at all, fall back to env-based defaults.
    """
    best_config = None
    best_run_name = None
    first_config = None
    first_config_run_id = None

    base_path = benchmark_base(RESULTS_BASE_PATH)
    if os.path.exists(base_path):
        try:
            for action_entry in os.scandir(base_path):
                if not action_entry.is_dir(follow_symlinks=False):
                    continue
                action_space = action_entry.name
                for obs_entry in os.scandir(action_entry.path):
                    if not obs_entry.is_dir(follow_symlinks=False):
                        continue
                    obs_type = obs_entry.name
                    for model_entry in os.scandir(obs_entry.path):
                        if not model_entry.is_dir(follow_symlinks=False):
                            continue
                        model_name = model_entry.name

                        # Remember the first config we see as a fallback
                        if first_config is None:
                            first_config = {
                                "action_space": action_space,
                                "observation_type": obs_type,
                                "model_name": model_name,
                                "max_steps": MAX_STEPS,
                            }

                        # Find newest run_* directory under this config. Run
                        # names include sortable timestamps, so avoid stat()ing
                        # every run directory on NFS during homepage load.
                        newest_run_for_config = None
                        try:
                            for run_entry in os.scandir(model_entry.path):
                                if not is_run_dir_entry(run_entry):
                                    continue
                                if (
                                    newest_run_for_config is None
                                    or run_entry.name > newest_run_for_config
                                ):
                                    newest_run_for_config = run_entry.name
                        except Exception:
                            newest_run_for_config = None
                        if first_config_run_id is None:
                            first_config_run_id = newest_run_for_config

                        if newest_run_for_config is not None:
                            if (
                                best_run_name is None
                                or newest_run_for_config > best_run_name
                            ):
                                best_run_name = newest_run_for_config
                                best_config = {
                                    "action_space": action_space,
                                    "observation_type": obs_type,
                                    "model_name": model_name,
                                    "max_steps": MAX_STEPS,
                                }
        except Exception as e:
            print(f"Error scanning results directory for default config: {e}")

    # Prefer config with newest run; otherwise fall back to first found config
    if best_config is not None:
        model_args = get_model_args(
            best_config["action_space"],
            best_config["observation_type"],
            best_config["model_name"],
            best_run_name,
        )
        if isinstance(model_args, dict):
            best_config["max_steps"] = model_args.get("max_steps", MAX_STEPS)
        print(
            f"Found default config (newest run): {best_config['action_space']}/{best_config['observation_type']}/{best_config['model_name']} (max_steps: {best_config['max_steps']})"
        )
        return best_config
    if first_config is not None:
        model_args = get_model_args(
            first_config["action_space"],
            first_config["observation_type"],
            first_config["model_name"],
            first_config_run_id,
        )
        if isinstance(model_args, dict):
            first_config["max_steps"] = model_args.get("max_steps", MAX_STEPS)
        print(
            f"Found default config (no runs): {first_config['action_space']}/{first_config['observation_type']}/{first_config['model_name']} (max_steps: {first_config['max_steps']})"
        )
        return first_config

    # Fallback to environment-based config if no configs found.
    fallback_config = {
        "action_space": os.getenv("ACTION_SPACE", "pyautogui"),
        "observation_type": os.getenv("OBSERVATION_TYPE", "screenshot"),
        "model_name": os.getenv("MODEL_NAME", "Qwen2.5-VL-72B-Instruct-AWQ_GTA1-7B"),
        "max_steps": MAX_STEPS,
    }
    print(
        f"Using environment-based default config: {fallback_config['action_space']}/{fallback_config['observation_type']}/{fallback_config['model_name']} (max_steps: {fallback_config['max_steps']})"
    )
    return fallback_config
