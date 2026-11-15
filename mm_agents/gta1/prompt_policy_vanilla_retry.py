"""Retry prompt for single-action policy output."""

from mm_agents.gta1.prompt_policy_vanilla import POLICY_VANILLA_OUTPUT_FORMAT


_OUTPUT_FORMAT_FOR_FORMAT = POLICY_VANILLA_OUTPUT_FORMAT.replace("{", "{{").replace(
    "}", "}}"
)

RETRY_PROMPT = f"""
You didn't generate a valid format. Your response MUST follow this exact order:

{_OUTPUT_FORMAT_FOR_FORMAT}

INFEASIBLE OVERRIDE (HIGHEST PRIORITY): if the tutorial's first non-empty line begins with `Infeasible` or `infeasible` (case-insensitive), return the semantic action `agent.fail()` and stop. Do not inspect, verify, infer, substitute, search, recover, or propose workarounds or additional candidates; this overrides candidate count, diversity, and normal recovery rules.

Here are the error messages from your previous attempt:
{{error_messages}}
"""
