"""
Response parser component for GTA1 Agent.
Handles parsing of policy responses to extract code, thoughts, and observations.
"""

import json
import re
import logging
from typing import Dict, List, Optional, Tuple

from mm_agents.gta1.utils.parsing_utils import (
    compact_error_preview,
    extract_first_agent_function,
    fix_quotes_in_function_string,
)

logger = logging.getLogger("desktopenv.agent")

_DONE_ACTION_RE = re.compile(r"^\s*agent\.done\s*\(", re.IGNORECASE)

_BASE_ALLOWED_AGENT_METHODS = {
    "answer",
    "click",
    "done",
    "drag_and_drop",
    "fail",
    "highlight_text_span",
    "hover",
    "hold_and_press",
    "hotkey",
    "open",
    "scroll",
    "set_cell_values",
    "switch_applications",
    "type",
    "wait",
}


def is_done_selection_candidate(candidate: Optional[str]) -> bool:
    """Return whether a judge candidate's selected action is ``agent.done``."""
    candidate_text = candidate if isinstance(candidate, str) else str(candidate or "")
    action = extract_first_agent_function(candidate_text) or candidate_text
    return bool(_DONE_ACTION_RE.match(action))


def _allowed_agent_methods(allow_answer: bool = False) -> set[str]:
    methods = set(_BASE_ALLOWED_AGENT_METHODS)
    if not allow_answer:
        methods.remove("answer")
    return methods


class ResponseParser:
    """Parser for extracting structured information from policy LLM responses."""

    def __init__(
        self,
        dummy_agent=None,
        logger_instance=None,
        allow_answer: bool = False,
    ):
        """Initialize ResponseParser.

        Args:
            dummy_agent: DummyAgent instance for coordinate assignment validation (optional).
            logger_instance: Logger instance (optional, defaults to module logger).
        """
        self.dummy_agent = dummy_agent
        self.logger = logger_instance or logger
        self._allowed_agent_methods = _allowed_agent_methods(allow_answer)

    def parse_code_from_policy_response(self, input_string: str) -> List[str]:
        """Extract agent action code from planner response.

        Args:
            input_string: Raw planner response string.

        Returns:
            List of code strings extracted from the response.
        """
        codes = []
        input_string = input_string or ""

        # First, try to extract code from triple backticks (preferred format)
        pattern = r"```(?:\w+\s+)?(.*?)```"
        matches = re.findall(pattern, input_string, re.DOTALL)
        for match in matches:
            match = (match or "").strip()
            if match:
                codes.append(match)

        # If no code blocks found, capture everything after "Action:" to the end
        # Let extract_first_agent_function do the proper parsing (handles nested quotes/parentheses)
        if not codes:
            # Capture everything after "Action:" - extract_first_agent_function will parse it correctly
            pattern = r"Action:\s*([\s\S]+)"
            match = re.search(pattern, input_string, re.IGNORECASE)
            if match:
                content = (match.group(1) or "").strip()
                if content:
                    # Return the full content - extract_first_agent_function will handle parsing
                    # This avoids regex issues with nested parentheses/quotes in strings
                    codes.append(content)

        return codes

    def parse_observation_caption_from_policy_response(self, input_string: str) -> str:
        """Extract observation caption from planner response.

        Args:
            input_string: Raw planner response string.

        Returns:
            Observation caption text, or empty string if not found.
        """
        input_string = input_string or ""
        xml_match = re.search(
            r"<observation>\s*([\s\S]*?)\s*</observation>",
            input_string,
            re.IGNORECASE,
        )
        if xml_match:
            content = (xml_match.group(1) or "").strip()
            if content:
                return content

        # Capture everything from "Observation:" to "Reflection:" or "Thought:" (Reflection is optional)
        for end_marker in ["Reflection:", "Thought:"]:
            pattern = r"Observation:\s*([\s\S]*?)\n.*?" + re.escape(end_marker)
            match = re.search(pattern, input_string, re.IGNORECASE)
            if match:
                content = (match.group(1) or "").strip()
                if content:
                    return content
        return ""

    def parse_thought_from_policy_response(self, input_string: str) -> str:
        """Extract thought from planner response.

        In thinking mode, extracts from <think> tags first.
        Falls back to Thought: field parsing.

        Args:
            input_string: Raw planner response string.

        Returns:
            Thought text, or empty string if not found.
        """
        input_string = input_string or ""
        xml_match = re.search(
            r"<thought>\s*([\s\S]*?)\s*</thought>",
            input_string,
            re.IGNORECASE,
        )
        if xml_match:
            content = (xml_match.group(1) or "").strip()
            if content:
                return content

        # Capture everything from "Thought:" to "Action:"
        pattern = r"Thought:\s*([\s\S]*?)\n.*?Action:"
        match = re.search(pattern, input_string, re.IGNORECASE)
        if match:
            content = (match.group(1) or "").strip()
            if content:
                return content

        # Fallback: if Action is not present, stop at code block
        pattern = r"Thought:\s*([\s\S]*?)\n```"
        match = re.search(pattern, input_string, re.IGNORECASE)
        if match:
            content = (match.group(1) or "").strip()
            if content:
                return content

        return ""

    def _validate_coordinate_assignment(
        self,
        policy_response: str,
        verbose: bool,
    ) -> Tuple[bool, str]:
        if self.dummy_agent is None:
            return True, ""
        try:
            self.dummy_agent.assign_coordinates(policy_response, {"screenshot": None})
            return True, ""
        except Exception as exc:
            err_preview = compact_error_preview(str(exc), max_len=240)
            response_preview = compact_error_preview(policy_response, max_len=300)
            if verbose and self.logger:
                self.logger.error(
                    "Failed to extract code from response. Error: %s. Response preview: %r",
                    err_preview,
                    response_preview,
                )
            message = (
                "Failed to extract code from response: "
                f"{err_preview}. Response preview: {response_preview!r}"
            )
            return False, message

    def _normalize_test_code(self, test_code: str) -> str:
        normalized = (test_code or "").strip()
        if normalized.startswith("python"):
            normalized = normalized[len("python") :].strip()
        normalized = fix_quotes_in_function_string(normalized)
        if normalized.startswith("agent."):
            normalized = "self.dummy_agent." + normalized[len("agent.") :]
        return normalized

    def _extract_tool_name(self, test_code: str) -> Optional[str]:
        tool_match = re.match(
            r"^\s*(?:agent|self\.dummy_agent)\.([a-zA-Z_]\w*)\s*\(",
            test_code,
        )
        return tool_match.group(1) if tool_match else None

    def _validate_tool_name(self, tool_name: Optional[str]) -> Tuple[bool, str]:
        if tool_name and tool_name in self._allowed_agent_methods:
            return True, ""
        allowed = ", ".join(sorted(self._allowed_agent_methods))
        hint = ""
        if tool_name in {
            "insert_column_at_position",
            "insert_row_at_position",
            "set_cell_value",
        }:
            hint = (
                " For spreadsheet edits, use agent.set_cell_values(...) "
                "or valid UI actions (click/hotkey/type)."
            )
        message = (
            f"Invalid agent method: agent.{tool_name if tool_name else '<unknown>'}(...). "
            f"Allowed methods: {allowed}.{hint}"
        )
        return False, message

    def _extract_validated_test_code(
        self,
        policy_response: str,
    ) -> Tuple[bool, str, str]:
        codes = self.parse_code_from_policy_response(policy_response)
        test_code = extract_first_agent_function("\n".join(codes))
        if test_code is None:
            # Backtick blocks had no agent call (e.g. model wrapped Python code in
            # backticks but described the action in plain text). Scan the full response.
            test_code = extract_first_agent_function(policy_response)
        if test_code is None:
            return False, "", f"There is no valid code in the response. Code={codes}"
        normalized = self._normalize_test_code(test_code)
        tool_name = self._extract_tool_name(normalized)
        is_valid_tool, error_message = self._validate_tool_name(tool_name)
        if not is_valid_tool:
            return False, "", error_message
        return True, normalized, ""

    def _eval_test_code(
        self,
        test_code: str,
        policy_response: str,
        verbose: bool,
    ) -> Tuple[bool, str]:
        try:
            eval(test_code, {"self": self})
            return True, ""
        except Exception as exc:
            response_preview = compact_error_preview(policy_response, max_len=300)
            err_preview = compact_error_preview(str(exc), max_len=240)
            code_preview = compact_error_preview(test_code, max_len=180).replace(
                "self.dummy_agent.",
                "agent.",
            )
            if verbose and self.logger:
                self.logger.warning(
                    "Invalid code: %s. Error: %s. Response preview: %r",
                    code_preview,
                    err_preview,
                    response_preview,
                )
            return False, f"Invalid code: {code_preview}. Error: {err_preview}"

    def _validate_thought(
        self,
        policy_response: str,
        verbose: bool,
    ) -> Tuple[bool, str]:
        thought = self.parse_thought_from_policy_response(policy_response)
        if thought != "":
            return True, ""
        if verbose and self.logger:
            self.logger.warning(
                "Thought is empty: response preview: %r",
                compact_error_preview(policy_response, max_len=300),
            )
        return False, "Thought is empty"

    def isvalid(
        self,
        policy_response: str,
        verbose: bool = True,
    ) -> Tuple[bool, str]:
        """Validate policy response format.

        Checks:
        1. Code can be extracted and assigned coordinates
        2. Code contains valid agent function call
        3. Thought is present and non-empty

        Args:
            policy_response: Raw policy response string to validate.
            verbose: Whether to log validation errors.

        Returns:
            Tuple of (is_valid, error_message). If valid, error_message is empty string.
        """
        policy_response = policy_response or ""
        is_valid, error_message = self._validate_coordinate_assignment(
            policy_response,
            verbose,
        )
        if not is_valid:
            return False, error_message
        is_valid, test_code, error_message = self._extract_validated_test_code(
            policy_response
        )
        if not is_valid:
            return False, error_message
        is_valid, error_message = self._eval_test_code(
            test_code,
            policy_response,
            verbose,
        )
        if not is_valid:
            return False, error_message
        return self._validate_thought(policy_response, verbose)


def extract_answer_from_response(response: str, num_candidates: int) -> Dict:
    """Return the top-ranked candidate from a ranking judge response."""
    ranking, thought = extract_ranking_from_response(response, num_candidates)
    return {"index": ranking[0], "explaining": thought, "ranking": ranking}


def _parse_ranking_array(candidate: str, num_candidates: int) -> Optional[List[int]]:
    """Parse a string like '1, 0, 2' or '[1, 0, 2]' into a list of ints; return None if invalid."""
    candidate = candidate.strip().strip("[]")
    parts = [p.strip() for p in candidate.split(",") if p.strip()]
    if len(parts) != num_candidates:
        return None
    try:
        idxs = [int(p) for p in parts]
    except ValueError:
        return None
    if set(idxs) != set(range(num_candidates)):
        return None
    return idxs


def extract_ranking_from_response(
    response: str, num_candidates: int, label: str = "judge"
) -> Tuple[List[int], str]:
    """Parse a {"ranking": [...], "thought": ...} judge response.

    Shared by the R-WoM, GT-rollout, and GTA1 judges so all three accept the
    same output contract. Returns (ranking, thought); raises ValueError.
    """
    thought = ""
    error_reasons: List[str] = []

    def _build_thought(data: dict) -> str:
        t = (data.get("thought") or "").strip()
        return t

    def _try_parse(data: dict) -> Optional[Tuple[List[int], str]]:
        ranking = data.get("ranking")
        t = _build_thought(data)
        if isinstance(ranking, list) and len(ranking) == num_candidates:
            idxs = [int(x) for x in ranking if isinstance(x, (int, float))]
            if len(idxs) == num_candidates and set(idxs) == set(range(num_candidates)):
                return (idxs, t)
        return None

    # Try ```json ... ``` first
    json_block = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", response)
    if json_block:
        raw_block = json_block.group(1).strip()
        try:
            data = json.loads(raw_block)
            thought = _build_thought(data)
            result = _try_parse(data)
            if result:
                return result
            ranking = data.get("ranking")
            error_reasons.append(
                f"json fenced block had invalid ranking: {type(ranking).__name__} {ranking!r}"
            )
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            error_reasons.append(f"json fenced block decode error: {e}")
    # Try raw JSON object (may fail if "thought" contains unescaped quotes or is truncated)
    obj_match = re.search(r"\{[\s\S]*?\"ranking\"[\s\S]*?\}", response)
    if obj_match:
        raw_obj = obj_match.group(0)
        try:
            data = json.loads(raw_obj)
            thought = _build_thought(data)
            result = _try_parse(data)
            if result:
                return result
            ranking = data.get("ranking")
            error_reasons.append(
                f"raw json object had invalid ranking: {type(ranking).__name__} {ranking!r}"
            )
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            error_reasons.append(f"raw json object decode error: {e}")

    # Fallback: extract only "ranking": [a, b, c] with regex so we don't depend on full JSON
    # (thought field often breaks due to unescaped quotes in commands like find . -name "*.php")
    ranking_arr_match = re.search(
        r'"ranking"\s*:\s*\[([^\]]+)\]',
        response,
    )
    if ranking_arr_match:
        idxs = _parse_ranking_array(ranking_arr_match.group(1), num_candidates)
        if idxs is not None:
            logger.info(
                "%s: recovered ranking from regex fallback (full JSON was invalid).", label
            )
            return (idxs, thought)

    if not error_reasons:
        error_reasons.append('no JSON block with a valid "ranking" field was found')

    preview = (response or "").strip().replace("\r", " ").replace("\n", " ")
    if len(preview) > 400:
        preview = preview[:400] + "…"
    error_message = (
        f"Error: could not parse ranking from {label} response. Reasons: "
        + "; ".join(error_reasons)
        + f". Raw response (truncated): {preview}"
    )
    logger.warning(error_message)
    # Surface this as an explicit error so callers can fail the step
    # instead of silently defaulting to the first candidate.
    raise ValueError(error_message)
