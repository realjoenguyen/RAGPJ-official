"""Prompt variants that expose agent.answer() for ScienceBoard tasks."""

from mm_agents.gta1 import prompt_gta1_judge as base_judge_prompts
from mm_agents.gta1 import prompt_action_space as base_action_space_prompts
from mm_agents.gta1 import prompt_policy_K_actions as base_k_prompts
from mm_agents.gta1 import prompt_policy_K_actions_retry as base_k_retry_prompts
from mm_agents.gta1 import prompt_policy_vanilla as base_vanilla_prompts
from mm_agents.gta1 import prompt_policy_vanilla_retry as base_vanilla_retry_prompts
from mm_agents.gta1.rwom import prompt_rwom_judge as base_rwom_judge_prompts
from mm_agents.gta1.rwom import prompt_rwom_rollout as base_rwom_rollout_prompts


_ANSWER_CLASS_METHOD = """def answer(self, answer_text: str):
'''Submit the final answer for ScienceBoard tasks that ask for a textual or numeric response.
Call only when the task asks for an answer and you are ready to submit it.
Example: agent.answer(answer_text="42")
'''
"""

_ANSWER_METHOD_LIST_ENTRY = (
    "- agent.answer(answer_text)  # ScienceBoard final textual/numeric answer"
)

_ANSWER_POLICY_RULE = (
    "- ScienceBoard final-answer task -> submit the final textual or numeric "
    'answer with agent.answer(answer_text="<answer>"). Use agent.done() only for '
    "tasks that are complete without a separate answer value."
)


def _append_answer_class_method(agent_class: str) -> str:
    if "def answer" in agent_class:
        return agent_class
    return agent_class.rstrip() + "\n\n" + _ANSWER_CLASS_METHOD


def _insert_answer_method_list_entry(methods_list: str) -> str:
    if "agent.answer" in methods_list:
        return methods_list
    return methods_list.replace(
        "\n- agent.done(",
        f"\n{_ANSWER_METHOD_LIST_ENTRY}\n- agent.done(",
        1,
    )


def _insert_answer_policy_rule(prompt: str) -> str:
    if _ANSWER_POLICY_RULE in prompt:
        return prompt
    text = prompt.replace(
        "- At max_steps, return only evidence-supported agent.done() or agent.fail() candidates.",
        "- At max_steps, return only evidence-supported agent.answer(), agent.done(), or agent.fail() candidates.",
    )
    text = text.replace(
        "At max_steps return only done/fail.",
        "At max_steps return only answer/done/fail.",
    )
    target = "- Call agent.done() only when the task is fully complete."
    if target in text:
        return text.replace(target, target + "\n" + _ANSWER_POLICY_RULE, 1)
    return text + "\n\n" + _ANSWER_POLICY_RULE


AGENT_CLASS_WITH_ANSWER = _append_answer_class_method(
    base_action_space_prompts.AGENT_CLASS
)
AGENT_METHODS_LIST_WITH_ANSWER = _insert_answer_method_list_entry(
    base_action_space_prompts.AGENT_METHODS_LIST
)


def add_answer_to_prompt(prompt: str) -> str:
    """Return a prompt variant that exposes agent.answer()."""
    if not prompt or "agent.answer" in prompt or "def answer" in prompt:
        return prompt

    text = prompt
    text = text.replace(base_action_space_prompts.AGENT_CLASS, AGENT_CLASS_WITH_ANSWER)
    text = text.replace(
        base_action_space_prompts.AGENT_METHODS_LIST,
        AGENT_METHODS_LIST_WITH_ANSWER,
    )
    text = _insert_answer_policy_rule(text)
    return text


def shared_system_prompt(allow_answer: bool = False, role_text: str = "") -> str:
    """System message: SHARED_SYSTEM_PROMPT, then one role's filled role text.

    For ScienceBoard the action space gains agent.answer(); the caller passes
    the role text already filtered for the answer rule.
    """
    prompt = base_action_space_prompts.SHARED_SYSTEM_PROMPT
    if allow_answer:
        prompt = prompt.replace(
            base_action_space_prompts.AGENT_CLASS, AGENT_CLASS_WITH_ANSWER
        )
    return "\n\n".join(part for part in (prompt, role_text) if part)


def compact_action_space(prompt: str) -> str:
    """Swap the full AGENT_CLASS action space for the compact AGENT_METHODS_LIST."""
    return prompt.replace(
        AGENT_CLASS_WITH_ANSWER, AGENT_METHODS_LIST_WITH_ANSWER
    ).replace(
        base_action_space_prompts.AGENT_CLASS,
        base_action_space_prompts.AGENT_METHODS_LIST,
    )


def filter_answer_prompt(prompt: str, allow_answer: bool = False) -> str:
    """Keep prompts clean by default, and add answer only for ScienceBoard."""
    if not allow_answer:
        return prompt
    return add_answer_to_prompt(prompt)


POLICY_SYSTEM_WITH_ANSWER = add_answer_to_prompt(
    base_vanilla_prompts.POLICY_VANILLA_SYSTEM
)
POLICY_SYSTEM_WITH_TUTORIAL_WITH_ANSWER = add_answer_to_prompt(
    base_vanilla_prompts.POLICY_VANILLA_SYSTEM_WITH_TUTORIAL
)
POLICY_K_ROLE_WITH_ANSWER = add_answer_to_prompt(base_k_prompts.POLICY_K_ROLE)
POLICY_K_ROLE_WITH_TUTORIAL_WITH_ANSWER = add_answer_to_prompt(
    base_k_prompts.POLICY_K_ROLE_WITH_TUTORIAL
)
RETRY_PROMPT_WITH_ANSWER = add_answer_to_prompt(base_vanilla_retry_prompts.RETRY_PROMPT)
SINGLE_CALL_K_RETRY_PROMPT_WITH_ANSWER = add_answer_to_prompt(
    base_k_retry_prompts.SINGLE_CALL_K_RETRY_PROMPT
)
JUDGE_ROLE_PROMPT_WITH_ANSWER = add_answer_to_prompt(
    base_judge_prompts.JUDGE_ROLE_PROMPT
)

RWOM_ROLLOUT_PREFIX_WITH_ANSWER = add_answer_to_prompt(
    base_rwom_rollout_prompts.RWOM_ROLLOUT_PREFIX
)
RWOM_JUDGE_SYSTEM_WITH_ANSWER = add_answer_to_prompt(
    base_rwom_judge_prompts.RWOM_JUDGE_SYSTEM
)
