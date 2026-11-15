"""Shared evaluation criteria and rules for GTA1 judges."""

from mm_agents.gta1.prompt_evidence_verification import (
    EVIDENCE_FIRST_VERIFICATION_RULES,
)

JUDGE_CRITERIA_AND_RULES = """
# EVALUATION CRITERIA:
Screenshots are ground truth; tutorials are guidance unless they start with 'Infeasible'.
1. Feasibility - Target must be visible now; after-screenshots/rollouts must prove the action worked.
2. Exactness - Advance the task without extra steps.
3. Effectiveness - Make visible progress toward the final state.
4. Completion - Use agent.done() only when already complete.
5. Tutorial tie-break - Tutorials are unverified and may name menus, shortcuts or commands that do not exist here. Use tutorial alignment only to break ties between equally good candidates; never reject a terminal or different method because it differs from the tutorial.
6. No regression - Reject broken state, navigation away, or lost progress.
7. Terminal evidence - Consider agent.done()/agent.fail() only with hard screenshot/history proof. Prefer any visible action needed to complete, save, apply, close a required dialog, or verify the final artifact.

# REQUIRED DECISION PROCESS
Before deciding:
1. Derive exact task-specific success conditions from the task instruction.
2. Apply all applicable named evaluation criteria to every candidate.
3. Judge progress toward the overall goal, not mere action execution.
4. Compare observed or expected resulting states and cumulative progress across candidates.
5. Decide only after that comparison.
In `thought`, connect screenshot/history evidence to success conditions and criteria; do not merely narrate screenshots.

# TUTORIAL GROUNDING GUIDANCE (IF TUTORIAL IS PROVIDED):
Use the tutorial for task milestones, not as the required method. Once a tutorial method shows no visible effect, stop preferring it.

# RULES:
(1) **OVERRIDE - Infeasible tutorial**: If a tutorial is provided and starts with 'Infeasible', agent.fail() is the only correct action.
(2) Prefer terminal over GUI, then hotkeys over multiple clicks.
(3) ANTI-LOOP: If current and latest HISTORY screenshots are substantially unchanged, reject any candidate matching an action's method+target from the last 3 steps. If all feasible candidates repeat failures, prefer a different agent.* method family and explain the rejection.
(4) Do not treat agent.done(return_value=...) as an infeasibility report; prefer agent.fail() for proven impossibility.
(5) On the LAST step, only agent.done() or agent.fail() can succeed.
(6) Google Chrome is the ONLY available browser.
(7) TEXT-SELECTION METHOD PREFERENCE: For the same text range, prefer agent.highlight_text_span(...) over agent.drag_and_drop(...) unless anchors are not visible or the target is non-text. Do not reject highlight_text_span as unsupported for multi-line selection.
(8) FOCUSED TEXT ENTRY: Omit element_description only when current keyboard focus/caret is known and unchanged. Then agent.type(text=..., overwrite=..., enter=...) intentionally skips grounding and clicking. History or the current screenshot must establish the intended focus; any intervening click, app switch, dialog transition, or restore uncertainty changes the rule. Do not reject omitted element_description solely when focus evidence is strong. If focus is uncertain, the target is another field, or only the mouse pointer is over the field, require agent.type(element_description=..., ...) so grounding can locate it.
"""


# Added to the policy/judge user tail on the last step when that step's final
# screen state is scored (ScienceBoard); it overrides the done/fail-only rules.
SCORED_LAST_STEP_NOTE = (
    "# LAST STEP\nThis is the last step (max_steps), and the screen state "
    "after it is scored. The max_steps rule limiting candidates to terminal "
    "actions (done/fail/answer) does not apply here: choose the action that "
    "completes the task, or agent.done() if it is already complete."
)


# Backward-compatible alias. Policy and judges consume the neutral constant directly.
JUDGE_EVIDENCE_VERIFICATION_RULES = EVIDENCE_FIRST_VERIFICATION_RULES
