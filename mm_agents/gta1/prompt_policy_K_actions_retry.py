"""Retry prompts for K-action policy output."""

from mm_agents.gta1.prompt_policy_common import (
    JSON_REQUIREMENTS_ADAPTIVE_DIVERSE,
    JSON_REQUIREMENTS_DIVERSE,
)


SINGLE_CALL_K_RETRY_PROMPT = f"""
You didn't generate {{K}} valid action candidates. You MUST output EXACTLY {{K}} Action blocks separated by "{{DELIMITER}}".

Example action:
Action: ```agent.hotkey(keys=["ctrl", "s"])```

Rules:
- INFEASIBLE OVERRIDE (HIGHEST PRIORITY): If the tutorial's first non-empty line begins with `Infeasible` or `infeasible` (case-insensitive), output only the semantic fail action `agent.fail()` and stop. Do not inspect, verify, infer, substitute, search, recover, or propose workarounds or additional candidates. This overrides the exact-{{K}}, diversity, and normal recovery rules below.
- For ordinary tutorials, you MUST output all {{K}} candidates; do not stop after the first one.
- For ordinary tutorials, if you think the task is already complete or impossible, agent.done() or agent.fail() counts as only one candidate; you still MUST output all {{K}} candidates and fill remaining slots with distinct valid verification, recovery, or alternative next actions.
- Do not add terminal candidates merely to fill slots. Include at most one done candidate and at most one fail candidate; changing return_value or formatting does not make another terminal candidate unique.
- Use exact header "Action:" for each candidate. Return one valid, UNIQUE, DIVERSE agent call per block; separate candidates with "{{DELIMITER}}".

Here are the error messages from your previous attempt:
{{error_messages}}
""".strip()


SINGLE_CALL_K_RETRY_PROMPT_ADAPTIVE = f"""
You didn't generate a valid action candidate batch. Output 1 to {{K}} Action blocks. If you output multiple Action blocks, separate them with "{{DELIMITER}}".

Example action:
Action: ```agent.hotkey(keys=["ctrl", "s"])```

Rules:
- INFEASIBLE OVERRIDE (HIGHEST PRIORITY): If the tutorial's first non-empty line begins with `Infeasible` or `infeasible` (case-insensitive), output only the semantic fail action `agent.fail()` and stop. Do not inspect, verify, infer, substitute, search, recover, or propose workarounds or additional candidates. This overrides the 1-to-{{K}}, diversity, and normal recovery rules below.
- Propose 1 candidate when progress is on track and the next step is unambiguous.
- Propose 2 to {{K}} candidates only when the agent is stuck or previous actions failed.
- Do not add terminal candidates merely to fill slots. Include at most one done candidate and at most one fail candidate; changing return_value or formatting does not make another terminal candidate unique.
- Use exact header "Action:" for each candidate. Return one valid, UNIQUE, DIVERSE agent call per block; separate multiple candidates with "{{DELIMITER}}".

Here are the error messages from your previous attempt:
{{error_messages}}
""".strip()


SINGLE_CALL_K_STRUCTURED_RETRY_PROMPT = f"""
You didn't generate {{K}} valid action candidates. Return structured JSON only with an "action_candidates" array.

{JSON_REQUIREMENTS_DIVERSE}

INFEASIBLE OVERRIDE (HIGHEST PRIORITY): if the tutorial's first non-empty line begins with `Infeasible` or `infeasible` (case-insensitive), return only a fail action candidate with action_type='fail' and parameters={{}}; do not inspect, verify, infer, substitute, search, recover, or propose workarounds or additional candidates. This overrides candidate count, diversity, and normal recovery rules.

Here are the error messages from your previous attempt:
{{error_messages}}
""".strip()


SINGLE_CALL_K_STRUCTURED_RETRY_PROMPT_ADAPTIVE = f"""
You didn't generate a valid structured action candidate batch. Return structured JSON only with an "action_candidates" array.

{JSON_REQUIREMENTS_ADAPTIVE_DIVERSE}

INFEASIBLE OVERRIDE (HIGHEST PRIORITY): if the tutorial's first non-empty line begins with `Infeasible` or `infeasible` (case-insensitive), return only a fail action candidate with action_type='fail' and parameters={{}}; do not inspect, verify, infer, substitute, search, recover, or propose workarounds or additional candidates. This overrides candidate count, diversity, and normal recovery rules.

Here are the error messages from your previous attempt:
{{error_messages}}
""".strip()
