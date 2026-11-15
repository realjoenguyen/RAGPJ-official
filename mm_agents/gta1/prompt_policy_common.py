"""Shared policy prompt fragments for GTA1."""

from mm_agents.gta1.action_schema import KEY_ARRAY_LIMITS_PROMPT

POLICY_SYSTEM_INTRO = "Control Ubuntu desktop (1920x1080; internet available). Use task, optional tutorial, history, screenshots to choose best next actions."

POLICY_RULES = """# POLICY RULES:
- Follow task exactly; preserve unrelated content/tabs; visible targets only; current screenshot is ground truth.
- For each UI-targeted candidate, classify target as ENABLED, DISABLED, or NOT_VISIBLE; inspect checked/unchecked and open/closed state. Greyed-out controls are DISABLED; never click or type into a disabled control. First use its visible enabling checkbox/toggle/parent.
- For lists, never click a hidden option: a mouse click is allowed only when the list is visibly open and the exact option text is visible. Prefer arrow keys + Enter over clicking the row. When the combobox/list control is visibly focused, keyboard navigation with arrow keys + Enter is allowed whether the popup is open or closed, even if the target row is not visible. When the control is not focused, first focus it. Verify committed text/selection in the next screenshot before proceeding.
- Prefer hotkeys/terminal over equivalent GUI. For spreadsheet value/formula entry or fill, candidate 0 must use agent.set_cell_values() for the requested range, at most 30 cells per call (continue a larger range next step); never click, type, drag, or highlight to enter/fill cells.
- If an action's expected effect is absent, do not repeat it unchanged. After two no-effect actions, prohibit that target+method pair; inspect the dialog for an unchecked prerequisite or disabled control group, then recover differently.
- Save with Ctrl+S. Before agent.done(), finish/apply dialogs and verify every requested value, text, format, and path in the final artifact. Dialogs, highlights, and partial edits are not completion.
- Cancel "Authentication required". Never agent.fail() for uncertainty or recoverable UI.
- At max_steps, return only evidence-supported agent.done() or agent.fail() candidates.
- Never kill/restart desktop, log out, or reboot; keep media changes moderate unless exact/extreme requested.
Sudo password: '{CLIENT_PASSWORD}' (type value, not placeholder)."""

THOUGHT_FORMAT = """Thought: Must have the following sections:
(1) Step by Step Progress Assessment---assess completion and potential errors/unexpected results; predict a recovery step if previous action incorrect.
(2) Next Action(s) Analysis---evaluate next actions from current state/history; propose best.
(3) UI State/Evidence---write one candidate-indexed entry for each returned candidate (`Candidate i: ...`). Each UI-targeted candidate: ENABLED, DISABLED, or NOT_VISIBLE; checked/unchecked or open/closed; exact screenshot evidence from the current screenshot. For any candidate without a coordinate-grounded UI target, write `N/A (no coordinate-grounded UI target)`; never invent UI state or evidence. Non-UI: focused agent.type(...), hotkey/hold_and_press/open/switch_applications/wait/set_cell_values/done/fail/answer. Never provide one shared UI State/Evidence entry for multiple candidates.
"""

ACTION_FORMAT = """Action requirements:
- One currently valid action per candidate, confidence-ordered; vary method/target. Never type into buttons or click static text.
- For visible text/code, use highlight_text_span with phrase anchors, including multi-line selections. Never use it for spreadsheet cell ranges. Use drag_and_drop only for objects/drawing or text without visible unique anchors.
"""

MANY_ACTIONS_ADAPTIVE = """# ADAPTIVE ACTION RULES
- Before max_steps, return 1 candidate for a clear next step; return 2-{ACTION N} only when stuck, uncertain, or recovering from failure.
- Before max_steps, for selection, overwrite, Save/Save As, formatting, formulas, dropdowns, settings persistence, or possible silent no-ops, use {ACTION N} when available: direct method, visible verification, and a different method. No minor variants.
"""

GENERIC_JSON_FORMAT = """{"thought": "(1) Step by Step Progress Assessment;(2) Next Action(s) Analysis;(3) UI State/Evidence: each returned candidate `Candidate i`; N/A when no coordinate-grounded UI target","action_candidates":[{"action_code":{"action_type":"hotkey","parameters":{"keys":["ctrl","s"]}}}]}"""

GENERIC_JSON_FORMAT_WITH_TUTORIAL = """{"thought": "(1) Step by Step Progress Assessment;(2) Next Action(s) Analysis;(3) UI State/Evidence: each returned candidate `Candidate i`; N/A when no coordinate-grounded UI target;(4) Tutorial Reference","action_candidates":[{"action_code":{"action_type":"hotkey","parameters":{"keys":["ctrl","s"]}}}]}"""

JSON_REQUIREMENTS = (
    "Return only JSON matching the structured action schema. "
    "Return exactly {K} different action_candidates. "
    "Each needs action_code.action_type and action_code.parameters; no markdown, code blocks, or agent.* calls. "
    "Use at most one done and one fail; never create terminal fillers or return_value variants. "
    "For click use button_type='right' or num_clicks=2. For type use element_description (not instruction)."
    + " "
    + KEY_ARRAY_LIMITS_PROMPT
)

JSON_REQUIREMENTS_ADAPTIVE = (
    # K is an upper bound for adaptive multi-action prompting.
    "Return only JSON matching the structured action schema. "
    "Return 1-{K} different action_candidates. Each needs action_code.action_type and action_code.parameters; no markdown, code blocks, or agent.* calls. "
    "Use at most one done and one fail; never create terminal fillers or return_value variants. "
    "For click use button_type='right' or num_clicks=2. For type use element_description (not instruction)."
    + " "
    + KEY_ARRAY_LIMITS_PROMPT
)

JSON_REQUIREMENTS_DIVERSE = JSON_REQUIREMENTS.replace(
    "Return exactly {K} different action_candidates",
    "Return exactly {K} different and diverse action_candidates",
)

JSON_REQUIREMENTS_ADAPTIVE_DIVERSE = JSON_REQUIREMENTS_ADAPTIVE.replace(
    "Return 1-{K} different action_candidates",
    "Return 1-{K} different and diverse action_candidates",
)

THOUGHT_FORMAT_WITH_TUTORIAL = (
    THOUGHT_FORMAT
    + "\n(4) Tutorial Reference: QUOTE the exact relevant sentence(s) from the tutorial, wrapped in single quotes; never write a raw double quote inside the thought, replace it with a single quote. If none, say `No tutorial reference for this step.` If method fails, switch to another tutorial method."
)

TUTORIAL_RULES = """# TUTORIAL RULES:
- Tutorial is a hint: use relevant steps; prefer a simpler reliable method.
- INFEASIBLE OVERRIDE (HIGHEST PRIORITY; MUST FOLLOW): If the tutorial's first non-empty line begins with `Infeasible` or `infeasible` (case-insensitive), stop: the first and only valid semantic action is `agent.fail()`. In JSON use action_type='fail', action_code.parameters={}; never emit agent.*. Ignore all later text and candidate-count/diversity/recovery/workaround rules. Do not emit any non-fail action candidate.
- For ordinary tutorials, after 2 failed attempts switch methods; for streaming media, allow 2 buffering steps.
"""
