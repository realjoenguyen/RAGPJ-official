"""YAML-backed default resolution for GTA1 run modes."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, MutableMapping

import yaml


MODE_FLAGS = (
    "rwom",
    "webdreamer",
    "gt_rollout",
    "rag_policy",
    "rag_judge",
    "policy_only",
    "policy_judge",
)

BOOL_OPTIONS = {
    "rwom": "rwom",
    "webdreamer": "webdreamer",
    "gt_rollout": "gt_rollout",
    "rag_policy": "rag_policy",
    "rag_judge": "rag_judge",
    "policy_only": "policy_only",
    "vannila": "policy_only",
    "vanilla": "policy_only",
    "policy_judge": "policy_judge",
    "vanilla_policy_judge": "vanilla_policy_judge",
    "adaptive_policy": "adaptive_policy",
    "include_old_thought": "include_old_thought",
    "planner_single_call_k": "planner_single_call_k",
    "judge_full_history": "judge_full_history",
    "dedup_screenshots": "dedup_screenshots",
    "add_fail_done": "add_fail_done",
    "preground_candidates": "preground_candidates",
    "sb_flat_max_steps": "sb_flat_max_steps",
    "ai_tutorials": "ai_tutorials",
    "ai-tutorials": "ai_tutorials",
    "ai_tutorials_for_human_tutorial_tasks": ("ai_tutorials_for_human_tutorial_tasks"),
    "ai-tutorials-for-human-tutorial-tasks": ("ai_tutorials_for_human_tutorial_tasks"),
    "judge_seperate_vllm": "judge_seperate_vllm",
    "parallel_rollout": "parallel_rollout",
    "parallel_rollout_max_ram": "parallel_rollout_max_ram",
    "gt_rollout_save_init_state": "gt_rollout_save_init_state",
    "gt_rollout_qmp_snapshots": "gt_rollout_qmp_snapshots",
    "gt_rollout_warm_pool": "gt_rollout_warm_pool",
    "gt_rollout_serial_vmstate_load": "gt_rollout_serial_vmstate_load",
    "gt_rollout_concurrent_vmstate_load": "gt_rollout_concurrent_vmstate_load",
    "gt_rollout_qmp_vmstate_shm": "gt_rollout_qmp_vmstate_shm",
    "adaptive_max_pixels": "adaptive_history_pixels",
}

VALUE_OPTIONS = {
    "num_actions": "n_proposed_actions",
    "rollout_horizon": "rollout_horizon",
    "webdreamer_value_samples": "webdreamer_value_samples",
    "max_steps": "max_steps",
    "action_space": "action_space",
    "observation_type": "observation_type",
    "max_image_history_length": "max_image_history_length",
    "num_recent_thoughts": "num_recent_thoughts",
    "tutorial_model": "tutorial_model",
    "gt_rollout_auto_stagger_seconds": "gt_rollout_auto_stagger_seconds",
    "gt_rollout_vmstate_load_stagger_s": "gt_rollout_vmstate_load_stagger_s",
    "gt_rollout_vmstate_copies": "gt_rollout_vmstate_copies",
    "gt_rollout_vmstate_copy_base": "gt_rollout_vmstate_copy_base",
    "gt_rollout_qmp_vmstate_size": "gt_rollout_qmp_vmstate_size",
    "gt_rollout_qmp_snapshot_vmstate_device": (
        "gt_rollout_qmp_snapshot_vmstate_device"
    ),
    "singularity_local_overlay_base": "singularity_local_overlay_base",
}

OPTION_DESTS = {**BOOL_OPTIONS, **VALUE_OPTIONS}
TRUE_VALUES = {"1", "true", "yes", "y", "on"}
FALSE_VALUES = {"0", "false", "no", "n", "off"}
HUMAN_TUTORIAL_TASK_IDS_FILE = "OSTutorial/task_lists/tasks_with_human_tutorials.txt"
DEFAULT_NUM_RECENT_THOUGHTS = 5


def _module_project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _config_path(project_root: str | os.PathLike[str] | None = None) -> Path:
    if project_root is not None:
        candidate = (
            Path(project_root).resolve() / "configs" / "hyperparams_mode_defaults.yaml"
        )
        if candidate.is_file():
            return candidate
    return _module_project_root() / "configs" / "hyperparams_mode_defaults.yaml"


@lru_cache(maxsize=None)
def _load_mode_defaults_from_path(path: str) -> dict[str, Any]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Mode defaults file {path} must contain a mapping.")
    if data.get("version") != 1:
        raise ValueError(f"Unsupported mode defaults version in {path!r}.")
    defaults = data.get("defaults", {})
    if defaults is not None and not isinstance(defaults, dict):
        raise ValueError(
            f"Mode defaults file {path} must define defaults as a mapping."
        )
    policy_judge_model_defaults = data.get("policy_judge_model_defaults", {})
    if not isinstance(policy_judge_model_defaults, dict) or any(
        not isinstance(pattern, str) or not isinstance(values, dict)
        for pattern, values in policy_judge_model_defaults.items()
    ):
        raise ValueError(
            f"Mode defaults file {path} must define policy_judge_model_defaults "
            "as a mapping of model-name substrings to mappings."
        )
    modes = data.get("modes")
    if not isinstance(modes, dict):
        raise ValueError(f"Mode defaults file {path} must define a modes mapping.")
    return data


def load_mode_defaults(
    project_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    return _load_mode_defaults_from_path(str(_config_path(project_root)))


def _get(target: Any, name: str, default: Any = None) -> Any:
    if isinstance(target, Mapping):
        return target.get(name, default)
    return getattr(target, name, default)


def _set(target: Any, name: str, value: Any) -> None:
    if isinstance(target, MutableMapping):
        target[name] = value
    else:
        setattr(target, name, value)


def _truthy(target: Any, name: str) -> bool:
    return bool(_get(target, name, False))


def _option_name(part: str) -> str | None:
    if not part.startswith("--"):
        return None
    name = part[2:].split("=", 1)[0].strip()
    return name.replace("-", "_") if name else None


def explicit_options_from_argv(argv: Iterable[str]) -> set[str]:
    explicit: set[str] = set()
    for part in argv:
        name = _option_name(part)
        if name is None:
            continue
        dest = OPTION_DESTS.get(name, name)
        explicit.add(dest)
    return explicit


def _resolve_typed_value(raw: Any, value_type: str | None) -> Any:
    if value_type == "int":
        return int(raw)
    if value_type == "float":
        return float(raw)
    if value_type == "bool":
        if isinstance(raw, bool):
            return raw
        normalized = str(raw).strip().lower()
        if normalized in TRUE_VALUES:
            return True
        if normalized in FALSE_VALUES:
            return False
        raise ValueError(f"Cannot parse boolean value {raw!r}.")
    return raw


def _resolve_config_value(raw: Any) -> Any:
    if not isinstance(raw, Mapping) or "env" not in raw:
        return raw
    env_name = str(raw["env"])
    value = os.environ.get(env_name)
    if value is None or value == "":
        value = raw.get("default")
    return _resolve_typed_value(value, raw.get("type"))


def _apply_values(
    target: Any,
    values: Mapping[str, Any] | None,
    *,
    explicit_options: set[str],
    fields: set[str] | None,
    honor_explicit: bool,
) -> None:
    if not values:
        return
    for name, raw in values.items():
        if fields is not None and name not in fields:
            continue
        if honor_explicit and name in explicit_options:
            continue
        _set(target, name, _resolve_config_value(raw))


def _apply_policy_judge_model_defaults(
    target: Any,
    policy_judge_model_defaults: Mapping[str, Mapping[str, Any]],
    *,
    explicit_options: set[str],
    fields: set[str] | None,
) -> None:
    models = (
        _get(target, "planner_model") or _get(target, "policy_model"),
        _get(target, "judge_model"),
    )
    for model in models:
        if not isinstance(model, str):
            continue
        normalized_model = model.casefold()
        for pattern, values in policy_judge_model_defaults.items():
            if pattern.casefold() not in normalized_model:
                continue
            _apply_values(
                target,
                values,
                explicit_options=explicit_options,
                fields=fields,
                honor_explicit=True,
            )
            return


def _normalize_thought_history_options(
    target: Any,
    *,
    explicit_options: set[str],
    fields: set[str] | None,
) -> None:
    history_fields = {"num_recent_thoughts", "include_old_thought"}
    if fields is not None and not fields.intersection(history_fields):
        return

    numeric_is_explicit = "num_recent_thoughts" in explicit_options
    legacy_is_explicit = "include_old_thought" in explicit_options
    if legacy_is_explicit and not numeric_is_explicit:
        value = (
            -1
            if _truthy(target, "include_old_thought")
            else DEFAULT_NUM_RECENT_THOUGHTS
        )
    else:
        raw_value = _get(
            target,
            "num_recent_thoughts",
            DEFAULT_NUM_RECENT_THOUGHTS,
        )
        try:
            value = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"num_recent_thoughts must be an integer, got {raw_value!r}"
            ) from exc

    if value < -1:
        raise ValueError(f"num_recent_thoughts must be -1 or greater, got {value}")
    _set(target, "num_recent_thoughts", value)
    _set(target, "include_old_thought", value == -1)


def apply_mode_defaults(
    args: Any,
    *,
    explicit_options: Iterable[str] | None = None,
    project_root: str | os.PathLike[str] | None = None,
    fields: Iterable[str] | None = None,
) -> Any:
    explicit = set(explicit_options or ())
    selected_fields = set(fields) if fields is not None else None
    config_root = load_mode_defaults(project_root)
    _apply_values(
        args,
        config_root.get("defaults"),
        explicit_options=explicit,
        fields=selected_fields,
        honor_explicit=True,
    )
    _apply_policy_judge_model_defaults(
        args,
        config_root.get("policy_judge_model_defaults", {}),
        explicit_options=explicit,
        fields=selected_fields,
    )
    modes = config_root["modes"]

    if _truthy(args, "rwom"):
        _apply_values(
            args,
            modes.get("rwom", {}).get("force"),
            explicit_options=explicit,
            fields=selected_fields,
            honor_explicit=False,
        )
    elif _truthy(args, "gt_rollout"):
        _apply_values(
            args,
            modes.get("gt_rollout", {}).get("force"),
            explicit_options=explicit,
            fields=selected_fields,
            honor_explicit=False,
        )
    else:
        if _truthy(args, "rag_judge"):
            _apply_values(
                args,
                modes.get("rag_judge", {}).get("implies"),
                explicit_options=explicit,
                fields=selected_fields,
                honor_explicit=False,
            )
        if (
            _truthy(args, "rag_policy")
            and not _truthy(args, "policy_judge")
            and not _truthy(args, "rwom")
            and not _truthy(args, "gt_rollout")
        ):
            _apply_values(
                args,
                modes.get("rag_policy", {}).get("implies_when_alone"),
                explicit_options=explicit,
                fields=selected_fields,
                honor_explicit=False,
            )

    primary_mode = None
    if _truthy(args, "gt_rollout"):
        primary_mode = "gt_rollout"
    elif _truthy(args, "rwom"):
        primary_mode = "rwom"
    elif _truthy(args, "webdreamer"):
        primary_mode = "webdreamer"
    elif _truthy(args, "policy_only"):
        primary_mode = "policy_only"
    elif _truthy(args, "policy_judge"):
        primary_mode = "policy_judge"

    if primary_mode is not None:
        config = modes.get(primary_mode, {})
        _apply_values(
            args,
            config.get("force"),
            explicit_options=explicit,
            fields=selected_fields,
            honor_explicit=False,
        )
        _apply_values(
            args,
            config.get("defaults"),
            explicit_options=explicit,
            fields=selected_fields,
            honor_explicit=True,
        )

    if (_truthy(args, "gt_rollout") or _truthy(args, "rwom")) and _truthy(
        args, "vanilla_policy_judge"
    ):
        _apply_values(
            args,
            modes.get("vanilla_policy_judge", {}).get("force"),
            explicit_options=explicit,
            fields=selected_fields,
            honor_explicit=False,
        )

    if _truthy(args, "gt_rollout") and (
        _truthy(args, "parallel_rollout") or _truthy(args, "parallel_rollout_max_ram")
    ):
        # --parallel_rollout_max_ram is a deprecated alias for
        # --parallel_rollout (the /dev/shm config it used to opt into is now
        # the only supported parallel-rollout config).
        if _truthy(args, "parallel_rollout_max_ram"):
            _set(args, "parallel_rollout", True)
        _apply_values(
            args,
            modes.get("parallel_rollout", {}).get("defaults"),
            explicit_options=explicit,
            fields=selected_fields,
            honor_explicit=True,
        )

    _normalize_thought_history_options(
        args,
        explicit_options=explicit,
        fields=selected_fields,
    )

    return args


def _apply_ai_tutorials_for_human_tutorial_tasks(target: Any) -> None:
    if not _truthy(target, "ai_tutorials_for_human_tutorial_tasks"):
        return
    _set(target, "ai_tutorials", True)
    if not _get(target, "task_id") and not _get(target, "task_ids"):
        _set(target, "task_ids", [HUMAN_TUTORIAL_TASK_IDS_FILE])


def _option_value(parts: list[str], name: str) -> str | None:
    flag = f"--{name}"
    prefix = f"{flag}="
    for idx, part in enumerate(parts):
        if part == flag:
            if idx + 1 < len(parts) and not parts[idx + 1].startswith("--"):
                return parts[idx + 1]
            return None
        if part.startswith(prefix):
            return part[len(prefix) :]
    return None


def _has_option(parts: list[str], name: str) -> bool:
    flag = f"--{name}"
    return flag in parts or any(part.startswith(f"{flag}=") for part in parts)


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    return default


def _coerce_like_default(raw: str, default: Any) -> Any:
    if isinstance(default, bool):
        return _parse_bool(raw, default)
    if isinstance(default, int) and not isinstance(default, bool):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    if default is None:
        try:
            return int(raw)
        except ValueError:
            return raw
    return raw


def effective_args_from_command_parts(
    parts: list[str],
    parser_defaults: Mapping[str, Any],
    *,
    project_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    values = dict(parser_defaults)
    for option, dest in BOOL_OPTIONS.items():
        if not _has_option(parts, option):
            continue
        raw = _option_value(parts, option)
        values[dest] = True if raw is None else _parse_bool(raw, True)
    for option, dest in VALUE_OPTIONS.items():
        raw = _option_value(parts, option)
        if raw is None:
            continue
        values[dest] = _coerce_like_default(raw, parser_defaults.get(dest))

    apply_mode_defaults(
        values,
        explicit_options=explicit_options_from_argv(parts),
        project_root=project_root,
    )
    _apply_ai_tutorials_for_human_tutorial_tasks(values)
    return values


def effective_run_args(
    args: Mapping[str, Any],
    parser_defaults: Mapping[str, Any],
    *,
    project_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    values = dict(parser_defaults)
    values.update(args)
    explicit = set(args.keys())
    if "num_actions" in explicit and "n_proposed_actions" not in explicit:
        values["n_proposed_actions"] = args["num_actions"]
        explicit.add("n_proposed_actions")
    apply_mode_defaults(values, explicit_options=explicit, project_root=project_root)
    _apply_ai_tutorials_for_human_tutorial_tasks(values)
    return values
