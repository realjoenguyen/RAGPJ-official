"""
Parsing utilities shared across GTA1 modules.
Functions borrowed from https://github.com/simular-ai/Agent-S
"""

import ast
import re
from typing import Dict, List, Optional, Tuple


_GROUNDING_ACTION_MARKERS = (
    "agent.click(",
    "agent.hover(",
    "agent.scroll(",
    "agent.drag_and_drop(",
    "agent.highlight_text_span(",
)
_GROUNDING_METHODS = frozenset(
    {
        "click",
        "hover",
        "scroll",
        "drag_and_drop",
        "highlight_text_span",
    }
)


def action_requires_grounding(action_code: str) -> bool:
    """Return whether an agent action needs element-coordinate grounding.

    ``agent.type`` has two valid forms: a described form that grounds and
    clicks its target, and a focused form that types into current keyboard
    focus without touching coordinates. Keep malformed or dynamic described
    actions conservative so they still enter the existing grounding path.
    """
    action_code = action_code or ""
    action = extract_first_agent_function(action_code)
    if not action:
        return any(
            marker in action_code
            for marker in (*_GROUNDING_ACTION_MARKERS, "agent.type(")
        )
    try:
        call = ast.parse(action.strip(), mode="eval").body
    except (SyntaxError, ValueError):
        return any(
            marker in action_code
            for marker in (*_GROUNDING_ACTION_MARKERS, "agent.type(")
        )
    if not (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "agent"
    ):
        return False

    if call.func.attr != "type":
        return call.func.attr in _GROUNDING_METHODS

    seen_keywords = set()
    for keyword in call.keywords:
        if keyword.arg is None or keyword.arg in seen_keywords:
            return True
        seen_keywords.add(keyword.arg)

    if call.args and any(
        keyword.arg == "element_description" for keyword in call.keywords
    ):
        return True

    if call.args:
        description = call.args[0]
        return not (isinstance(description, ast.Constant) and description.value is None)

    description = None
    for keyword in call.keywords:
        if keyword.arg == "element_description":
            description = keyword.value
    if description is not None:
        return not (
            isinstance(description, ast.Constant) and description.value is None
        )
    return False


UBUNTU_APP_SETUP = """import subprocess;
import time;
import pyautogui;

app_code = 'APP_NAME'.strip().lower()
aliases_by_app = {
    'snap-store': (
        'snap-store',
        'snap store',
        'software',
        'ubuntu software',
        'app center',
        'gnome-software',
    ),
}
aliases = set(aliases_by_app.get(app_code, (app_code,)))
aliases.add(app_code.replace('-', ' '))
aliases.add(app_code.replace('_', ' '))

# Dismiss overlays so focus switching starts from the current desktop state.
pyautogui.press('escape');
time.sleep(0.5);

# Switch only to an existing window. `wmctrl -lx` columns are:
# window_id, desktop, host, WM_CLASS, title.
try:
    output = subprocess.check_output(['wmctrl', '-lx'])
except Exception:
    output = b''

lines = output.decode('utf-8', errors='ignore').splitlines();
window_id = None
for line in lines:
    parts = line.split(None, 4)
    if len(parts) < 4:
        continue
    wm_class = parts[3].lower()
    title = parts[4].lower() if len(parts) >= 5 else ''
    haystack = wm_class + ' ' + title
    if any(alias and alias in haystack for alias in aliases):
        window_id = parts[0]
        break

if window_id:
    subprocess.run(['wmctrl', '-ia', window_id])
    subprocess.run(['wmctrl', '-ir', window_id, '-b', 'add,maximized_vert,maximized_horz'])
else:
    # switch_applications assumes the app is already open. Do not launch via
    # Activities search; that creates nondeterministic rollout/live states.
    pyautogui.press('escape')
"""

SET_CELL_VALUES_CMD = """import uno
import subprocess

def identify_document_type(component):
    if component.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
        return "Calc"

    if component.supportsService("com.sun.star.text.TextDocument"):
        return "Writer"

    if component.supportsService("com.sun.star.sheet.PresentationDocument"):
        return "Impress"

    return None

def cell_ref_to_indices(cell_ref):
    column_letters = ''.join(filter(str.isalpha, cell_ref))
    row_number = ''.join(filter(str.isdigit, cell_ref))

    col = sum((ord(char.upper()) - ord('A') + 1) * (26**idx) for idx, char in enumerate(reversed(column_letters))) - 1
    row = int(row_number) - 1
    return col, row

def set_cell_values(new_cell_values: dict[str, str], app_name: str = "Untitled 1", sheet_name: str = "Sheet1"):
    new_cell_values_idx = {{}}
    for k, v in new_cell_values.items():
        try:
            col, row = cell_ref_to_indices(k)
        except:
            col = row = None

        if col is not None and row is not None:
            new_cell_values_idx[(col, row)] = v

    # Clean up previous TCP connections.
    subprocess.run(
        'echo \"password\" | sudo -S ss --kill --tcp state TIME-WAIT sport = :2002',
        shell=True,
        check=True,
        text=True,
        capture_output=True
    )

    # Dynamically allow soffice to listen on port 2002.
    subprocess.run(
        [
            "soffice",
            "--accept=socket,host=localhost,port=2002;urp;StarOffice.Service"
        ]
    )

    local_context = uno.getComponentContext()
    resolver = local_context.ServiceManager.createInstanceWithContext(
        "com.sun.star.bridge.UnoUrlResolver", local_context
    )
    context = resolver.resolve(
        f"uno:socket,host=localhost,port=2002;urp;StarOffice.ComponentContext"
    )
    desktop = context.ServiceManager.createInstanceWithContext(
        "com.sun.star.frame.Desktop", context
    )

    # Collect all LibreOffice-related opened windows.
    documents = []
    for i, component in enumerate(desktop.Components):
        title = component.Title
        doc_type = identify_document_type(component)
        documents.append((i, component, title, doc_type))

    # Find the LibreOffice Calc app and the sheet of interest.
    spreadsheet = [doc for doc in documents if doc[3] == "Calc"]
    selected_spreadsheet = [doc for doc in spreadsheet if doc[2] == app_name]
    if spreadsheet:
        try:
            if selected_spreadsheet:
                spreadsheet = selected_spreadsheet[0][1]
            else:
                spreadsheet = spreadsheet[0][1]

            sheet = spreadsheet.Sheets.getByName(sheet_name)
        except:
            # Locale-named files (e.g. zh "工作表1") never match the default
            # "Sheet1"; a single-sheet document is unambiguous, so fall back
            # to it instead of failing.
            sheet_names = list(spreadsheet.Sheets.ElementNames)
            if len(sheet_names) == 1:
                sheet = spreadsheet.Sheets.getByIndex(0)
            else:
                raise ValueError(f"Could not find sheet {{sheet_name}} in {{app_name}}. Available sheets: {{sheet_names}}")

        for (col, row), value in new_cell_values_idx.items():
            cell = sheet.getCellByPosition(col, row)

            # Set the cell value.
            if isinstance(value, bool):
                cell.Value = 1 if value else 0
            elif isinstance(value, (int, float)):
                cell.Value = value
            elif isinstance(value, str):
                if value.startswith("="):
                    cell.Formula = value
                else:
                    cell.String = value
            elif value is None:
                cell.clearContents(0)
            else:
                raise ValueError(f"Unsupported cell value type: {{type(value)}}")

    else:
        raise ValueError(f"Could not find LibreOffice Calc app corresponding to {{app_name}}.")

set_cell_values(new_cell_values={cell_values}, app_name="{app_name}", sheet_name="{sheet_name}")
"""


def compact_error_preview(text: str, max_len: int = 300) -> str:
    """Return a single-line preview suitable for exception messages."""
    normalized = re.sub(r"\s+", " ", (text or "").strip())
    if len(normalized) <= max_len:
        return normalized
    return normalized[:max_len] + "...(truncated)"


def parse_single_code_from_string(input_string: str) -> str:
    """
    Parse a single code block from a string.
    Functions borrow from https://github.com/simular-ai/Agent-S/blob/a0c5c9bf0c526119b1f023c8948563c780729428/gui_agents/s2/utils/common_utils.py#L129
    """
    raw_input = input_string or ""
    input_string = raw_input.strip()
    if input_string.strip() in ["WAIT", "DONE", "FAIL"]:
        return input_string.strip()

    # This regular expression will match both ```code``` and ```python code```
    # and capture the `code` part. It uses a non-greedy match for the content inside.
    pattern = r"```(?:\w+\s+)?(.*?)```"
    # Find all non-overlapping matches in the string
    matches = re.findall(pattern, input_string, re.DOTALL)

    # The regex above captures the content inside the triple backticks.
    # The `re.DOTALL` flag allows the dot `.` to match newline characters as well,
    # so the code inside backticks can span multiple lines.

    # matches now contains all the captured code snippets

    codes = []

    for match in matches:
        match = match.strip()
        commands = [
            "WAIT",
            "DONE",
            "FAIL",
        ]  # fixme: updates this part when we have more commands

        if match in commands:
            codes.append(match.strip())
        elif match.split("\n")[-1] in commands:
            if len(match.split("\n")) > 1:
                codes.append("\n".join(match.split("\n")[:-1]))
            codes.append(match.split("\n")[-1])
        else:
            codes.append(match)

    if not codes:
        # Fallback 1: Try to extract from Python list literal (e.g., ['agent.click(...)'])
        list_pattern = r"\[['\"](.*?)['\"]\]"
        list_matches = re.findall(list_pattern, input_string, re.DOTALL)
        if list_matches:
            # Extract the inner content from the list
            inner_content = list_matches[0].strip()
            if inner_content.startswith("agent."):
                return inner_content

        # Fallback 2: Check if the input string itself starts with "agent."
        # This handles cases where the model outputs plain text like "agent.click(...)"
        stripped = input_string.strip()
        if stripped.startswith("agent."):
            return stripped

        preview = compact_error_preview(raw_input, max_len=300)
        raise ValueError(
            f"No code blocks found (len={len(raw_input)}). Preview: {preview!r}"
        )
    return codes[0]


def _fix_early_closed_quote_first_arg(function: str) -> str:
    """
    Fix model output where the first string argument was closed too early and trailing
    words were left outside the string, producing invalid Python.
    E.g. agent.click('LICENSES & IDS' menu item in the navigation bar, 1, 'left')
    -> agent.click('LICENSES & IDS menu item in the navigation bar', 1, 'left')
    Handles both agent. and self.dummy_agent. prefixes.
    """
    # Match: (agent|self.dummy_agent).xxx( 'quoted_phrase' space word word ... , digit , 'left' )
    m = re.match(
        r"((?:agent|self\.dummy_agent)\.\w+\s*\(\s*)'([^']*)'\s+([^,]+)\s*,\s*(\d+)\s*,\s*('left')\s*\)",
        function,
    )
    if not m:
        return function
    prefix, quoted_phrase, rest, num, btn = m.groups()
    rest = rest.strip()
    if not rest:
        return function
    # One string: quoted_phrase + " " + rest; escape any single quotes in rest for the outer single-quoted string
    combined = f"{quoted_phrase} {rest}"
    combined_escaped = combined.replace("\\", "\\\\").replace("'", "\\'")
    return f"{prefix}'{combined_escaped}', {num}, {btn})"


def _fix_quoted_phrase_in_expression_first_arg(function: str) -> str:
    """
    Fix model output that uses an expression as the first argument instead of a single string.
    E.g. agent.click('Travel info' in the top navigation bar, 1, 'left')
    -> agent.click("'Travel info' in the top navigation bar", 1, 'left')
    """
    # Match: agent.xxx( optional_space 'quoted_phrase' space " in " rest_until_comma , ...
    m = re.match(
        r"(agent\.\w+\s*\(\s*)'([^']*)'\s+in\s+(.+?)(\s*,\s*\d+\s*,\s*'left'\s*\))",
        function,
        re.DOTALL,
    )
    if not m:
        return function
    prefix, quoted_phrase, rest, suffix = m.groups()
    # One string: 'quoted_phrase' in rest (escape double quotes in the combined description)
    combined = f"'{quoted_phrase}' in {rest.strip()}"
    combined_escaped = combined.replace('"', '\\"')
    return f'{prefix}"{combined_escaped}"{suffix}'


def _escape_inner_single_quotes_in_first_arg(function: str) -> str:
    """
    Fix the first string argument of agent.xxx(...) when it is single-quoted and
    contains unescaped single quotes (e.g. "Send a 'Do Not Track' request").
    The closing delimiter is only the single quote that is followed by comma or ).
    All other single quotes inside that string are escaped so Python parses it as one string.
    """
    start_pattern = r"(?:agent|self\.dummy_agent)\.\w+\s*\("
    m = re.search(start_pattern, function)
    if not m:
        return function
    pos = m.end()  # position right after '('
    # Skip whitespace
    while pos < len(function) and function[pos] in " \t\n":
        pos += 1
    if pos >= len(function):
        return function

    # Support keyword-first form, e.g.:
    # agent.click(instruction='text with "Send a 'Do Not Track' request"', ...)
    # If first token is "<identifier>=", move to the value.
    ident_match = re.match(r"[A-Za-z_]\w*", function[pos:])
    if ident_match:
        ident_end = pos + ident_match.end()
        look = ident_end
        while look < len(function) and function[look] in " \t\n":
            look += 1
        if look < len(function) and function[look] == "=":
            pos = look + 1
            while pos < len(function) and function[pos] in " \t\n":
                pos += 1
            if pos >= len(function):
                return function

    if function[pos] != "'":
        return function  # first arg value is not single-quoted
    pos += 1
    out = function[:pos]
    while pos < len(function):
        c = function[pos]
        if c == "\\":
            out += c
            pos += 1
            if pos < len(function):
                out += function[pos]
                pos += 1
            continue
        if c == "'":
            look = pos + 1
            while look < len(function) and function[look] in " \t\n":
                look += 1
            if look >= len(function) or function[look] in ",)":
                out += "'"
                pos += 1
                out += function[pos:]
                return out
            out += "\\'"
            pos += 1
            continue
        out += c
        pos += 1
    return function


def _fix_unescaped_quotes_in_string_kwargs(function: str) -> str:
    """Fix unescaped quotes inside keyword argument string values.

    Handles cases where models generate text with inner unescaped quotes, e.g.:
      agent.type(desc="foo", text="=$A$1 & ": " & TEXT(A2, "0.00")")
    The ``text=`` value contains unescaped ``"`` that break Python parsing.

    Uses known kwarg names as boundary markers to determine where each
    string value actually ends, then escapes inner quotes.
    """
    _KNOWN_KWARGS = [
        "element_description",
        "text",
        "overwrite",
        "enter",
        "instruction",
        "starting_description",
        "ending_description",
        "starting_phrase",
        "ending_phrase",
        "direction",
        "amount",
        "clicks",
        "button",
    ]

    # Regex to find kwarg="  or  kwarg='
    _kwarg_value_re = re.compile(
        r"\b(" + "|".join(re.escape(k) for k in _KNOWN_KWARGS) + r')\s*=\s*(["\'])'
    )
    # Regex to find  , next_kwarg=  boundaries
    _boundary_re = re.compile(
        r",\s*(?:" + "|".join(re.escape(k) for k in _KNOWN_KWARGS) + r")\s*="
    )

    matches = list(_kwarg_value_re.finditer(function))
    if not matches:
        return function

    # Process in reverse order to preserve character positions after edits
    for m in reversed(matches):
        quote_char = m.group(2)
        content_start = m.end()  # position right after the opening quote

        # Determine where this kwarg's string value ends.
        # Option A: next  , kwarg=  boundary
        # Option B: closing  quote + )  at end of function call
        close_pos = None

        boundary = _boundary_re.search(function, content_start)
        if boundary:
            # The region from content_start to the comma should end with
            # the closing quote (possibly preceded by whitespace).
            region = function[content_start : boundary.start()].rstrip()
            if region.endswith(quote_char):
                close_pos = content_start + len(region) - 1

        if close_pos is None:
            # Look for  quote )  at the end of the function string
            end_re = re.compile(re.escape(quote_char) + r"\s*\)\s*$")
            end_match = end_re.search(function, content_start)
            if end_match:
                close_pos = end_match.start()

        if close_pos is None or close_pos <= content_start:
            continue

        inner = function[content_start:close_pos]

        # Check whether inner content has unescaped quotes of the same type
        test = inner.replace("\\" + quote_char, "")
        if quote_char not in test:
            continue

        # Escape: protect already-escaped quotes, escape the rest, restore
        sentinel = "\x00_ESC_Q_\x00"
        escaped = inner.replace("\\" + quote_char, sentinel)
        escaped = escaped.replace(quote_char, "\\" + quote_char)
        escaped = escaped.replace(sentinel, "\\" + quote_char)

        function = function[:content_start] + escaped + function[close_pos:]

    return function


def _fix_kwargs_with_triple_quotes(function: str) -> str:
    """Re-wrap kwarg string values using triple double-quotes.

    Handles cases where shell commands with mixed quote styles produce
    un-parseable Python, e.g.::

        agent.type(text='echo "1" | awk \\\\'{print $0}\\\\' > f', enter=True)

    Uses known kwarg names and boolean/numeric kwargs as boundary markers to
    find the raw text of each string value, then wraps it with triple quotes.
    """
    _KNOWN_KWARGS = [
        "element_description",
        "text",
        "overwrite",
        "enter",
        "instruction",
        "starting_description",
        "ending_description",
        "starting_phrase",
        "ending_phrase",
        "direction",
        "amount",
        "clicks",
        "button",
        "button_type",
        "num_clicks",
        "shift",
        "keys",
        "hold_keys",
        "press_keys",
        "app_or_filename",
        "reason",
    ]
    _BOOL_NUM_KWARGS = {
        "overwrite",
        "enter",
        "shift",
        "clicks",
        "num_clicks",
        "amount",
    }

    # Find kwarg= positions
    kwarg_re = re.compile(
        r"\b(" + "|".join(re.escape(k) for k in _KNOWN_KWARGS) + r")\s*="
    )
    matches = list(kwarg_re.finditer(function))
    if not matches:
        return function

    # Build list of (kwarg_name, value_start, value_end) spans
    # value_start is right after '=', value_end is just before the next ', kwarg=' or final ')'
    spans = []
    for i, m in enumerate(matches):
        val_start = m.end()
        # skip whitespace after =
        while val_start < len(function) and function[val_start] in " \t":
            val_start += 1
        if i + 1 < len(matches):
            # value ends before the comma preceding the next kwarg
            next_start = matches[i + 1].start()
            val_end = next_start
            # walk back over whitespace and comma
            while val_end > val_start and function[val_end - 1] in " \t\n":
                val_end -= 1
            if val_end > val_start and function[val_end - 1] == ",":
                val_end -= 1
            while val_end > val_start and function[val_end - 1] in " \t\n":
                val_end -= 1
        else:
            # last kwarg: value ends at the closing ')'
            val_end = len(function) - 1
            while val_end > val_start and function[val_end] in " \t\n":
                val_end -= 1
            if val_end > val_start and function[val_end] == ")":
                pass  # val_end points at ')', we want content before it
            while val_end > val_start and function[val_end - 1] in " \t\n":
                val_end -= 1

        spans.append((m.group(1), val_start, val_end))

    # Process in reverse to preserve positions
    result = function
    for kwarg_name, val_start, val_end in reversed(spans):
        if kwarg_name in _BOOL_NUM_KWARGS:
            continue  # don't touch boolean/numeric values
        raw_val = result[val_start:val_end]
        if not raw_val:
            continue
        # Only process string values (starts with quote)
        first_char = raw_val[0]
        if first_char not in ('"', "'"):
            continue
        # Check if it already parses fine
        test_expr = f"x = {raw_val}"
        try:
            ast.parse(test_expr)
            continue  # this value is fine
        except SyntaxError:
            pass
        # Strip outer quotes (may be partial/broken) and re-wrap with triple quotes
        # Find the actual string content by stripping the opening quote char
        inner = raw_val[1:]
        # Remove trailing quote if present
        if inner.endswith(first_char):
            inner = inner[:-1]
        # Clean up shell-style escaped quotes: \\' -> '
        inner = inner.replace("\\'", "'")
        # Escape any triple-double-quote sequences in the content
        inner = inner.replace('"""', '"\\""')
        new_val = '"""' + inner + '"""'
        # Verify the new value parses
        try:
            ast.parse(f"x = {new_val}")
        except SyntaxError:
            continue  # can't fix this one
        result = result[:val_start] + new_val + result[val_end:]

    return result


def fix_quotes_in_function_string(function: str) -> str:
    """
    Fix quote issues in function strings before AST parsing.
    - Early-closed first arg: agent.click('X' trailing words, 1, 'left') -> one string first arg.
    - Expression-as-first-arg: agent.click('X' in the rest, 1, 'left') -> one string arg.
    - Inner single quotes in first arg: escape so '... "Send a 'Do Not Track' ..." ...' parses.
    - Unescaped quotes in keyword argument values (e.g. formulas in text=).
    - If that yields valid Python, return it; otherwise apply regex-based conversion for other strings.
    """
    # Strategy 0a: fix 'phrase' trailing words, 1, 'left' -> single string first arg (invalid syntax otherwise)
    fixed_early = _fix_early_closed_quote_first_arg(function)
    try:
        ast.parse(fixed_early)
        return fixed_early
    except SyntaxError:
        pass
    # Strategy 0b: fix 'phrase' in location, 1, 'left' -> single string first arg
    fixed_expr = _fix_quoted_phrase_in_expression_first_arg(function)
    try:
        ast.parse(fixed_expr)
        return fixed_expr
    except SyntaxError:
        pass

    fixed_first = _escape_inner_single_quotes_in_first_arg(function)
    try:
        ast.parse(fixed_first)
        return fixed_first
    except SyntaxError:
        pass

    # Strategy 2: fix unescaped quotes inside keyword argument string values
    # (e.g. formulas with inner quotes in text= parameter)
    fixed_kwargs = _fix_unescaped_quotes_in_string_kwargs(function)
    try:
        ast.parse(fixed_kwargs)
        return fixed_kwargs
    except SyntaxError:
        pass

    # Strategy 3: convert single-quoted strings that contain unescaped single quotes to double-quoted.
    pattern = r"'((?:(?!'[,\s)]).)*)'"

    def fix_string(match):
        full_match = match.group(0)
        inner = match.group(1)
        if "'" in inner and re.search(r"(?<!\\)'", inner):
            inner = inner.replace('"', '\\"')
            return '"' + inner + '"'
        return full_match

    converted = re.sub(pattern, fix_string, function)
    try:
        ast.parse(converted)
        return converted
    except SyntaxError:
        pass

    # Strategy 4: re-wrap kwarg string values using triple quotes.
    # Handles shell commands with mixed quote styles that break Python parsing,
    # e.g. text='echo "1" | awk \\'{print $0}'
    # We use known kwarg boundaries to find where each value ends, strip the
    # original quotes, and re-wrap with triple double-quotes.
    triple_fixed = _fix_kwargs_with_triple_quotes(function)
    try:
        ast.parse(triple_fixed)
        return triple_fixed
    except SyntaxError:
        # Never return a transformation that is less parseable than the input.
        return function


def extract_first_agent_function(code_string: str) -> Optional[str]:
    """
    Extract the first agent function call from a code string.
    Functions borrow from https://github.com/simular-ai/Agent-S/blob/a0c5c9bf0c526119b1f023c8948563c780729428/gui_agents/s2/utils/common_utils.py#L189
    Updated to handle escaped quotes inside strings.
    """
    code_string = code_string or ""
    # Use a more robust approach: find the function start, then match balanced parentheses
    # while properly handling strings with escaped quotes
    start_pattern = r"agent\.[a-zA-Z_]+\("
    start_match = re.search(start_pattern, code_string)

    if not start_match:
        return None

    start_pos = start_match.start()
    paren_start = start_match.end() - 1  # Position of opening parenthesis

    # Now we need to find the matching closing parenthesis
    # We'll track parentheses depth, but skip over strings
    depth = 0
    in_single_quote = False
    in_double_quote = False
    escape_next = False

    for i in range(paren_start, len(code_string)):
        char = code_string[i]

        if escape_next:
            escape_next = False
            continue

        if char == "\\":
            escape_next = True
            continue

        if char == "'" and not in_double_quote:
            in_single_quote = not in_single_quote
            continue

        if char == '"' and not in_single_quote:
            in_double_quote = not in_double_quote
            continue

        if not in_single_quote and not in_double_quote:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    # Found matching closing parenthesis
                    return code_string[start_pos : i + 1]

    # No matching closing parenthesis found
    return None


# ---------------------------------------------------------------------------
# Regex-based fallback parser for when AST parsing fails completely
# ---------------------------------------------------------------------------

# Known kwargs across all agent methods
_ALL_KNOWN_KWARGS = [
    "element_description",
    "text",
    "overwrite",
    "enter",
    "instruction",
    "starting_description",
    "ending_description",
    "starting_phrase",
    "ending_phrase",
    "direction",
    "amount",
    "clicks",
    "button",
    "num_clicks",
    "button_type",
    "hold_keys",
]

_KWARG_START_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in _ALL_KNOWN_KWARGS) + r")\s*=\s*"
)


def regex_parse_function_call(function: str) -> Optional[Tuple[str, Dict[str, str]]]:
    """Regex-based fallback parser that extracts method name and kwargs from a
    function call string that is syntactically invalid Python.

    Returns ``(method_name, {kwarg_name: value_string})`` or ``None`` if the
    string doesn't look like a function call at all.

    This handles the common failure mode where string values contain unescaped
    quotes (e.g. formulas, JSON, shell commands) that break ``ast.parse``.
    """
    # Extract method name
    m = re.match(r"^\s*(?:agent|self\.dummy_agent)\.(\w+)\s*\(", function)
    if not m:
        return None
    method_name = m.group(1)

    # Find all kwarg= positions
    kwarg_positions: List[Tuple[int, int, str]] = []  # (match_start, value_start, name)
    for km in _KWARG_START_RE.finditer(function):
        kwarg_positions.append((km.start(), km.end(), km.group(1)))

    if not kwarg_positions:
        return None

    # Find the overall closing paren (last ')' in the string)
    close_paren = function.rfind(")")
    if close_paren == -1:
        close_paren = len(function)

    kwargs: Dict[str, str] = {}

    for i, (kw_start, val_start, kw_name) in enumerate(kwarg_positions):
        # Determine the end of this kwarg's value
        if i + 1 < len(kwarg_positions):
            # Region ends at the comma before the next kwarg
            next_kw_start = kwarg_positions[i + 1][0]
            region = function[val_start:next_kw_start].rstrip()
            # Strip trailing comma
            if region.endswith(","):
                region = region[:-1].rstrip()
        else:
            # Last kwarg — region ends at close paren
            region = function[val_start:close_paren].rstrip()

        # Parse the value
        value = _extract_value(region)
        kwargs[kw_name] = value

    return (method_name, kwargs)


def _extract_value(region: str) -> str:
    """Extract a value from a kwarg region, stripping surrounding quotes."""
    region = region.strip()

    # Boolean / numeric values
    if region in ("True", "False"):
        return region == "True"
    try:
        return int(region)
    except (ValueError, TypeError):
        pass
    try:
        return float(region)
    except (ValueError, TypeError):
        pass

    # List values like ['shift'] or []
    if region.startswith("[") and region.endswith("]"):
        inner = region[1:-1].strip()
        if not inner:
            return []
        # Simple list of quoted strings
        items = re.findall(r"""['"]([^'"]*?)['"]""", inner)
        return items if items else inner

    # String value — strip surrounding quotes
    for q in ('"', "'"):
        if region.startswith(q):
            # Strip the opening and closing quote
            if region.endswith(q):
                return region[1:-1]
            else:
                # Missing closing quote — just strip opening
                return region[1:]

    return region
