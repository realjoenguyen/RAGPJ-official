"""Structured action schema helpers for GTA1 policy output."""

from __future__ import annotations

import copy
import json
import os
import re
from collections import OrderedDict
from typing import Any, Dict, List, Tuple


_MISSING = object()
_TRUE_VALUES = {"1", "true", "yes", "on"}
_BUTTON_TYPES = ("left", "right", "middle")
KEY_ARRAY_LIMITS = {"hold_keys": 4, "keys": 6, "press_keys": 20}
# Runs where one call wrote >30 cells never succeeded; larger calls are truncated.
MAX_SET_CELL_VALUES = 30
KEY_ARRAY_LIMITS_PROMPT = (
    "Keyboard arrays must be bounded: hold_keys <= 4, keys <= 6, and press_keys <= 20."
)
_STRUCTURED_POLICY_INSTRUCTION_MARKER = (
    "Return only JSON matching the structured action schema."
)
_STRUCTURED_POLICY_DIVERSITY_REMINDER = (
    "Final checks: after optional defaults, every candidate must convert to a "
    "different agent call. Spreadsheet value/formula entry or fill overrides "
    "history/tutorial: candidate 0 MUST use action_type='set_cell_values' for the "
    "requested range, at most 30 cells per call (continue a larger range next step); "
    "never propose click/type/drag/highlight for that fill. "
    "INFEASIBLE TUTORIAL OVERRIDE (HIGHEST PRIORITY): if the first non-empty "
    "line under # TUTORIAL begins with `Infeasible` or `infeasible` "
    "(case-insensitive), stop planning and return only "
    "action_code.action_type='fail' with action_code.parameters={}; never "
    "return a non-fail candidate or literal agent.* code. This overrides "
    "candidate count, diversity, recovery, inspection, verification, "
    "workaround, and alternative-action instructions."
)


_FIELD_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "instruction": {"type": "string", "minLength": 1},
    "num_clicks": {"type": "integer", "minimum": 1, "maximum": 2},
    "button_type": {"type": "string", "enum": list(_BUTTON_TYPES)},
    "hold_keys": {
        "type": "array",
        "items": {"type": "string"},
        "maxItems": KEY_ARRAY_LIMITS["hold_keys"],
    },
    "return_value": {
        "type": ["object", "array", "string", "number", "boolean", "null"]
    },
    "starting_description": {"type": "string", "minLength": 1},
    "ending_description": {"type": "string", "minLength": 1},
    "starting_phrase": {"type": "string", "minLength": 1},
    "ending_phrase": {"type": "string", "minLength": 1},
    "app_code": {"type": "string", "minLength": 1},
    "app_or_filename": {"type": "string", "minLength": 1},
    "cell_values": {
        "type": "object",
        "additionalProperties": {"type": ["string", "number", "boolean", "null"]},
    },
    "app_name": {"type": "string", "minLength": 1},
    "sheet_name": {"type": "string", "minLength": 1},
    "clicks": {"type": "integer", "minimum": -50, "maximum": 50},
    "shift": {"type": "boolean"},
    "element_description": {"type": "string", "minLength": 1},
    "text": {"type": "string"},
    "overwrite": {"type": "boolean"},
    "enter": {"type": "boolean"},
    "keys": {
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "maxItems": KEY_ARRAY_LIMITS["keys"],
    },
    "press_keys": {
        "type": "array",
        "items": {"type": "string"},
        "minItems": 1,
        "maxItems": KEY_ARRAY_LIMITS["press_keys"],
    },
    "time": {"type": "number", "minimum": 0},
    "answer_text": {"type": "string", "minLength": 1},
}


_ACTION_SPECS: Dict[str, Dict[str, Any]] = {
    "click": {
        "required": ("instruction",),
        "optional": OrderedDict(
            [
                ("num_clicks", 1),
                ("button_type", "left"),
                ("hold_keys", []),
            ]
        ),
    },
    "done": {
        "required": (),
        "optional": OrderedDict([("return_value", _MISSING)]),
    },
    "drag_and_drop": {
        "required": ("starting_description", "ending_description"),
        "optional": OrderedDict([("hold_keys", [])]),
    },
    "fail": {"required": (), "optional": OrderedDict()},
    "highlight_text_span": {
        "required": ("starting_phrase", "ending_phrase"),
        "optional": OrderedDict(),
    },
    "hover": {"required": ("instruction",), "optional": OrderedDict()},
    "hold_and_press": {
        "required": ("hold_keys", "press_keys"),
        "optional": OrderedDict(),
    },
    "hotkey": {"required": ("keys",), "optional": OrderedDict()},
    "open": {"required": ("app_or_filename",), "optional": OrderedDict()},
    "scroll": {
        "required": ("instruction", "clicks"),
        "optional": OrderedDict([("shift", False)]),
    },
    "set_cell_values": {
        "required": ("cell_values", "app_name", "sheet_name"),
        "optional": OrderedDict(),
    },
    "switch_applications": {
        "required": ("app_code",),
        "optional": OrderedDict(),
    },
    "type": {
        "required": (),
        "optional": OrderedDict(
            [
                ("element_description", _MISSING),
                ("text", ""),
                ("overwrite", False),
                ("enter", False),
            ]
        ),
    },
    "wait": {"required": ("time",), "optional": OrderedDict()},
    "answer": {"required": ("answer_text",), "optional": OrderedDict()},
}


def structured_policy_enabled() -> bool:
    """Return whether structured vLLM policy output is enabled."""
    return os.environ.get("GTA1_STRUCTURED_POLICY", "").strip().lower() in _TRUE_VALUES


def _allowed_methods(
    allow_answer: bool = False,
    *,
    terminal_only: bool = False,
) -> List[str]:
    if terminal_only:
        methods = ["done", "fail"]
        if allow_answer:
            methods.append("answer")
        return methods
    methods = [method for method in _ACTION_SPECS if method != "answer"]
    if allow_answer:
        methods.append("answer")
    return methods


def _parameters_schema(
    method: str,
    *,
    terminal_only: bool = False,
) -> Dict[str, Any]:
    spec = _ACTION_SPECS[method]
    required = list(spec["required"])
    optional = list(spec["optional"].keys())
    if terminal_only and method == "done":
        optional = []
    properties: Dict[str, Any] = {}
    for field in required + optional:
        properties[field] = copy.deepcopy(_FIELD_SCHEMAS[field])
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def _action_candidate_schema(
    method: str,
    *,
    terminal_only: bool = False,
    per_candidate_thought: bool = False,
) -> Dict[str, Any]:
    thought_property = (
        {"thought": {"type": "string", "minLength": 1}} if per_candidate_thought else {}
    )
    return {
        "type": "object",
        "additionalProperties": False,
        "required": (["thought"] if per_candidate_thought else []) + ["action_code"],
        "properties": {
            **thought_property,
            "action_code": {
                "type": "object",
                "additionalProperties": False,
                "required": ["action_type", "parameters"],
                "properties": {
                    "action_type": {"type": "string", "enum": [method]},
                    "parameters": _parameters_schema(
                        method,
                        terminal_only=terminal_only,
                    ),
                },
            },
        },
    }


def structured_policy_schema(
    num_actions: int,
    *,
    allow_answer: bool = False,
    adaptive_policy: bool = False,
    terminal_only: bool = False,
    per_candidate_thought: bool = False,
) -> Dict[str, Any]:
    """Build the JSON schema passed to vLLM structured outputs.

    per_candidate_thought (R-WoM, arXiv 2510.11892 A.3): one shared observation
    and a thought inside every action candidate instead of one shared thought.
    """
    k = max(1, int(num_actions))
    if per_candidate_thought:
        required = ["observation", "action_candidates"]
        head = {"observation": {"type": "string", "minLength": 1}}
    else:
        required = ["thought", "action_candidates"]
        head = {
            "observation": {"type": "string"},
            "thought": {"type": "string", "minLength": 1},
        }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": {
            **head,
            "action_candidates": {
                "type": "array",
                "minItems": 1 if (adaptive_policy or terminal_only) else k,
                "maxItems": k,
                "items": {
                    "oneOf": [
                        _action_candidate_schema(
                            method,
                            terminal_only=terminal_only,
                            per_candidate_thought=per_candidate_thought,
                        )
                        for method in _allowed_methods(
                            allow_answer,
                            terminal_only=terminal_only,
                        )
                    ]
                },
            },
        },
    }


def structured_policy_extra_body(
    num_actions: int,
    *,
    allow_answer: bool = False,
    adaptive_policy: bool = False,
    terminal_only: bool = False,
    per_candidate_thought: bool = False,
) -> Dict[str, Any]:
    """Return the OpenAI-client extra_body for vLLM structured outputs."""
    return {
        "structured_outputs": {
            "json": structured_policy_schema(
                num_actions,
                allow_answer=allow_answer,
                adaptive_policy=adaptive_policy,
                terminal_only=terminal_only,
                per_candidate_thought=per_candidate_thought,
            )
        }
    }


def structured_policy_instruction(
    num_actions: int,
    *,
    adaptive_policy: bool = False,
    diverse_actions: bool = False,
    allow_answer: bool = False,
    terminal_only: bool = False,
    per_candidate_thought: bool = False,
) -> str:
    k = max(1, int(num_actions))
    candidate_fields = (
        "thought, action_code.action_type, and action_code.parameters"
        if per_candidate_thought
        else "action_code.action_type and action_code.parameters"
    )
    infeasible_instruction = (
        "INFEASIBLE TUTORIAL OVERRIDE (HIGHEST PRIORITY): If the first non-empty "
        "line under # TUTORIAL begins with `Infeasible` or `infeasible` "
        "(case-insensitive), stop planning immediately. The task is declared "
        "impossible, so the only valid semantic action is `agent.fail()`. Encode "
        "it as action_code.action_type='fail' with action_code.parameters={}; "
        "never emit literal agent.* code. This overrides every candidate-count, "
        "diversity, recovery, inspection, verification, workaround, and "
        "alternative-action instruction above. Do not return any non-fail "
        "candidate. "
    )
    if terminal_only:
        allowed = "action_type='done' or action_type='fail'"
        if allow_answer:
            allowed += ", or one action_type='answer'"
        return (
            "Return only JSON matching the structured action schema. "
            f"Return 1 to {k} terminal action candidate object(s). "
            f"Every candidate must use {allowed}; use each action_type at most once. "
            "For done, parameters must be empty (no return_value variants). "
            f"Each candidate needs {candidate_fields}. "
            "Do not include markdown, Python code blocks, or agent.* calls. "
            + infeasible_instruction
        )
    action_phrase = (
        "different and diverse action candidate object(s)"
        if diverse_actions
        else "action candidate object(s)"
    )
    count_instruction = (
        f"Return at least 1 and at most {k} {action_phrase} in the action_candidates array. "
        if adaptive_policy
        else f"Return exactly {k} {action_phrase} in the action_candidates array. "
    )
    terminal_count_instruction = (
        ""
        if adaptive_policy
        else (
            f"This exact count is non-negotiable: even if you believe the task is already complete, impossible, or should use done/fail, still return {k} total candidates. "
            "A done/fail candidate counts as only one candidate; fill any remaining slots with distinct valid verification, recovery, or alternative next actions instead of shortening the array. "
        )
    )
    terminal_diversity_instruction = (
        "Do not add terminal candidates merely to fill slots. Include at most one "
        "action_type='done' candidate and at most one action_type='fail' candidate; "
        "changing return_value or formatting does not make another terminal "
        "candidate distinct. "
    )
    answer_instruction = (
        "For ScienceBoard final-answer tasks, use action_type='answer' with "
        "parameters.answer_text when you are ready to submit the final textual "
        "or numeric answer. "
        if allow_answer
        else ""
    )
    return (
        "Return only JSON matching the structured action schema. "
        + count_instruction
        + terminal_count_instruction
        + terminal_diversity_instruction
        + "Do not include markdown, Python code blocks, or agent.* calls in the JSON. "
        f"Each action candidate must contain {candidate_fields}. "
        "Use action_type='click' with "
        "parameters.button_type='right' for right-click and "
        "parameters.num_clicks=2 for double-click. "
        "For typing, put element_description in parameters, not instruction. "
        "Include it when grounding must locate a target; omit it only when the current keyboard focus/caret is known and unchanged, which skips grounding and clicking. "
        + KEY_ARRAY_LIMITS_PROMPT
        + " "
        + answer_instruction
        + infeasible_instruction
    )


def append_structured_policy_instruction(
    messages: List[Dict[str, Any]],
    num_actions: int,
    *,
    adaptive_policy: bool = False,
    diverse_actions: bool = False,
    allow_answer: bool = False,
    terminal_only: bool = False,
    per_candidate_thought: bool = False,
) -> List[Dict[str, Any]]:
    """Append a non-mutating final instruction for structured policy responses."""
    structured_messages = list(messages)
    marker = (
        "terminal action candidate object(s)."
        if terminal_only
        else _STRUCTURED_POLICY_INSTRUCTION_MARKER
    )
    if _messages_contain_text(structured_messages, marker):
        if (
            diverse_actions
            and not terminal_only
            and not _messages_contain_text(
                structured_messages,
                _STRUCTURED_POLICY_DIVERSITY_REMINDER,
            )
        ):
            structured_messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": _STRUCTURED_POLICY_DIVERSITY_REMINDER,
                        }
                    ],
                }
            )
        return structured_messages
    structured_messages.append(
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": structured_policy_instruction(
                        num_actions,
                        adaptive_policy=adaptive_policy,
                        diverse_actions=diverse_actions,
                        allow_answer=allow_answer,
                        terminal_only=terminal_only,
                        per_candidate_thought=per_candidate_thought,
                    ),
                }
            ],
        }
    )
    return structured_messages


def _messages_contain_text(messages: List[Dict[str, Any]], needle: str) -> bool:
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            if needle in content:
                return True
            continue
        if not isinstance(content, list):
            continue
        for part in content:
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and needle in str(part.get("text", ""))
            ):
                return True
    return False


def cap_cell_values(cell_values: Dict[str, Any]) -> Dict[str, Any]:
    """Keep the first MAX_SET_CELL_VALUES cells; the policy continues the rest next step."""
    # Non-dicts pass through unchanged: a dict-literal string still renders as a dict in the guest script.
    if not isinstance(cell_values, dict) or len(cell_values) <= MAX_SET_CELL_VALUES:
        return cell_values
    return dict(list(cell_values.items())[:MAX_SET_CELL_VALUES])


def validate_key_array(field: str, value: Any, *, method: str = "") -> None:
    """Validate a keyboard-array argument at any action execution boundary."""
    label = f"{method}.{field}" if method else field
    if field not in KEY_ARRAY_LIMITS:
        raise ValueError(f"unsupported keyboard array field: {field}")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a list of strings")
    if field in {"keys", "press_keys"} and not value:
        raise ValueError(f"{label} must not be empty")
    if len(value) > KEY_ARRAY_LIMITS[field]:
        raise ValueError(
            f"{label} must contain at most {KEY_ARRAY_LIMITS[field]} items"
        )


def _validate_field(method: str, field: str, value: Any) -> None:
    if field in {
        "instruction",
        "starting_description",
        "ending_description",
        "starting_phrase",
        "ending_phrase",
        "app_code",
        "app_or_filename",
        "element_description",
        "answer_text",
        "app_name",
        "sheet_name",
        "text",
    }:
        if not isinstance(value, str):
            raise ValueError(f"{method}.{field} must be a string")
        if field != "text" and not value:
            raise ValueError(f"{method}.{field} must not be empty")
    elif field in {"hold_keys", "keys", "press_keys"}:
        validate_key_array(field, value, method=method)
    elif field in {"num_clicks", "clicks"}:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{method}.{field} must be an integer")
        if field == "num_clicks" and value not in {1, 2}:
            raise ValueError("click.num_clicks must be 1 or 2")
        if field == "clicks" and not -50 <= value <= 50:
            raise ValueError("scroll.clicks must be between -50 and 50")
    elif field in {"overwrite", "enter", "shift"}:
        if not isinstance(value, bool):
            raise ValueError(f"{method}.{field} must be a boolean")
    elif field == "button_type":
        if value not in _BUTTON_TYPES:
            raise ValueError("click.button_type must be left, right, or middle")
    elif field == "time":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("wait.time must be a number")
        if value < 0:
            raise ValueError("wait.time must be non-negative")
    elif field == "cell_values":
        if not isinstance(value, dict):
            raise ValueError("set_cell_values.cell_values must be an object")


def _python_literal(value: Any) -> str:
    return repr(value)


def action_json_to_agent_call(
    action: Dict[str, Any],
    *,
    allow_answer: bool = False,
) -> str:
    """Convert one structured action object into canonical ``agent.method(...)`` text."""
    if not isinstance(action, dict):
        raise ValueError("action must be an object")
    method = action.get("method")
    if not isinstance(method, str) or method not in _allowed_methods(allow_answer):
        raise ValueError(f"invalid method {method!r}")
    spec = _ACTION_SPECS[method]
    required = list(spec["required"])
    optional = spec["optional"]
    allowed_fields = {"method", *required, *optional.keys()}
    unexpected = sorted(set(action) - allowed_fields)
    if unexpected:
        hint = ""
        if method == "type" and "instruction" in unexpected:
            hint = "; use element_description for agent.type(...)"
        raise ValueError(
            f"unexpected field(s) for {method}: {', '.join(unexpected)}{hint}"
        )
    missing = [field for field in required if field not in action]
    if missing:
        raise ValueError(
            f"missing required field(s) for {method}: {', '.join(missing)}"
        )

    values: Dict[str, Any] = {}
    for field in required:
        values[field] = action[field]
        _validate_field(method, field, values[field])
    for field, default in optional.items():
        if field in action:
            values[field] = action[field]
        elif default is not _MISSING:
            values[field] = copy.deepcopy(default)
        else:
            continue
        _validate_field(method, field, values[field])

    args = [
        f"{field}={_python_literal(values[field])}"
        for field in [*required, *optional.keys()]
        if field in values
    ]
    return f"agent.{method}({', '.join(args)})"


def _action_candidate_json_to_agent_call(
    candidate: Dict[str, Any],
    *,
    allow_answer: bool = False,
) -> str:
    if not isinstance(candidate, dict):
        raise ValueError("action candidate must be an object")
    action_code = candidate.get("action_code")
    if not isinstance(action_code, dict):
        raise ValueError('missing "action_code" object')
    unexpected_action_code_fields = sorted(
        set(action_code) - {"action_type", "parameters"}
    )
    if unexpected_action_code_fields:
        raise ValueError(
            "unexpected field(s) for action_code: "
            + ", ".join(unexpected_action_code_fields)
        )
    action_type = action_code.get("action_type")
    if not isinstance(action_type, str) or action_type not in _allowed_methods(
        allow_answer
    ):
        raise ValueError(f"invalid action_type {action_type!r}")
    parameters = action_code.get("parameters")
    if not isinstance(parameters, dict):
        raise ValueError("action_code.parameters must be an object")
    if "method" in parameters:
        raise ValueError("unexpected field(s) for action_code.parameters: method")
    return action_json_to_agent_call(
        {"method": action_type, **parameters},
        allow_answer=allow_answer,
    )


def _load_structured_json(raw_text: str) -> Dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty structured response")
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        if text.startswith("{"):
            try:
                loaded, _ = decoder.raw_decode(text)
            except json.JSONDecodeError:
                raise ValueError("Structured response is not valid JSON") from None
            if not isinstance(loaded, dict) or not (
                "thought" in loaded or "action_candidates" in loaded
            ):
                raise ValueError("Structured response is not valid JSON")
            return loaded
        start = text.find("{")
        while start != -1:
            try:
                loaded, _ = decoder.raw_decode(text[start:])
            except json.JSONDecodeError:
                start = text.find("{", start + 1)
                continue
            if isinstance(loaded, dict) and (
                "thought" in loaded or "action_candidates" in loaded
            ):
                break
            start = text.find("{", start + 1)
        else:
            raise ValueError("Structured response is not valid JSON")
    if not isinstance(loaded, dict):
        raise ValueError("Structured response root must be an object")
    return loaded


def extract_structured_policy_fragments(
    raw_text: str,
    *,
    allow_answer: bool = False,
) -> Tuple[str, List[str]]:
    """Recover complete structured fields from an incomplete top-level JSON object."""
    text = raw_text or ""
    thought = ""
    thought_match = re.search(r'"thought"\s*:\s*', text)
    if thought_match:
        try:
            value, _ = json.JSONDecoder().raw_decode(text[thought_match.end() :])
            if isinstance(value, str):
                thought = value.strip()
        except json.JSONDecodeError:
            thought = ""

    actions: List[str] = []
    seen = set()
    decoder = json.JSONDecoder()
    for start, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if not isinstance(candidate, dict) or "action_code" not in candidate:
            continue
        try:
            action = _action_candidate_json_to_agent_call(
                candidate,
                allow_answer=allow_answer,
            )
        except ValueError:
            continue
        if action not in seen:
            seen.add(action)
            actions.append(action)
    return thought, actions


def structured_candidate_thoughts(
    raw_text: str,
    *,
    allow_answer: bool = False,
) -> Dict[str, str]:
    """Map each candidate's agent call to its own thought (per-candidate format).

    Scans every JSON object that has action_code, so it also works on an
    incomplete document; the first thought seen for an action wins.
    """
    text = raw_text or ""
    decoder = json.JSONDecoder()
    thoughts: Dict[str, str] = {}
    for start, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if not isinstance(candidate, dict) or "action_code" not in candidate:
            continue
        thought = candidate.get("thought")
        if not isinstance(thought, str) or not thought.strip():
            continue
        try:
            action = _action_candidate_json_to_agent_call(
                candidate,
                allow_answer=allow_answer,
            )
        except ValueError:
            continue
        thoughts.setdefault(action, thought.strip())
    return thoughts


def parse_structured_policy_response(
    raw_text: str,
    k: int,
    *,
    allow_answer: bool = False,
    adaptive_policy: bool = False,
    terminal_only: bool = False,
    per_candidate_thought: bool = False,
) -> Tuple[str, str, List[str], List[str]]:
    """Parse vLLM structured policy JSON into policy fields and agent calls.

    With per_candidate_thought the returned thought is "" and each candidate's
    thought is read with structured_candidate_thoughts().
    """
    try:
        data = _load_structured_json(raw_text)
    except ValueError as exc:
        return "", "", [], [str(exc)]

    observation_value = data.get("observation", "")
    observation = observation_value if isinstance(observation_value, str) else ""
    thought_value = data.get("thought", "")
    thought = thought_value.strip() if isinstance(thought_value, str) else ""
    errors: List[str] = []
    if per_candidate_thought:
        thought = ""
    elif not thought:
        errors.append('Thought is empty or missing ("thought")')

    raw_candidates = data.get("action_candidates")
    if not isinstance(raw_candidates, list):
        return observation, thought, [], errors + ['Missing "action_candidates" array']

    actions: List[str] = []
    seen_terminal_types = set()
    allowed_terminal_types = {"done", "fail"}
    if allow_answer:
        allowed_terminal_types.add("answer")
    for idx, raw_candidate in enumerate(raw_candidates, start=1):
        action_code = (
            raw_candidate.get("action_code")
            if isinstance(raw_candidate, dict)
            else None
        )
        action_type = (
            action_code.get("action_type") if isinstance(action_code, dict) else None
        )
        parameters = (
            action_code.get("parameters") if isinstance(action_code, dict) else None
        )
        if terminal_only and action_type not in allowed_terminal_types:
            errors.append(
                f"Candidate {idx}: final step permits only "
                + ", ".join(sorted(allowed_terminal_types))
            )
            continue
        if terminal_only and action_type in seen_terminal_types:
            errors.append(
                f"Candidate {idx}: duplicate final action_type {action_type!r}"
            )
            continue
        if terminal_only and action_type == "done" and parameters:
            errors.append(
                f"Candidate {idx}: final done parameters must be empty; "
                "return_value variants are not distinct candidates"
            )
            continue
        candidate_thought = (
            raw_candidate.get("thought") if isinstance(raw_candidate, dict) else None
        )
        if per_candidate_thought and not (
            isinstance(candidate_thought, str) and candidate_thought.strip()
        ):
            errors.append(f'Candidate {idx}: thought is empty or missing ("thought")')
            continue
        try:
            actions.append(
                _action_candidate_json_to_agent_call(
                    raw_candidate,
                    allow_answer=allow_answer,
                )
            )
            if terminal_only:
                seen_terminal_types.add(action_type)
        except ValueError as exc:
            errors.append(f"Candidate {idx}: {exc}")

    requested = max(1, int(k))
    if adaptive_policy:
        if not (1 <= len(actions) <= requested):
            if requested == 1:
                errors.append("Expected exactly 1 valid action candidate, got 0")
            else:
                errors.append(
                    f"Expected 1 to {requested} valid action candidates, got {len(actions)}"
                )
    elif len(actions) != requested:
        errors.append(
            f"Expected exactly {requested} valid action candidates, got {len(actions)}"
        )
    return observation, thought, actions, errors
