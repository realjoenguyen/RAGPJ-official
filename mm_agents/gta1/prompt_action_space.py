"""Shared action-space prompt fragments."""

AGENT_CLASS = """# ACTION SPACE
def click(self, instruction: str, num_clicks: int = 1, button_type: str = 'left', hold_keys: List = []):
'''Click the target element.
instruction: one clear visual description distinguishing the target.
num_clicks: 1 or 2. button_type: "left"|"right"|"middle". hold_keys: e.g. ["ctrl"].
'''

def done(self, return_value: Union[Dict, str, List, Tuple, int, float, bool, NoneType] = None):
'''Call ONLY after fully satisfying the task. Do not use agent.done(return_value=...) for impossible tasks; call agent.fail().
'''

def drag_and_drop(self, starting_description: str, ending_description: str, hold_keys: List = []):
'''Drag start to end. Prefer cut/paste for file ops and highlight_text_span for visible text/code selection. Use for drawing, moving objects, or non-text selection.
'''

def fail(self):
'''Call ONLY for proven impossibility: CAPTCHA/bot-check, login walls, missing credentials, unavailable sites, or absent required settings/options.
'''

def highlight_text_span(self, starting_phrase: str, ending_phrase: str):
'''Select visible text/code between phrases. Prefer this over drag_and_drop for text selection, including multi-line selections.
'''

def hover(self, instruction: str):
'''Move to target without clicking.
'''

def hold_and_press(self, hold_keys: List, press_keys: List):
'''Hold hold_keys; press press_keys in sequence.
'''

def hotkey(self, keys: List):
'''Press a hotkey. Prefer over menus. Use switch_applications to switch apps.
'''

def open(self, app_or_filename: str):
'''Open a closed app or file by name; use switch_applications if open. Give filename, not full path.
Available: Google Chrome, LibreOffice Writer, LibreOffice Calc, LibreOffice Impress, Thunderbird, VSCode, VLC Media Player, GIMP. Do not use other programs.
'''

def scroll(self, instruction: str, clicks: int, shift: bool = False):
'''Scroll target. clicks: positive=up, negative=down; shift=True means horizontal. 1 ≈ 3 lines; small 1–5, section 5–10, long 10–20; max 50.
'''

def set_cell_values(self, cell_values: Dict[str, Any], app_name: str, sheet_name: str):
'''Set spreadsheet cells; ALWAYS use instead of click+type.
cell_values: e.g. {"A1": "Name", "B1": 42}; formulas start with "="; max 30 cells per call.
app_name: file name from title (e.g. "data.xlsx"), not "LibreOffice Calc". sheet_name: tab name.
'''

def switch_applications(self, app_code):
'''Switch to an open app by its listed code.
'''

def type(self, element_description: Optional[str] = None, text: str = '', overwrite: bool = False, enter: bool = False):
'''Type text into a field. If element_description is provided, grounding locates and clicks that element first. Omit element_description only when current keyboard focus/caret is known and unchanged; omission skips grounding and clicking and types at current focus. Mouse pointer position alone is not keyboard focus. Otherwise provide element_description for grounding.
overwrite=True clears possible existing text before replacement (dialogs, search/address bars, cells, Save As, Find/Replace); False appends intentionally. In a code editor (VS Code, TeXstudio), overwrite=True replaces only the one word under the click (e.g. `sorry`, a number, a placeholder); to replace a longer span, first select it (agent.highlight_text_span), then type with element_description omitted and overwrite=False. Multi-line text is pasted as one block there: the first line starts at the caret, later lines carry their full indentation, and Unicode (→, ℕ, ∀) is written directly, not as \\to. Single-line GUI inputs still showing an old entry (calculator/command line after Enter, rename field; not terminals) need overwrite=True; False after grounding clicks inserts mid-string. If the whole old text is already selected, omit element_description. In console commands never nest single quotes; use "..." outside '...', e.g. where="name LIKE '%Rosa%'". enter=True presses Enter: safe for submit-on-Enter bars (browser address/search). Unsafe for live-filter boxes (e.g. preferences/settings search) — Enter there often triggers the dialog's default button (e.g. Save) and closes it instead of confirming the filter; after filtering, click the result instead.
'''

def wait(self, time: float):
'''Wait seconds only for a visible progress/load indicator.
'''
"""

AGENT_METHODS_LIST = """# ACTION SPACE
Use only these exact methods/arguments; no right_click/double_click:
- agent.click(instruction, num_clicks=1, button_type='left', hold_keys=[])  # button_type='right'|'middle'; double-click=num_clicks=2
- agent.done(return_value=None)
- agent.drag_and_drop(starting_description, ending_description, hold_keys=[])
- agent.fail()  # proven impossible: CAPTCHA/login/missing required user account credentials/unavailable site/absent required setting or option
- agent.highlight_text_span(starting_phrase, ending_phrase)
- agent.hover(instruction)
- agent.hold_and_press(hold_keys, press_keys)
- agent.hotkey(keys)
- agent.open(app_or_filename)  # closed app/file; filename, not path; switch if open. Only Google Chrome, LibreOffice Writer/Calc/Impress, Thunderbird, VSCode, VLC Media Player, GIMP; no other programs
- agent.scroll(instruction, clicks, shift=False)  # +up/-down; shift=horizontal; 1≈3 lines; small=1–5, section=5–10, long=10–20; max=50
- agent.set_cell_values(cell_values, app_name, sheet_name)  # ALWAYS for sheet cells; formulas start "="; max 30 cells/call; app=title filename, sheet=tab
- agent.switch_applications(app_code)
- agent.type(element_description=None, text='', overwrite=False, enter=False)  # omit element_description only when keyboard focus/caret is known unchanged from history or immediately preceding focus action; pointer≠focus; click/app switch/dialog/restore uncertainty requires grounding; overwrite=True replaces, False appends intentionally; in a code editor (VS Code, TeXstudio) overwrite=True replaces only the one word under the click, so for a longer span select it (highlight_text_span) and type over it without element_description, multi-line text pasted as one block (first line at the caret, later lines fully indented, Unicode written directly); overwrite=True for a single-line GUI input still showing old text (calculator/command line, rename field; not terminals); if it is already selected, omit element_description; console commands: no nested single quotes; Enter only submits (click live-filter results)
- agent.wait(time)  # visible progress/load only"""

DESKTOP_ENVIRONMENT = "Ubuntu desktop computer-use agent (1920x1080; internet available)."

# Start of the policy and judge system messages; each role's own text follows
# it (see prompt_with_answer.shared_system_prompt). The judge swaps AGENT_CLASS
# for the compact AGENT_METHODS_LIST. The user message ends with a short
# selector naming the role to act as.
SHARED_SYSTEM_PROMPT = f"""{DESKTOP_ENVIRONMENT} The user message gives the task, an optional tutorial, step history, and screenshots, then names your role. Follow only the rules and output format of that role.

{AGENT_CLASS}"""
