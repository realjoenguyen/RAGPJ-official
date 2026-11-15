"""Desktop overlay of WebDreamer's simulation value function.

Upstream: ``evaluate_simulation_inner`` in
benchmarks/WebDreamer_OG/simulation_scoring.py (@ e589411). The upstream module
cannot be imported as-is (it builds a global gpt-4o client at import time), so
the function is copied with these changes:
- prompt wording adapted from web to desktop and the "Current URL" line dropped;
  the system prompt's "last image" is renamed to the "Current state of the
  screen" heading, since screenshot dedupe can turn the current image into a
  text reference;
- an added rule scores a first action of agent.fail() as success only when the
  history and screen prove the task impossible (OSWorld's infeasible tasks are
  solved by failing), mirroring the policy+judge judge's terminal-evidence rule;
- instead of PIL screenshots plus an action list, the trajectory is the
  policy+judge judge's history content parts (recent steps with screenshots,
  older steps as text, current screenshot last), split the same way the judge
  splits them, so WebDreamer and policy+judge see the same history;
- our vLLM client/model replace the global client and ``models`` list; OpenAI's
  default temperature=1.0 and no top_k are made explicit (vLLM otherwise applies
  the model's generation_config); also returns token usage and the
  sampled (score, response) pairs for the trajectory/monitor.
Scoring is unchanged: n samples, success=1, on track=0.5, else 0, averaged.
"""

import logging
import re

import numpy as np

from mm_agents.gta1.components.judge_messages import _split_judge_context_parts
from mm_agents.gta1.utils.prompt_screenshot_dedupe import deduplicate_prompt_screenshots
from mm_agents.gta1.webdreamer.world_model import TEMPERATURE, VLLM_EXTRA_BODY
from mm_agents.gta1.utils.remote_media import create_with_remote_media

logger = logging.getLogger("desktopenv.agent")

# Upstream uses 256 (tuned for gpt-4o); Qwen's longer Thoughts got cut before
# `Status:` on ~10-16% of samples and scored 0.
VALUE_MAX_TOKENS = 1024

VALUE_SYSTEM_PROMPT = """
You are an expert in evaluating the performance of a computer-use agent. The agent is designed to help a human user operate a computer desktop to complete a task. Given the user's intent, the agent's action history, the current state of the screen, your goal is to decide **whether the simulated steps by the agent indicate a successful execution of the user intent**. In particular, if the predicted state (i.e., the current state shown under "Current state of the screen" plus all the predicted changes so far) corresponds to a successful final state. If it is a failure but it looks like the simulated steps are on the right track towards success, you should also output as such. Note that, in the simulated steps, all the state changes are predicted by the agent's world model, and they may not actually be faithful to the real computer interactions (e.g., some proposed actions may not be avaiable in a real application). You should also account for this in your evaluation (e.g., if the predicted state changes are not reasonable then it's probably a failure).

If the first proposed action is agent.fail(), the agent declares the task impossible and stops. Output "success" only if the action history and the current state of the screen prove the task cannot be done (e.g., a required setting, option, file, or feature does not exist, or the task needs a CAPTCHA, a login, or credentials the user did not provide). Otherwise output "failure" and "no".

*IMPORTANT*
Format your response into two lines as shown below:

Thoughts: <your thoughts and reasoning process>
Status: "success" or "failure"
On the right track to success: "yes" or "no"
"""


def score_response(text):
    """Upstream per-sample scoring: success=1, on track=0.5, else (or unparsable) 0."""
    try:
        pred = re.search(r'Status: "?(.+)"?', text).group(1)
        if "success" in pred.lower():
            return 1.0
        on_path = re.search(r'On the right track to success: "?(.+)"?', text).group(1)
        return 0.5 if "yes" in on_path.lower() else 0.0
    except Exception as e:
        logger.warning("WebDreamer value: error parsing response: %s", e)
        return 0.0


def evaluate_simulation_inner(
    client,
    model,
    history_parts,
    imagination,
    intent,
    n=10,
    top_p=1.0,
    log_prompts_fn=None,
):
    """Return (mean score over n samples, total tokens, [(score, response)])."""
    # Same split as the policy+judge judge: drop the history builder's own
    # instruction/history headers (the intent is given once, below) and
    # separate the current screenshot. current_step=0 picks the last
    # "Screenshot:" heading, which is always the current step's.
    history, current = _split_judge_context_parts(list(history_parts), current_step=0)
    content = [
        {
            "type": "text",
            "text": f"User Intent: {intent}\nAction history (older steps text only, recent steps with screenshots):\n",
        },
        *(history or [{"type": "text", "text": "None\n"}]),
        {"type": "text", "text": "Current state of the screen:\n"},
        *current,
        {"type": "text", "text": f"Simulated steps: {imagination}\n"},
    ]
    messages = [
        {"role": "system", "content": VALUE_SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]
    messages, _ = deduplicate_prompt_screenshots(messages)
    if log_prompts_fn:
        log_prompts_fn("webdreamer_value", messages)
    response = create_with_remote_media(
        client,
        model=model,
        messages=messages,
        max_tokens=VALUE_MAX_TOKENS,
        temperature=TEMPERATURE,
        top_p=top_p,
        n=n,
        extra_body=VLLM_EXTRA_BODY,
    )
    texts = [c.message.content or "" for c in response.choices]
    samples = [(score_response(t), t) for t in texts]
    tokens = response.usage.total_tokens if response.usage is not None else 0
    return float(np.mean([score for score, _ in samples])), tokens, samples
