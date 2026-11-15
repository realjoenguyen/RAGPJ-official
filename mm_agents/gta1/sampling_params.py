"""
Sampling hyperparameter profiles for GTA1 components.

Each model family has vendor-recommended defaults for policy/rollout (creative
generation) and greedy settings for judge (deterministic evaluation).

References:
  - Qwen3-VL model card: temperature=0.7, top_p=0.8, top_k=20,
    presence_penalty=1.5, repetition_penalty=1.0
  - Qwen2.5-VL: temperature=0.7, top_p=0.8, top_k=20,
    repetition_penalty=1.05
  - MT-Bench (Zheng et al. 2023): judge temperature=0
  - "Can You Trust LLM Judgments?" (2025): temp=0 most consistent
  - "Demystifying LLM-as-a-Judge" (2025): strong signals → lower temp
  - MLLM-as-a-Judge (2024): VLM judge temp 0.6–0.7

Usage:
    from mm_agents.gta1.sampling_params import get_sampling_params
    policy_params = get_sampling_params("qwen3-vl", "policy")
    judge_params  = get_sampling_params("qwen3-vl", "judge")
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml


# Legacy defaults (used when --sampling_profile is not set).
# Values from Qwen model card: temperature=0.7, top_p=0.8, top_k=20.
# Judge use greedy (temp=0) per MT-Bench / LLM-as-a-Judge literature.
DEFAULT_POLICY_TEMPERATURE = 0.7
DEFAULT_POLICY_TOP_P = 0.8
DEFAULT_POLICY_MAX_TOKENS = 4096
DEFAULT_JUDGE_TEMPERATURE = 0.0
DEFAULT_JUDGE_MAX_TOKENS = 1024
DEFAULT_ROLLOUT_TEMPERATURE = 0.7  # Generative like policy → vendor default
DEFAULT_ROLLOUT_MAX_TOKENS = 16384
DEFAULT_RWOM_JUDGE_TEMPERATURE = 0.0  # Deterministic ranking
# Same budget as the judge, so the two arms are comparable. Measured over 2297
# real R-WoM judge responses: p50 226 tokens, p95 388, p99 532, max 1705.
DEFAULT_RWOM_JUDGE_MAX_TOKENS = 1024


@dataclass(frozen=True)
class SamplingParams:
    """Immutable container for LLM sampling hyperparameters."""

    temperature: float
    top_p: float
    top_k: Optional[int]
    repetition_penalty: float
    presence_penalty: float
    max_tokens: int
    # enable_thinking: Qwen3.5+/Qwen3.8 ship thinking ON by default; profiles for
    # those families set this to False so policy/judge run in instruct mode.
    # Qwen3-VL-*-Instruct has no thinking mode and leaves it None (not sent).
    enable_thinking: Optional[bool] = None


def apply_enable_thinking(extra_body: dict, enable_thinking: Optional[bool]) -> dict:
    """Route ``enable_thinking`` through vLLM's ``chat_template_kwargs``.

    vLLM silently ignores unknown top-level request fields, so a bare
    ``extra_body["enable_thinking"]`` never reaches the chat template. The
    documented switch is ``chat_template_kwargs={"enable_thinking": false}``.
    ``None`` leaves ``extra_body`` untouched (Qwen3-VL-Instruct path).
    """
    if enable_thinking is None:
        return extra_body
    kwargs = dict(extra_body.get("chat_template_kwargs") or {})
    kwargs.setdefault("enable_thinking", bool(enable_thinking))
    extra_body["chat_template_kwargs"] = kwargs
    return extra_body


# ---------------------------------------------------------------------------
# YAML profile loading
# ---------------------------------------------------------------------------


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _profiles_path(project_root: str | Path | None = None) -> Path:
    if project_root is not None:
        candidate = (
            Path(project_root).resolve()
            / "configs"
            / "hyperparams_decoding_profiles.yaml"
        )
        if candidate.is_file():
            return candidate
    return _project_root() / "configs" / "hyperparams_decoding_profiles.yaml"


def _sampling_params_from_mapping(
    family: str,
    role: str,
    values: Mapping[str, Any],
) -> SamplingParams:
    required = {
        "temperature",
        "top_p",
        "top_k",
        "repetition_penalty",
        "presence_penalty",
        "max_tokens",
    }
    missing = sorted(required - set(values))
    if missing:
        raise ValueError(
            f"Sampling profile {family!r}/{role!r} missing field(s): {missing}"
        )
    top_k = values["top_k"]
    return SamplingParams(
        temperature=float(values["temperature"]),
        top_p=float(values["top_p"]),
        top_k=None if top_k is None else int(top_k),
        repetition_penalty=float(values["repetition_penalty"]),
        presence_penalty=float(values["presence_penalty"]),
        max_tokens=int(values["max_tokens"]),
        enable_thinking=values.get("enable_thinking"),
    )


@lru_cache(maxsize=None)
def _load_sampling_profiles_from_path(
    path: str,
) -> dict[str, dict[str, SamplingParams]]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Sampling profile file {path} must contain a mapping.")
    if data.get("version") != 1:
        raise ValueError(f"Unsupported sampling profile version in {path!r}.")
    families = data.get("families")
    if not isinstance(families, dict):
        raise ValueError(f"Sampling profile file {path} must define families.")

    profiles: dict[str, dict[str, SamplingParams]] = {}
    for family, roles in families.items():
        if not isinstance(roles, dict):
            raise ValueError(f"Sampling family {family!r} must define role mappings.")
        family_key = str(family).lower().strip()
        profiles[family_key] = {}
        for role, values in roles.items():
            if not isinstance(values, Mapping):
                raise ValueError(
                    f"Sampling role {family!r}/{role!r} must be a mapping."
                )
            profiles[family_key][str(role).lower().strip()] = (
                _sampling_params_from_mapping(family_key, str(role), values)
            )
    return profiles


def load_sampling_profiles(
    project_root: str | Path | None = None,
) -> dict[str, dict[str, SamplingParams]]:
    """Load all YAML-defined sampling profiles."""
    return _load_sampling_profiles_from_path(str(_profiles_path(project_root)))


def get_sampling_params(model_family: str, role: str) -> SamplingParams:
    """Look up sampling params for a model family and component role.

    Args:
        model_family: One of "qwen3-vl", "qwen3.5-vl", "qwen2.5-vl".
                      Case-insensitive.
        role: One of "policy", "rollout", "judge", "rwom_judge", "grounding".

    Returns:
        SamplingParams for the requested combination.

    Raises:
        KeyError: If model_family or role is not recognized.
    """
    family = model_family.lower().strip()
    role = role.lower().strip()
    profiles = load_sampling_profiles()
    if family not in profiles:
        raise KeyError(
            f"Unknown model family {family!r}. Available: {sorted(profiles.keys())}"
        )
    roles = profiles[family]
    if role not in roles:
        raise KeyError(
            f"Unknown role {role!r} for {family!r}. Available: {sorted(roles.keys())}"
        )
    return roles[role]


def _detect_model_family(model_name: str) -> str:
    """Detect base model family from model name string."""
    model_lower = model_name.lower()
    if "qwen3.8" in model_lower or "qwen38" in model_lower:
        return "qwen3.8"
    if "qwen3.5" in model_lower:
        return "qwen3.5-vl"
    if "qwen3" in model_lower:
        return "qwen3-vl"
    if "qwen2.5" in model_lower:
        return "qwen2.5-vl"
    return ""


# Profiles that support auto-detection by appending to the base model family.
# e.g. "greedy-policy" + "qwen3-vl" -> "qwen3-vl-greedy-policy"
_AUTO_DETECT_SUFFIXES = {"greedy-policy", "mllm-judge"}


def resolve_profile(profile: str, model_name: str) -> str:
    """Resolve profile to a concrete family based on model name.

    'auto' -> detect base family (e.g. qwen3-vl).
    Suffix profiles like 'greedy-policy' -> detect base + append suffix (e.g. qwen3-vl-greedy-policy).
    Fully qualified profiles (e.g. 'qwen3-vl-greedy-policy') -> returned as-is.
    """
    profile = profile.lower().strip()
    if profile == "auto" or profile in _AUTO_DETECT_SUFFIXES:
        base = _detect_model_family(model_name)
        if not base:
            raise KeyError(
                f"Cannot auto-detect model family for {model_name!r}. "
                "Set --sampling_profile explicitly. Available: "
                f"{sorted(load_sampling_profiles().keys())}"
            )
        if profile == "auto":
            return base
        return f"{base}-{profile}"
    return profile


def list_families() -> list:
    """Return list of registered model family names."""
    return sorted(load_sampling_profiles().keys())
