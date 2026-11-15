"""Desktop overlay of WebDreamer's world model.

Upstream: benchmarks/WebDreamer_OG/world_model.py (OSU-NLP-Group/WebDreamer
@ e589411). We subclass upstream ``WebWorldModel`` and inherit its multi-step
imagination loop (``multiple_step_change_prediction``) unchanged. Only the
three per-call methods are overridden, with these changes:
- prompt wording adapted from web to desktop ("webpage" -> "screen") and the
  web operation list replaced by our desktop action space (``stop`` kept as the
  completion operation, because the inherited loop stops on "stop");
- the hardcoded gpt-4o call is replaced by our vLLM client/model. OpenAI's
  sampling defaults (temperature=1.0, top_p=1.0, no top_k) are made explicit,
  since vLLM otherwise applies the model's generation_config. max_tokens=2048
  is upstream's Claude-path cap (its gpt-4o path sets none);
- only format="change" (upstream default) is supported;
- each call's user message starts with the real executed-step history (text
  only: the R-WoM rollout's history from build_step_history_parts).
  Upstream sees none.
"""

import importlib.util
import sys
import types
from pathlib import Path

from mm_agents.gta1.utils.remote_media import create_with_remote_media

_UPSTREAM = Path(__file__).resolve().parents[3] / "benchmarks" / "WebDreamer_OG"
WORLD_MODEL_MAX_TOKENS = 2048
TEMPERATURE = 1.0
TOP_P = 1.0
VLLM_EXTRA_BODY = {"top_k": -1}  # disable generation_config top_k


def _load_upstream_world_model():
    spec = importlib.util.spec_from_file_location(
        "webdreamer_og_world_model", _UPSTREAM / "world_model.py"
    )
    module = importlib.util.module_from_spec(spec)
    # Upstream imports a Claude message helper from its llms package, whose
    # __init__ needs deps we do not install. We only use OpenAI-compatible clients.
    stub = types.SimpleNamespace(openai_messages_to_claude=None)
    added = sys.modules.setdefault("llms.utils", stub) is stub
    # No __pycache__ inside the read-only submodule (pre-commit rejects it).
    write_bytecode, sys.dont_write_bytecode = not sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = not write_bytecode
        if added:
            del sys.modules["llms.utils"]
    return module


WebWorldModel = _load_upstream_world_model().WebWorldModel

STATE_CHANGE_SYSTEM_PROMPT = "You are an agent that predicts the effect of an action on a computer screen. You will be given a screenshot of a computer desktop and an operation to perform on it. You are required to predict the changes that will occur on the screen after the operation is performed, such as the appearance of new elements, the disappearance of existing elements, or changes in the content of existing elements. The operation type and the element to operate will be provided in the prompt. Directly output 'State changes: ...' and don't output anything else. Try to be as comprehensive and detailed as possible."

IMAGINATION_STATE_CHANGE_SYSTEM_PROMPT = "You are an agent that predicts the effect of an action on a computer screen. You will be given a screenshot of a computer desktop, a sequence of actions and state changes applied to the initial screenshot, and an operation to perform on it. You are required to predict the new changes that will occur on the screen after the operation is performed, such as the appearance of new elements, the disappearance of existing elements, or changes in the content of existing elements. The operation type and the element to operate will be provided in the prompt. Directly output 'State changes: ...' and don't output anything else. Try to be as comprehensive and detailed as possible."

ACTION_PROPOSAL_SYSTEM_PROMPT = "You are an autonomous intelligent agent tasked with operating a computer desktop (Ubuntu). You will be given computer tasks. These tasks will be accomplished through the use of specific actions you can issue. Available operation types include \n```click```: Use this to click an element (left, right or middle button; single or double click).\n```type```: Use this to type the content into a field.\n```hover```: Hover over an element.\n```hotkey```: Simulates the pressing of a key combination on the keyboard (e.g., Ctrl+v).\n```scroll down``` or ```scroll up```: Scroll an element up or down.\n```drag_and_drop```: Drag an element from a start position to an end position.\n```highlight_text_span```: Select visible text between a starting and an ending phrase.\n```set_cell_values```: Set spreadsheet cell values.\n\nApplication Actions:\n```open```: Open an application or file by name.\n```switch_applications```: Switch to an already open application.\n\nCompletion Action:\n```stop```: Issue this action when you believe the task is complete. If the objective is to find a text-based answer, provide the answer in the bracket."


HISTORY_HEADER = "Steps already executed before the screenshot below (real history, text only; not part of PREVIOUS ACTIONS):\n"


class DesktopWorldModel(WebWorldModel):
    """One instance per simulation; ``tokens`` accumulates usage for that simulation."""

    def __init__(self, client, model, log_prompts_fn=None, history_parts=None):
        super().__init__(client)
        self.model = model
        self.log_prompts_fn = log_prompts_fn
        self.history_parts = list(history_parts or [])
        self.tokens = 0

    def _chat(self, messages):
        if self.log_prompts_fn:
            self.log_prompts_fn("webdreamer_world_model", messages)
        response = create_with_remote_media(
            self.client,
            model=self.model,
            messages=messages,
            max_tokens=WORLD_MODEL_MAX_TOKENS,
            temperature=TEMPERATURE,
            top_p=TOP_P,
            extra_body=VLLM_EXTRA_BODY,
        )
        if response.usage is not None:
            self.tokens += response.usage.total_tokens
        return response.choices[0].message.content

    def _with_screenshot(self, system, prompt_text, screenshot):
        history = (
            [{"type": "text", "text": HISTORY_HEADER}] + self.history_parts
            if self.history_parts
            else []
        )
        return [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": history
                + [
                    {"type": "text", "text": prompt_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": screenshot, "detail": "high"},
                    },
                ],
            },
        ]

    def state_change_prediction_in_website(
        self, screenshot, task, action_description, format="change"
    ):
        prompt_text = " Please predict the changes after {}.".format(action_description)
        return self._chat(
            self._with_screenshot(STATE_CHANGE_SYSTEM_PROMPT, prompt_text, screenshot)
        )

    def action_proposal_in_imagination(
        self, screenshot, task, imaginations, format="change"
    ):
        prompt_text = "The above image is a screenshot of a computer desktop. You are required to complete the following task: {}\n ".format(
            task
        )
        prompt_text += "PREVIOUS ACTIONS: \n"
        for i, item in enumerate(imaginations):
            prompt_text += str(i + 1) + " : " + item[0] + "\n"
        prompt_text += "\n"
        prompt_text += "The above image is the screenshot before actually performing all the prevoius actions. The current screen should be a combination of the initial screenshot with the following changes."
        prompt_text += "The screen has gone through several changes caused by previous actions:\n\n"
        for i, item in enumerate(imaginations):
            prompt_text += "ACTION {}: \n{}\n{}\n\n".format(
                str(i + 1), item[0], item[1]
            )
        prompt_text += "Based on the initial screenshot and the changes to the screen, please predict a single next step action to complete the given task. When proposing a new action, you must be faithful to the current state of the screen (given by the initial screenshot and a series of state changes afterwards). This means the action proposed by you must be available given the current screen state based on your evaluation. Please don't repeat any action from PREVIOUS ACTIONS. Please directly specify the operation in a short natural language description, including the operation type and the element to operate. Don't output anything else."
        return self._chat(
            self._with_screenshot(
                ACTION_PROPOSAL_SYSTEM_PROMPT, prompt_text, screenshot
            )
        )

    def state_change_prediction_in_imagination(
        self, screenshot, task, imaginations, action, format="change"
    ):
        prompt_text = " Please predict the changes after action: {}".format(action)
        for i, item in enumerate(imaginations):
            prompt_text += "ACTION {}: \n{}\n{}\n\n".format(
                str(i + 1), item[0], item[1]
            )
        prompt_text += "Based on the initial screenshot and the changes to the screen, please predict the changes after action: {}".format(
            action
        )
        return self._chat(
            self._with_screenshot(
                IMAGINATION_STATE_CHANGE_SYSTEM_PROMPT, prompt_text, screenshot
            )
        )
