from mm_agents.gta1.action_schema import cap_cell_values, validate_key_array
from mm_agents.gta1.utils.parsing_utils import (
    UBUNTU_APP_SETUP,
    SET_CELL_VALUES_CMD,
    compact_error_preview,
    extract_first_agent_function,
    fix_quotes_in_function_string,
    parse_single_code_from_string,
    regex_parse_function_call,
)


import ast
import inspect
import re
from typing import Any, Dict, List, Optional, Tuple, Union


MAX_ABS_SCROLL_CLICKS = 50


def validate_scroll_clicks(clicks: int) -> int:
    """Reject scroll magnitudes that are far outside the documented action space."""
    if isinstance(clicks, bool) or not isinstance(clicks, int):
        raise ValueError("agent.scroll(clicks=...) must use an integer value.")
    if clicks == 0:
        raise ValueError(
            "agent.scroll(clicks=0) has no effect. Use a non-zero integer."
        )
    if abs(clicks) > MAX_ABS_SCROLL_CLICKS:
        raise ValueError(
            f"agent.scroll(clicks={clicks}) is out of range. "
            f"Use a value between -{MAX_ABS_SCROLL_CLICKS} and {MAX_ABS_SCROLL_CLICKS}, "
            "and use multiple smaller scrolls for longer movement."
        )
    return clicks


class DummyAgent:
    def __init__(
        self,
        platform,
    ):
        self.platform = (
            platform  # Dictates how the switch_applications agent action works.
        )

        self.width = 1
        self.height = 1

        self.notes = []

        self.coords1 = None
        self.coords2 = None

    def _check_coords(self, coords, name: str):
        """Helper to check if coordinates are set."""
        if coords is None:
            raise ValueError(
                f"{name} coordinates not set. Call assign_coordinates first."
            )
        return coords

    def generate_coords(self, ref_expr: str, obs: Dict) -> List[int]:
        return [0, 0]

    def generate_text_coords(
        self, phrase: str, obs: Dict, alignment: str = ""
    ) -> List[int]:
        return [0, 0]

    # Takes a description based action and assigns the coordinates for any coordinate based action
    # Raises an error if function can't be parsed
    def assign_coordinates(self, plan: str, obs: Dict):
        # Reset coords from previous action generation
        self.coords1, self.coords2 = None, None

        action = None  # Initialize to avoid "referenced before assignment" error
        try:
            # Extract the function name and args
            # Try "Grounded Action" first (if present), otherwise use "Action:"
            if "Grounded Action" in plan:
                action_text = plan.split("Grounded Action")[-1]
            elif "Action:" in plan:
                action_text = plan.split("Action:")[-1]
            else:
                # Fallback: use the entire plan
                action_text = plan

            action = parse_single_code_from_string(action_text)
            # Try to use extract_first_agent_function for more robust parsing
            # This handles escaped quotes and malformed quotes better than regex
            extracted_action = extract_first_agent_function(action)
            if extracted_action:
                action = extracted_action

            match = re.match(r"(\w+\.\w+)\(", action)
            if match is None:
                raise RuntimeError(
                    f"Could not parse function name from action: {action[:100]}"
                )
            function_name = match.group(1)

            # Try to parse with AST
            # If it fails, the error will be caught and re-raised with more context
            args = self.parse_function_args(action)

        except Exception as e:
            # Use action if available, otherwise use plan excerpt
            action_info = action if action else plan
            action_preview = compact_error_preview(str(action_info), max_len=300)
            raise RuntimeError(
                f"Error in parsing grounded action: {e}. Action preview: {action_preview!r}"
            ) from e

        # arg0 is a description
        if (
            function_name
            in ["agent.click", "agent.type", "agent.scroll", "agent.hover"]
            and len(args) >= 1
            and args[0] is not None
        ):
            self.coords1 = self.generate_coords(args[0], obs)

        # arg0 and arg1 are descriptions
        elif function_name == "agent.drag_and_drop" and len(args) >= 2:
            self.coords1 = self.generate_coords(args[0], obs)
            self.coords2 = self.generate_coords(args[1], obs)

        # arg0 and arg1 are text phrases
        elif function_name == "agent.highlight_text_span" and len(args) >= 2:
            self.coords1 = self.generate_text_coords(args[0], obs, alignment="start")
            self.coords2 = self.generate_text_coords(args[1], obs, alignment="end")

    # Resize from grounding model dim into OSWorld dim (1920 * 1080)
    def resize_coordinates(self, coordinates: List[int]) -> List[int]:
        return [
            round(coordinates[0] * self.width),
            round(coordinates[1] * self.height),
        ]

    # Given a generated ACI function, returns a list of argument values, where descriptions are at the front of the list
    def parse_function_args(self, function: str) -> List[str]:
        # Try to fix quote issues before parsing
        try:
            tree = ast.parse(function)
        except SyntaxError as e:
            # If parsing fails, try fixing quotes and retry
            fixed_function = fix_quotes_in_function_string(function)
            try:
                tree = ast.parse(fixed_function)
            except SyntaxError:
                # Final fallback: regex-based extraction (handles completely
                # broken Python syntax from formulas, JSON, shell commands, etc.)
                return self._regex_fallback_parse(function)
        if not tree.body or not isinstance(tree.body[0], ast.Expr):
            raise ValueError("Invalid function format")
        call_node = tree.body[0].value
        if not isinstance(call_node, ast.Call):
            raise ValueError("Not a function call")

        def safe_eval(node):
            if isinstance(
                node, ast.Constant
            ):  # Handles literals like numbers, strings, etc.
                return node.value
            else:
                return ast.unparse(node)  # Return as a string if not a literal

        match = re.match(r"^\s*(?:\w+\.)?(\w+)\s*\(", function)
        method_name = match.group(1) if match else ""

        resolved_args = {}
        extra_positional_args = []
        parameter_names: List[str] = []

        if method_name and hasattr(self, method_name):
            try:
                parameter_names = list(
                    inspect.signature(getattr(self, method_name)).parameters.keys()
                )
            except (TypeError, ValueError):
                parameter_names = []

        for idx, arg in enumerate(call_node.args):
            value = safe_eval(arg)
            if idx < len(parameter_names):
                resolved_args[parameter_names[idx]] = value
            else:
                extra_positional_args.append(value)

        for kw in call_node.keywords:
            if kw.arg is None:
                continue
            resolved_args[kw.arg] = safe_eval(kw.value)

        grounding_param_order = {
            "click": ["instruction"],
            "hover": ["instruction"],
            "type": ["element_description"],
            "scroll": ["instruction"],
            "drag_and_drop": ["starting_description", "ending_description"],
            "highlight_text_span": ["starting_phrase", "ending_phrase"],
        }

        ordered_args = []
        grounding_names = grounding_param_order.get(method_name, [])

        for name in grounding_names:
            if name in resolved_args:
                ordered_args.append(resolved_args[name])
            else:
                # Grounding param not provided — insert None so callers know
                # grounding is not needed (e.g. agent.type without element_description
                # means "type at current focus").
                ordered_args.append(None)

        for name in parameter_names:
            if name in resolved_args and name not in grounding_names:
                ordered_args.append(resolved_args[name])

        ordered_args.extend(extra_positional_args)
        return ordered_args

    def _regex_fallback_parse(self, function: str) -> List[str]:
        """Last-resort parser using regex when AST parsing fails completely."""
        result = regex_parse_function_call(function)
        if result is None:
            raise SyntaxError(
                f"Failed to parse function (regex fallback also failed). Original: {function[:200]}"
            )
        method_name, kwargs = result

        grounding_param_order = {
            "click": ["instruction"],
            "hover": ["instruction"],
            "type": ["element_description"],
            "scroll": ["instruction"],
            "drag_and_drop": ["starting_description", "ending_description"],
            "highlight_text_span": ["starting_phrase", "ending_phrase"],
        }

        parameter_names: List[str] = []
        if method_name and hasattr(self, method_name):
            try:
                parameter_names = list(
                    inspect.signature(getattr(self, method_name)).parameters.keys()
                )
            except (TypeError, ValueError):
                pass

        grounding_names = grounding_param_order.get(method_name, [])
        ordered_args = []

        for name in grounding_names:
            ordered_args.append(kwargs.get(name))

        for name in parameter_names:
            if name in kwargs and name not in grounding_names:
                ordered_args.append(kwargs[name])

        return ordered_args

    def click(
        self,
        instruction: str,
        num_clicks: int = 1,
        button_type: str = "left",
        hold_keys: List = None,
    ):
        """Click on the element
        Args:
            instruction:str, decribe the element you want to interact with in detail including the visual description and function description. And make it clear and concise. For example you can describe what the element looks like, and what will be the expected result when you interact with it.
            num_clicks:int, number of times to click the element
            button_type:str, which mouse button to press can be "left", "middle", or "right"
            hold_keys:List, list of keys to hold while clicking
        """
        if hold_keys is None:
            hold_keys = []
        validate_key_array("hold_keys", hold_keys, method="click")
        coords1 = self._check_coords(self.coords1, "coords1")
        x, y = self.resize_coordinates(coords1)
        command = "import pyautogui; "

        # TODO: specified duration?
        for k in hold_keys:
            command += f"pyautogui.keyDown({repr(k)}); "
        command += f"""import pyautogui; pyautogui.click({x}, {y}, clicks={num_clicks}, button={repr(button_type)}); """
        for k in hold_keys:
            command += f"pyautogui.keyUp({repr(k)}); "
        # Return pyautoguicode to click on the element
        return command

    def hover(self, instruction: str):
        """Move the cursor to the element WITHOUT clicking. Used for submenu
        parents and hover-reveal UI."""
        coords1 = self._check_coords(self.coords1, "coords1")
        x, y = self.resize_coordinates(coords1)
        return f"import pyautogui; pyautogui.moveTo({x}, {y})"

    def switch_applications(self, app_code):
        """Switch to a different application that is already open
        Args:
            app_code:str the code name of the application to switch to from the provided list of open applications
        """
        if self.platform == "darwin":
            return f"import pyautogui; import time; pyautogui.hotkey('command', 'space', interval=0.5); pyautogui.typewrite({repr(app_code)}); pyautogui.press('enter'); time.sleep(1.0)"
        elif self.platform == "linux":
            return UBUNTU_APP_SETUP.replace("APP_NAME", app_code)
        elif self.platform == "windows":
            return f"import pyautogui; import time; pyautogui.hotkey('win', 'd', interval=0.5); pyautogui.typewrite({repr(app_code)}); pyautogui.press('enter'); time.sleep(1.0)"

    def open(self, app_or_filename: str):
        """Open any application or file with name app_or_filename. Use this action to open applications or files on the desktop, do not open manually.
        Args:
            app_or_filename:str, the name of the application or filename to open
        """
        return f"import pyautogui; pyautogui.hotkey('win'); time.sleep(0.5); pyautogui.write({repr(app_or_filename)}); time.sleep(1.0); pyautogui.hotkey('enter'); time.sleep(0.5)"

    @staticmethod
    def _xdotool_type_snippet(text: str) -> str:
        """Generate xdotool type command that correctly handles newlines.

        xdotool 'type' does NOT translate \\n into Return — it types literal
        characters.  We split on newlines and press Return between chunks.

        We set XMODIFIERS and IBUS env vars to disable IBus/input-method
        snooping which can silently swallow xdotool keystrokes on some VMs.

        xdotool/xclip are baked into the VM image (scripts/bake_vm_packages.sh)
        and re-verified at VM start by desktop_env setup, so we assume they're
        present here — no per-keystroke install guard."""
        # Env dict disables IBus interception of xdotool's X11 key events.
        _xdot_env = (
            "{**__import__('os').environ, "
            "'XMODIFIERS': '@im=none', "
            "'IBUS_DISABLE_SNOOPER': '1', "
            "'GTK_IM_MODULE': '', "
            "'QT_IM_MODULE': ''}"
        )
        return (
            f"import subprocess, shutil; "
            f"_text = {repr(text)}; "
            f"_xenv = {_xdot_env}; "
            f"("
            f"[subprocess.run(['xdotool', 'type', '--clearmodifiers', '--delay', '12', '--', _chunk], env=_xenv) or "
            f"(subprocess.run(['xdotool', 'key', 'Return'], env=_xenv) if _i < len(_text.split(chr(10))) - 1 else None) "
            f"for _i, _chunk in enumerate(_text.split(chr(10)))] "
            f"if shutil.which('xdotool') and chr(10) in _text "
            f"else "
            f"subprocess.run(['xdotool', 'type', '--clearmodifiers', '--delay', '12', '--', _text], env=_xenv) "
            f"if shutil.which('xdotool') "
            f"else ("
            f"subprocess.run(['xclip', '-selection', 'clipboard'], input=_text.encode(), check=True), "
            f"time.sleep(0.1), "
            f"pyautogui.hotkey('ctrl', 'v')"
            f")"
            f"); time.sleep(0.3); "
        )

    # Maximum characters allowed in a single type() call.
    MAX_TYPE_LENGTH = 5000

    def type(
        self,
        element_description: Optional[str] = None,
        text: str = "",
        overwrite: bool = False,
        enter: bool = False,
    ):
        """Type text into a specific element
        Args:
            element_description:str, a detailed description of which element to enter text in. This description should be at least a full sentence.
            text:str, the text to type
            overwrite:bool, Assign it to True if the text should overwrite the existing text, otherwise assign it to False. Using this argument clears all text in an element.
            enter:bool, Assign it to True if the enter key should be pressed after typing the text, otherwise assign it to False.
        """
        if len(text) > self.MAX_TYPE_LENGTH:
            raise ValueError(
                f"type() text too long ({len(text)} chars, max {self.MAX_TYPE_LENGTH}). "
                "This is likely degenerate LLM output."
            )

        if self.coords1 is not None:
            # If a node is found, retrieve its coordinates and size
            # Start typing at the center of the element

            coords1 = self._check_coords(self.coords1, "coords1")
            x, y = self.resize_coordinates(coords1)

            command = "import pyautogui; import time; "
            command += f"pyautogui.click({x}, {y}); time.sleep(0.5); "

            if overwrite:
                command += (
                    "pyautogui.hotkey('ctrl', 'a'); pyautogui.press('backspace'); "
                    "time.sleep(0.3); "
                    f"pyautogui.click({x}, {y}); time.sleep(0.3); "
                )

            command += self._xdotool_type_snippet(text)

            if enter:
                command += "pyautogui.press('enter'); "
        else:
            # If no element is found, start typing at the current cursor location
            command = "import pyautogui; import time; "

            if overwrite:
                command += (
                    "pyautogui.hotkey('ctrl', 'a'); pyautogui.press('backspace'); "
                    "time.sleep(0.3); "
                )

            command += self._xdotool_type_snippet(text)

            if enter:
                command += "pyautogui.press('enter'); "

        return command

    def drag_and_drop(
        self, starting_description: str, ending_description: str, hold_keys: List = None
    ):
        """Drag from the starting description to the ending description
        Args:
            starting_description:str, a very detailed description of where to start the drag action. This description should be at least a full sentence. And make it clear and concise.
            ending_description:str, a very detailed description of where to end the drag action. This description should be at least a full sentence. And make it clear and concise.
            hold_keys:List list of keys to hold while dragging
        """
        if hold_keys is None:
            hold_keys = []
        validate_key_array("hold_keys", hold_keys, method="drag_and_drop")
        coords1 = self._check_coords(self.coords1, "coords1")
        coords2 = self._check_coords(self.coords2, "coords2")
        x1, y1 = self.resize_coordinates(coords1)
        x2, y2 = self.resize_coordinates(coords2)

        command = "import pyautogui; "

        command += f"pyautogui.moveTo({x1}, {y1}); "
        # TODO: specified duration?
        for k in hold_keys:
            command += f"pyautogui.keyDown({repr(k)}); "
        command += f"pyautogui.dragTo({x2}, {y2}, duration=1.); pyautogui.mouseUp(); "
        for k in hold_keys:
            command += f"pyautogui.keyUp({repr(k)}); "

        # Return pyautoguicode to drag and drop the elements

        return command

    def highlight_text_span(self, starting_phrase: str, ending_phrase: str):
        """Highlight a text span between a provided starting phrase and ending phrase. Use this to highlight words, lines, and paragraphs.
        Args:
            starting_phrase:str, the phrase that denotes the start of the text span you want to highlight. If you only want to highlight one word, just pass in that single word.
            ending_phrase:str, the phrase that denotes the end of the text span you want to highlight. If you only want to highlight one word, just pass in that single word.
        """

        coords1 = self._check_coords(self.coords1, "coords1")
        coords2 = self._check_coords(self.coords2, "coords2")
        x1, y1 = coords1
        x2, y2 = coords2

        command = "import pyautogui; "
        command += f"pyautogui.moveTo({x1}, {y1}); "
        command += f"pyautogui.dragTo({x2}, {y2}, duration=1.); pyautogui.mouseUp(); "

        # Return pyautoguicode to drag and drop the elements
        return command

    def set_cell_values(
        self, cell_values: Dict[str, Any], app_name: str, sheet_name: str
    ):
        """Use this to set individual cell values in a spreadsheet. For example, setting A2 to "hello" would be done by passing {"A2": "hello"} as cell_values. The sheet must be opened before this command can be used.
        Args:
            cell_values: Dict[str, Any], A dictionary of cell values to set in the spreadsheet. The keys are the cell coordinates in the format "A1", "B2", etc.
                Supported value types include: float, int, string, bool, formulas.
            app_name: str, The name of the spreadsheet application. For example, "Some_sheet.xlsx".
            sheet_name: str, The name of the sheet in the spreadsheet. For example, "Sheet1".
        """
        return SET_CELL_VALUES_CMD.format(
            cell_values=cap_cell_values(cell_values),
            app_name=app_name,
            sheet_name=sheet_name,
        )

    def scroll(self, instruction: str, clicks: int, shift: bool = False):
        """Scroll the element in the specified direction
        Args:
            instruction:str, a very detailed description of which element to enter scroll in. This description should be at least a full sentence. And make it clear and concise.
            clicks:int, the number of clicks to scroll can be positive (up) or negative (down).
            shift:bool, whether to use shift+scroll for horizontal scrolling
        """
        clicks = validate_scroll_clicks(clicks)

        coords1 = self._check_coords(self.coords1, "coords1")
        x, y = self.resize_coordinates(coords1)

        if shift:
            return f"import pyautogui; import time; pyautogui.moveTo({x}, {y}); time.sleep(0.5); pyautogui.hscroll({clicks})"
        else:
            return f"import pyautogui; import time; pyautogui.moveTo({x}, {y}); time.sleep(0.5); pyautogui.vscroll({clicks})"

    def hotkey(self, keys: List):
        """Press a hotkey combination
        Args:
            keys:List the keys to press in combination in a list format (e.g. ['ctrl', 'c'])
        """
        validate_key_array("keys", keys, method="hotkey")
        # add quotes around the keys
        keys = [f"'{key}'" for key in keys]
        return f"import pyautogui; pyautogui.hotkey({', '.join(keys)})"

    def hold_and_press(self, hold_keys: List, press_keys: List):
        """Hold a list of keys and press a list of keys
        Args:
            hold_keys:List, list of keys to hold
            press_keys:List, list of keys to press in a sequence
        """

        validate_key_array("hold_keys", hold_keys, method="hold_and_press")
        validate_key_array("press_keys", press_keys, method="hold_and_press")
        press_keys_str = "[" + ", ".join([f"'{key}'" for key in press_keys]) + "]"
        command = "import pyautogui; "
        for k in hold_keys:
            command += f"pyautogui.keyDown({repr(k)}); "
        command += f"pyautogui.press({press_keys_str}); "
        for k in hold_keys:
            command += f"pyautogui.keyUp({repr(k)}); "

        return command

    def wait(self, time: float):
        """Wait for a specified amount of time
        Args:
            time:float the amount of time to wait in seconds
        """
        return f"""import time; time.sleep({time})"""

    def done(
        self,
        return_value: Optional[Union[Dict, str, List, Tuple, int, float, bool]] = None,
    ):
        """End the current task with a success and the required return value"""
        self.returned_info = return_value
        return """DONE"""

    def fail(self):
        """End the current task with a failure, and replan the whole task."""
        return """FAIL"""

    def answer(self, answer_text: str):
        """Submit a final ScienceBoard answer."""
        return f"agent.answer(answer_text={answer_text!r})"

    def run_python(self, code):
        return code

    def fast_open_terminal(self, *args, **kwargs):
        app_or_filename = "terminal"
        return f"import time; import pyautogui; pyautogui.hotkey('ctrl', 's'); time.sleep(0.5); pyautogui.hotkey('alt', 'f4'); time.sleep(0.5); pyautogui.hotkey('win'); time.sleep(0.5); pyautogui.write({repr(app_or_filename)}); time.sleep(1.0); pyautogui.hotkey('enter'); time.sleep(0.5)"
