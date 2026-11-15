"""
R-WoM listwise judge prompts.

Inspired by: R-WoM: Retrieval-augmented World Model For Computer-use Agents
(arXiv:2510.11892 / ICLR 2026, Appendix A.3). Appendix A.3 publishes the exact
base rollout/reward-estimation prompt text; the templates below adapt and extend
that base text for this codebase.
"""

from mm_agents.gta1.prompt_action_space import AGENT_METHODS_LIST, DESKTOP_ENVIRONMENT
from mm_agents.gta1.prompt_evidence_verification import (
    EVIDENCE_FIRST_VERIFICATION_RULES,
)
from mm_agents.gta1.prompt_gta1_judge import JUDGE_SYSTEM_INTRO
from mm_agents.gta1.prompt_gta1_judge_common import JUDGE_CRITERIA_AND_RULES


# R-WoM's tutorial sentence, appended after the policy+judge one so the R-WoM
# judge sees every policy+judge judge instruction.
RWOM_TUTORIAL_GROUNDING_GUIDANCE = (
    "Priorize action sequences that follow the standard operations in the tutorials "
    "and have captured the milestones and conditions to make more meaningful progress "
    "to achieve the task objective."
)

_PJ_TUTORIAL_LINE = (
    "Use the tutorial for task milestones, not as the required method. "
    "Once a tutorial method shows no visible effect, stop preferring it."
)
assert _PJ_TUTORIAL_LINE in JUDGE_CRITERIA_AND_RULES
_RWOM_JUDGE_CRITERIA_AND_RULES = JUDGE_CRITERIA_AND_RULES.replace(
    _PJ_TUTORIAL_LINE,
    _PJ_TUTORIAL_LINE + " " + RWOM_TUTORIAL_GROUNDING_GUIDANCE,
    1,
)


# DONE_CHECK must be followed immediately by CANDIDATE_CHECKS, matching
# prompt_gta1_judge.py:57. step_helpers._DONE_CHECK_SEGMENT_RE captures everything
# between "DONE_CHECK:" and "CANDIDATE_CHECKS", so any field placed in between has
# its evidence text scanned for "= NOT MET" and can reject a correct done().
RWOM_JUDGE_OUTPUT_FORMAT = """# THOUGHT FORMAT
In `thought`, output these fields in order:
TASK_CHECK: <condition> = VERIFIED | FAILED | UNKNOWN (<evidence from the CURRENT SCREENSHOT>); ...
LAST_EFFECT: SEEN | NOT-SEEN | UNKNOWN (<evidence from the CURRENT SCREENSHOT>)
CANDIDATE_CHECKS:
0 = FEASIBLE (Feasibility: target visible; Effectiveness: expected effect advances a condition)
1 = REJECTED (Feasibility: target/prerequisite missing; Effectiveness: no task progress)
2 = ...

LAST_EFFECT reports whether the latest executed action visibly changed the screen. It is about the action
already taken, never about a simulation: a rollout can never make LAST_EFFECT SEEN.
If LAST_EFFECT is NOT-SEEN, that action had no effect: REJECT every candidate repeating its method+target
however confident its simulation, and prefer a candidate that establishes the missing prerequisite
(focus, selection, caret, or an open dialog) or switches to a different agent.* method family.
Judge feasibility against the CURRENT SCREENSHOT; a simulation may only argue about an action's expected
effect, never establish what is on screen now.

If any candidate is `agent.done(...)`, `thought` MUST begin with the `DONE_CHECK:` line required by the
evidence rules above, followed immediately by CANDIDATE_CHECKS, then TASK_CHECK and LAST_EFFECT.

# OUTPUT FORMAT
Output your response in the following JSON format:
{
  "thought": "your rationale for the ranking result",
  "ranking": [x, x, x] # "indexes of the action candidates, most promising first"
}"""

RWOM_JUDGE_SYSTEM = (
    """You are an agent that evaluates actions by considering the observation before the action candidates and the potential outcomes of these actions.
"""
    + DESKTOP_ENVIRONMENT
    + "\n"
    + JUDGE_SYSTEM_INTRO
    + """

"""
    + AGENT_METHODS_LIST
    + """

"""
    + _RWOM_JUDGE_CRITERIA_AND_RULES
    + """
"""
    + EVIDENCE_FIRST_VERIFICATION_RULES
    + """
"""
    + RWOM_JUDGE_OUTPUT_FORMAT
)


RWOM_JUDGE_USER_TEMPLATE = """# TASK INSTRUCTION
{instruction}

# TUTORIAL EVIDENCE (IF ANY)
{evidence_text}

# STEP HISTORY
{step_history}

# CURRENT SCREENSHOT
{current_screenshot}

# SIMULATED ROLLOUT TRAJECTORIES (ONE PER CANDIDATE ACTION)
Each block below shows one candidate's policy thought and its world-model simulation. Evaluate each candidate's feasibility, correctness, and effectiveness, then rank them.

{rollouts_block}

# CURRENT STEP
You are on step {current_step} of maximum {max_steps} steps.
"""
