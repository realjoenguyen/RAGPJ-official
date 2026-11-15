"""Judge prompts for GTA1 action selection."""

from mm_agents.gta1.prompt_evidence_verification import (
    EVIDENCE_FIRST_VERIFICATION_RULES,
)
from mm_agents.gta1.prompt_gta1_judge_common import JUDGE_CRITERIA_AND_RULES


JUDGE_SYSTEM_INTRO = """Evaluate the candidate actions and rank them by how well each advances the overall goal."""

# Judge role text: intro + evaluation criteria. It goes in the system message
# after SHARED_SYSTEM_PROMPT (with the compact action space). The user message
# ends with JUDGE_ROLE_SELECTOR.
JUDGE_ROLE_PROMPT = f"""# ROLE: JUDGE
{JUDGE_SYSTEM_INTRO}

{JUDGE_CRITERIA_AND_RULES}

{EVIDENCE_FIRST_VERIFICATION_RULES}

""".strip()


JUDGE_ROLE_SELECTOR = (
    "# YOUR ROLE\nAct as the JUDGE: follow the ROLE: JUDGE section of the "
    "system message."
)

JUDGE_USER_PROMPT = """# TUTORIAL
{tutorial}

# TASK INSTRUCTION
{instruction}

# HISTORY
{history}{current_screenshot}

{role}

# CANDIDATE ACTIONS
{candidate_actions}

# STEP
You are at step {current_step} of the max step {max_steps}.

# THOUGHT FORMAT
In `thought`, output these fields in order:
TASK_CHECK: <condition> = VERIFIED | FAILED | UNKNOWN (<exact evidence>); ...
LAST_EFFECT: SEEN | NOT-SEEN | UNKNOWN (<exact evidence>)
CANDIDATE_CHECKS:
0 = FEASIBLE (Feasibility: target visible; Effectiveness: expected effect advances a condition)
1 = REJECTED (Feasibility: target/prerequisite missing; Effectiveness: no task progress)
2 = ...

If any candidate is `agent.done(...)`, `thought` MUST begin with the `DONE_CHECK:` line required by the
evidence rules above, followed immediately by CANDIDATE_CHECKS, then TASK_CHECK and LAST_EFFECT.

# OUTPUT FORMAT
Output your response in the following JSON format:
{{
  "thought": "your rationale for the ranking result",
  "ranking": [x, x, x] # "indexes of the action candidates, most promising first"
}}
""".strip()
