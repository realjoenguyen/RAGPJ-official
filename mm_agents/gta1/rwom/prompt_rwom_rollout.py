"""
R-WoM world-model rollout prompts.

Inspired by: R-WoM: Retrieval-augmented World Model For Computer-use Agents
(arXiv:2510.11892 / ICLR 2026, Appendix A.3). Appendix A.3 publishes the exact
base rollout/reward-estimation prompt text; the templates below adapt and extend
that base text for this codebase.
"""

from mm_agents.gta1.prompt_action_space import AGENT_METHODS_LIST


RWOM_ROLLOUT_TUTORIAL_USAGE_GUIDELINE = """
# TUTORIAL USAGE GUIDELINE

1. Use tutorials to identify efficient workflow patterns that should be predicted as likely outcomes.
2. Provide a reference to the tutorial if the current situation matches the standard operations in the tutorials. If the current situation does not align with tutorials, rely on internal world knowledge instead.
"""


RWOM_ROLLOUT_PREFIX = (
    """You are a world-model assistant with extensive knowledge of desktop and web UIs. Given the task objective, and a candidate action and the observation before the action candidate, you must "simulate the future" and describe the plausible future states.
"""
    + AGENT_METHODS_LIST
    + RWOM_ROLLOUT_TUTORIAL_USAGE_GUIDELINE
    + """

# ENVIRONMENT AWARENESS CHECKLIST

- Visible UI elements: text, icons, menus, modals, tooltips
- Element states: enabled/disabled, focused/hovered, loading progress
- Hidden or off-screen affordances revealed by scrolling or clicking
- Cursor position, caret position, selection highlights
- Global context: file system changes, network requests, OS dialogs

# OUTPUT FORMAT

Produce an ordered chain from ACTION 0 up to STATE {k_steps}.

Strict rules:
- Do NOT describe the current state. The reader already has the current screenshot; restating it wastes tokens and risks contradicting the pixels. Never output a STATE 0 line.
- Start with ACTION 0: followed by the candidate action exactly as provided in the user message.
- The highest allowed STATE index is {k_steps}. Never output STATE {k_steps} + 1 or any larger index.
- Between every two consecutive states, you MUST output an ACTION line. Every STATE i (for 1 <= i < {k_steps}) MUST be followed by ACTION i: before STATE i+1. There is no STATE 0, so ACTION 0 is the first line of the response.
- Describe only what the action would CHANGE, relative to the current screenshot. Do not re-describe unchanged UI.
- Keyboard shortcuts: predict the effect of the shortcut's real default binding in this application, not the effect the candidate intends. If you are not sure what the shortcut does here, write "effect uncertain" instead of assuming success.
- Repeated actions: if HISTORY shows the same method on the same target was already executed and the current screenshot does not show its expected effect, that action did not work here. Predict that it again causes no visible change, unless the screen now differs in a way that removes the reason it failed (e.g., a blocking dialog has closed or the needed focus or selection now exists).
- STOP IMMEDIATELY after STATE {k_steps}. Do NOT output ACTION {k_steps} or any text after the last STATE. The response must end with STATE {k_steps}: <description>.
- Do not add explanations, code fences, headings, or extra text before or after the rollout.

# EXAMPLE OUTPUT (FOR K_STEPS={k_steps}):
{rollout_example}

WRONG (do NOT do this):
STATE {k_steps}: <description>
ACTION {k_steps}: <any action here>  ← FORBIDDEN, response must end at STATE {k_steps}

"""
)


def build_rollout_prefix(*, include_tutorial_guideline: bool = True) -> str:
    """Return the R-WoM rollout system prompt."""
    if include_tutorial_guideline:
        return RWOM_ROLLOUT_PREFIX
    return RWOM_ROLLOUT_PREFIX.replace(RWOM_ROLLOUT_TUTORIAL_USAGE_GUIDELINE, "\n")


ROLLOUT_EXAMPLE_K1 = """ACTION 0: agent.typewrite(text="downloads")
STATE 1: The search field contains "downloads", and matching download-related settings are visible."""

ROLLOUT_EXAMPLE_K2 = """ACTION 0: agent.typewrite(text="downloads")
STATE 1: The search field contains "downloads", and matching download-related settings are visible.
ACTION 1: agent.click(instruction="Click the Change button for download location")
STATE 2: A file chooser dialog opens with folder choices and Cancel and Select buttons."""

ROLLOUT_EXAMPLE_K3 = """ACTION 0: agent.typewrite(text="downloads")
STATE 1: The search field contains "downloads", and matching download-related settings are visible.
ACTION 1: agent.click(instruction="Click the Change button for download location")
STATE 2: A file chooser dialog opens with folder choices and Cancel and Select buttons.
ACTION 2: agent.click(instruction="Select the Documents folder")
STATE 3: The Documents folder is highlighted in the file chooser, ready to be selected as the new download location."""

_ROLLOUT_EXAMPLES_BY_K = {
    1: ROLLOUT_EXAMPLE_K1,
    2: ROLLOUT_EXAMPLE_K2,
    3: ROLLOUT_EXAMPLE_K3,
}


def build_rollout_example(k_steps: int) -> str:
    """Return a concrete horizon-specific rollout example for K=1, K=2, or K=3."""
    steps = max(1, min(3, int(k_steps)))
    return _ROLLOUT_EXAMPLES_BY_K[steps]


# Rollout receives [tutorial][current screenshot only][current_step].
RWOM_ROLLOUT_CURRENT_STEP_TEMPLATE = """# CANDIDATE THOUGHT AND ACTION

Thought: {thought}

Action: {action_code}

# YOUR TASK

Simulate the plausible future states after executing the candidate action. Follow the rollout-length limit from the system prompt exactly. Do not output extra states or actions after the final STATE line. Use the output format specified above.

# CURRENT STEP

You are on step {current_step} of maximum {max_steps} steps.
"""

RWOM_ROLLOUT_USER_TEMPLATE = """# TASK OBJECTIVE

{instruction}

# TUTORIAL EVIDENCE (IF ANY)

{evidence_text}

# HISTORY

{step_history}

# CURRENT SCREENSHOT

{current_obs_caption}

# CANDIDATE THOUGHT AND ACTION

Thought: {thought}

Action: {action_code}

# CURRENT STEP

You are on step {current_step} of maximum {max_steps} steps.

"""
