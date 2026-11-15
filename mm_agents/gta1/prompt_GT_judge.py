"""
GT-Rollout judge prompts.

These prompts are used by GTA1AgentGTRollout._judge_with_next_GT_states to select
the best candidate action based on ACTUAL next-state screenshots from VM rollouts.

Evaluation criteria are adapted from the RWOM judge (prompts_rwom.py)
but applied to real screenshots instead of imagined trajectories.
"""

from mm_agents.gta1.prompt_action_space import AGENT_METHODS_LIST
from mm_agents.gta1.prompt_evidence_verification import (
    EVIDENCE_FIRST_VERIFICATION_RULES,
)
from mm_agents.gta1.prompt_gta1_judge_common import JUDGE_CRITERIA_AND_RULES

GT_JUDGE_MULTI_HORIZON_NOTICE = (
    "**Multi-horizon rollout (depth={depth})**: Each candidate shows a trajectory "
    "of {depth} steps executed on the real VM. The first action is the candidate's "
    "proposed action; subsequent actions were chosen by the policy model based on "
    "the resulting screenshot. Evaluate the FULL trajectory; prefer the candidate "
    "whose trajectory makes the most cumulative progress.\n\n"
)

GT_JUDGE_TRAJECTORY_RULES = (
    "- Evaluate each candidate by its full observed trajectory, not just the action text.\n"
    "- Evaluate each candidate independently. Do NOT use the outcome of Candidate A as evidence that Candidate B is complete.\n"
    "- If Candidate B is agent.done(), it has no post-action state, so judge it only from the current screenshot/history.\n"
    "- Prefer the candidate whose resulting state makes the most progress toward the task goal.\n"
    "- For multi-step trajectories, evaluate cumulative progress across ALL steps and focus on the FINAL screenshot.\n"
)

GT_JUDGE_TASK = """# TASK
Based on the ACTUAL screenshots above, rank the candidates from most to least progress toward the task goal."""

# DONE_CHECK must be followed immediately by CANDIDATE_CHECKS; see the matching
# comment on RWOM_JUDGE_OUTPUT_FORMAT. The OUTPUT FORMAT block is shared verbatim
# with the R-WoM and GTA1 judges so the three are compared on one contract.
GT_JUDGE_OUTPUT_FORMAT = """# THOUGHT FORMAT
In `thought`, output these fields in order:
TASK_CHECK: <condition> = VERIFIED | FAILED | UNKNOWN (<evidence from the CURRENT SCREENSHOT>); ...
LAST_EFFECT: SEEN | NOT-SEEN | UNKNOWN (<evidence from the CURRENT SCREENSHOT>)
CANDIDATE_CHECKS: 0 = VERIFIED | FEASIBLE | REJECTED | UNKNOWN (<evidence>); ...

LAST_EFFECT reports whether the latest executed action visibly changed the screen. It is about the action
already taken, never about a candidate's rollout: a rollout can never make LAST_EFFECT SEEN.
If LAST_EFFECT is NOT-SEEN, that action had no effect: REJECT every candidate repeating its method+target
unless its rollout screenshots visibly show the missing effect, and prefer a candidate that establishes the
missing prerequisite (focus, selection, caret, or an open dialog) or switches to a different agent.* method family.

If any candidate is `agent.done(...)`, `thought` MUST begin with the `DONE_CHECK:` line required by the
evidence rules above, followed immediately by CANDIDATE_CHECKS, then TASK_CHECK and LAST_EFFECT.

# OUTPUT FORMAT
Output your response in the following JSON format:
{{
  "thought": "your rationale for the ranking result",
  "ranking": [x, x, x] # "indexes of the action candidates, most promising first"
}}"""

GT_JUDGE_SYSTEM = (
    """You are a desktop computer agent on Ubuntu with internet access that evaluates actions by considering the observation before the action candidates and the potential outcomes of these actions. Rank the candidate actions by how effectively each advances toward the goal, considering both the current observation and actual executed rollout outcomes."""
    + AGENT_METHODS_LIST
    + "\n"
    + "{depth_notice}"
    + JUDGE_CRITERIA_AND_RULES
    + "\n"
    + EVIDENCE_FIRST_VERIFICATION_RULES
    + "\n"
    + GT_JUDGE_TRAJECTORY_RULES
    + GT_JUDGE_TASK
    + "\n\n"
    + GT_JUDGE_OUTPUT_FORMAT
)

GT_JUDGE_USER = """# TASK INSTRUCTION
{instruction}

# HISTORY
{step_history}

# CURRENT SCREENSHOT
{current_screenshot}

# CANDIDATE ACTIONS
{candidate_actions}

# STEP
You are on step {current_step} of maximum {max_steps} steps.
""".strip()
