"""Grounding prompts and grounding-related retry messages for GTA1."""

GROUNDING_SYSTEM_PROMPT = """
You are an expert UI element locator. Given a GUI image and a user's element description, provide the coordinates of the specified element as a single (x,y) point. For elements with area, return the center point.

Output the coordinate pair exactly:
(x,y)
""".strip()

# MAI-UI grounding prompt (model outputs <answer>{"coordinate": [x, y]}</answer> in 0-999 scale)
MAI_UI_GROUNDING_SYSTEM_PROMPT = """You are a GUI grounding agent. Given a screenshot and user's grounding instruction, locate the UI element.

Examine the screenshot carefully, think step by step about which element matches, then provide the coordinate.

Output format:
<grounding_think>your reasoning here</grounding_think>
<answer>{"coordinate": [x,y]}</answer>
""".strip()

# UI-Venus grounding prompt (model outputs [x,y] or [x1,y1,x2,y2] in 0-1000 scale)
UI_VENUS_GROUNDING_PROMPT = """
You are a GUI grounding agent. Given a screenshot and user's grounding instruction, locate the UI element. Examine the screenshot carefully, think step by step about which element matches, then provide the coordinate.

Match the requested semantic label, not merely a similar-looking icon. In LibreOffice Calc, "Background Color", "Fill Color", or "paint bucket" means the cell background/fill-color bucket control, not the funnel-shaped AutoFilter icon. The output should just be the coordinates of a point, in the format [x,y]. Additionally, if the task is infeasible (e.g., the task is not related to the image), the output should be [-1,-1].

# Task instruction:
{}.
"""

# KV-Ground grounding system prompt (tool-call format, 1000x1000 normalized coordinates)
KV_GROUND_GROUNDING_SYSTEM_PROMPT = """You are a helpful assistant. The user will give you an instruction, and you MUST left click on the corresponding UI element via tool call. If you are not sure about where to click, guess a most likely one.

# TOOLS

You may call one or more functions to assist with the user query.

You are provided with function signatures within <tools></tools> XML tags:
<tools>
{"type": "function", "function": {"name": "computer_use", "description": "Use a mouse to interact with a computer.\\n* The screen's resolution is 1000x1000.\\n* Make sure to click any buttons, links, icons, etc with the cursor tip in the center of the element. \\n* You can only use the left_click action to interact with the computer.", "parameters": {"properties": {"action": {"description": "The action to perform. The available actions are:\\n* `left_click`: Click the left mouse button with coordinate (x, y).\\n* `refusal`: If the task is infeasible (e.g., the task is not related to the image), use the refusal action.", "enum": ["left_click", "refusal"], "type": "string"}, "coordinate": {"description": "(x, y): The x (pixels from the left edge) and y (pixels from the top edge) coordinates to move the mouse to. Required only by `action=left_click`.", "type": "array"}, "required": ["action"], "type": "object"}}}}
</tools>

For each function call, return a json object with function name and arguments within <tool_call></tool_call> XML tags:
<tool_call>
{"name": <function-name>, "arguments": <args-json-object>}
</tool_call>"""


# Error-message templates used by GTA1Agent.predict when grounding fails.
# Kept here (not inlined) so prompt wording can be iterated without touching agent logic.

GROUNDING_MISSING_DESCRIPTION_ERROR = (
    "GROUNDING ERROR: Your action is missing the description/instruction argument that the grounding model needs to locate "
    "the target element on screen. For agent.type(), include element_description when the target is not already keyboard-focused; "
    "omit it only when current keyboard focus/caret is known and unchanged. A grounded example is "
    "agent.type(element_description='the terminal input area', text='...', enter=True), "
    "agent.click() must include instruction (e.g. agent.click(instruction='the OK button')), and "
    "agent.scroll() must include instruction. "
    "Please re-examine the screenshot carefully and provide a DIFFERENT action with the required description argument.\n\n"
    "Original error: {original_error}"
)

GROUNDING_ELEMENT_NOT_FOUND_ERROR = (
    "GROUNDING ERROR — ELEMENT NOT FOUND: {original_error}\n"
    "The grounding model examined the screenshot and could NOT locate this element. "
    "Do NOT retry the same action with the same description. Instead:\n"
    "1. Re-examine the screenshot and identify what elements are ACTUALLY visible.\n"
    "2. Choose a COMPLETELY DIFFERENT action targeting an element you can see on screen.\n"
    "3. The UI may differ from your training data — look for alternative paths to achieve the same goal "
    "(e.g., the option might be named differently, in a different menu, or directly visible in the sidebar)."
)

GROUNDING_NO_COORDS_ERROR = (
    "GROUNDING ERROR: Your action is missing the description/instruction argument that the grounding model needs to locate "
    "the target element on screen. Your action was: {action_preview}\n"
    "For agent.type(), include element_description when grounding is needed; a type action without it is valid only when current keyboard focus/caret is known and unchanged. A grounded example is "
    "agent.type(element_description='the terminal input area', text='...', enter=True), "
    "agent.click() must include instruction (e.g. agent.click(instruction='the OK button')), and "
    "agent.scroll() must include instruction. "
    "Please re-examine the screenshot carefully and provide a DIFFERENT action with the required description argument."
)

GROUNDING_IMPOSSIBLE_ESCALATION = (
    "GROUNDING IMPOSSIBLE — the grounding model CANNOT locate the target element after {step_attempt} attempts.\n"
    "Last error: {last_error}\n"
    "You MUST use a COMPLETELY DIFFERENT approach that does NOT require clicking or typing into a specific UI element. Use one of:\n"
    "- agent.hotkey(keys=[...]) — keyboard shortcut (e.g. Ctrl+R for right-align, Ctrl+Shift+T to restore tab)\n"
    "- agent.type(element_description='the terminal window', text='...', enter=True) — run a terminal command\n"
    "- agent.hold_and_press(hold_keys=[...], press_keys=[...]) — key combos\n"
    "- agent.open(app_or_filename='...') — open an app by name\n"
    "Do NOT retry clicking or typing into the same element — it will fail again."
)
