"""K-action policy prompts for GTA1."""

from mm_agents.gta1.prompt_policy_common import (
    ACTION_FORMAT,
    GENERIC_JSON_FORMAT,
    GENERIC_JSON_FORMAT_WITH_TUTORIAL,
    JSON_REQUIREMENTS_DIVERSE,
    JSON_REQUIREMENTS_ADAPTIVE_DIVERSE,
    MANY_ACTIONS_ADAPTIVE,
    POLICY_RULES,
    POLICY_SYSTEM_INTRO,
    THOUGHT_FORMAT,
    THOUGHT_FORMAT_WITH_TUTORIAL,
    TUTORIAL_RULES,
)

POLICY_K_OUTPUT_FORMAT = f"""# OUTPUT FORMAT
{GENERIC_JSON_FORMAT}

# OUTPUT REQUIREMENTS
{THOUGHT_FORMAT}

{ACTION_FORMAT}

{JSON_REQUIREMENTS_DIVERSE}
""".strip()

POLICY_K_OUTPUT_FORMAT_WITH_TUTORIAL = f"""# OUTPUT FORMAT
{GENERIC_JSON_FORMAT_WITH_TUTORIAL}

# OUTPUT REQUIREMENTS
{THOUGHT_FORMAT_WITH_TUTORIAL}

{ACTION_FORMAT}

{JSON_REQUIREMENTS_DIVERSE}
""".strip()

POLICY_K_OUTPUT_FORMAT_ADAPTIVE = f"""# OUTPUT FORMAT
{GENERIC_JSON_FORMAT}

# OUTPUT REQUIREMENTS
{THOUGHT_FORMAT}

{ACTION_FORMAT}

{MANY_ACTIONS_ADAPTIVE}

{JSON_REQUIREMENTS_ADAPTIVE_DIVERSE}
""".strip()

POLICY_K_OUTPUT_FORMAT_WITH_TUTORIAL_ADAPTIVE = f"""# OUTPUT FORMAT
{GENERIC_JSON_FORMAT_WITH_TUTORIAL}

# OUTPUT REQUIREMENTS
{THOUGHT_FORMAT_WITH_TUTORIAL}

{ACTION_FORMAT}

{MANY_ACTIONS_ADAPTIVE}

{JSON_REQUIREMENTS_ADAPTIVE_DIVERSE}
""".strip()

# Policy role text. It goes in the system message after SHARED_SYSTEM_PROMPT,
# followed by the judge role text; the policy and the judge send the same
# system message so vLLM prefix caching reuses the policy prompt KV for the
# judge call. The user message ends with POLICY_ROLE_SELECTOR.
POLICY_K_ROLE = f"""# ROLE: POLICY
{POLICY_SYSTEM_INTRO}

{POLICY_RULES}

{POLICY_K_OUTPUT_FORMAT}
""".strip()

POLICY_K_ROLE_WITH_TUTORIAL = f"""# ROLE: POLICY
{POLICY_SYSTEM_INTRO}

{POLICY_RULES}

{POLICY_K_OUTPUT_FORMAT_WITH_TUTORIAL}

{TUTORIAL_RULES}
""".strip()

POLICY_K_ROLE_ADAPTIVE = f"""# ROLE: POLICY
{POLICY_SYSTEM_INTRO}

{POLICY_RULES}

{POLICY_K_OUTPUT_FORMAT_ADAPTIVE}
""".strip()

POLICY_K_ROLE_WITH_TUTORIAL_ADAPTIVE = f"""# ROLE: POLICY
{POLICY_SYSTEM_INTRO}

{POLICY_RULES}

{POLICY_K_OUTPUT_FORMAT_WITH_TUTORIAL_ADAPTIVE}

{TUTORIAL_RULES}
""".strip()


POLICY_ROLE_SELECTOR = (
    "# YOUR ROLE\nAct as the POLICY: follow the ROLE: POLICY section of the "
    "system message."
)

# Added after POLICY_ROLE_SELECTOR on the last step (fixed-K mode). It lives in
# the user tail, not the system message, so the final step keeps the cached
# prefix; exactly K different terminal candidates is impossible when K > 2.
POLICY_FINAL_STEP_NOTE = (
    "# FINAL STEP\nThis is the last step (max_steps). Instead of exactly {K} "
    "candidates, return 1-2 different action_candidates using only terminal "
    "actions, each at most once."
)

POLICY_K_USER = """# TUTORIAL
{tutorial}

# TASK INSTRUCTION
{instruction}

# HISTORY
{history}{current_screenshot}

{role}

# STEP
You are on step {current_step} of maximum {max_steps} steps.
""".strip()


# R-WoM policy format (arXiv 2510.11892, Appendix A.3): one shared observation,
# then a thought inside every action candidate. Same rules and evidence
# requirements as above; only the place each field lives changes.
RWOM_JSON_FORMAT = """{"observation": "Current state, changes since the previous step, and progress assessment; no intended actions","action_candidates":[{"thought": "Why this action is appropriate given the observation; UI State/Evidence","action_code":{"action_type":"hotkey","parameters":{"keys":["ctrl","s"]}}}]}"""

RWOM_JSON_FORMAT_WITH_TUTORIAL = RWOM_JSON_FORMAT.replace(
    "; UI State/Evidence", "; UI State/Evidence; Tutorial Reference"
)

RWOM_THOUGHT_FORMAT = """Observation (shared, written once): (1) describe the current state and what changed since the previous step; (2) assess step-by-step progress and errors/unexpected results; predict a recovery step if the previous action was incorrect. Keep it concise and do not describe intended actions here.
Thought (one inside each candidate): why this action is appropriate given the observation, then its UI State/Evidence: for a UI-targeted candidate, ENABLED, DISABLED, or NOT_VISIBLE; checked/unchecked or open/closed; exact evidence from the current screenshot. For a candidate without a coordinate-grounded UI target, write `N/A (no coordinate-grounded UI target)`; never invent UI state or evidence.
"""

RWOM_THOUGHT_FORMAT_WITH_TUTORIAL = (
    RWOM_THOUGHT_FORMAT
    + "Each candidate thought ends with its Tutorial Reference: QUOTE the exact relevant sentence(s) from the tutorial. If none, say `No tutorial reference for this step.` If method fails, switch to another tutorial method."
)


def to_rwom_policy_format(system_prompt: str) -> str:
    """Rewrite a POLICY_K_ROLE* prompt into the R-WoM per-candidate thought format."""
    replacements = (
        (THOUGHT_FORMAT_WITH_TUTORIAL, RWOM_THOUGHT_FORMAT_WITH_TUTORIAL),
        (THOUGHT_FORMAT, RWOM_THOUGHT_FORMAT),
        (GENERIC_JSON_FORMAT_WITH_TUTORIAL, RWOM_JSON_FORMAT_WITH_TUTORIAL),
        (GENERIC_JSON_FORMAT, RWOM_JSON_FORMAT),
        (
            "Each needs action_code.action_type and action_code.parameters",
            "Each needs thought, action_code.action_type, and action_code.parameters",
        ),
    )
    text = system_prompt
    for old, new in replacements:
        text = text.replace(old, new)
    if "Each needs thought" not in text or '{"observation"' not in text:
        raise ValueError("to_rwom_policy_format: output section not recognized")
    return text
