from mm_agents.gta1.action_schema import cap_cell_values, validate_key_array
from mm_agents.gta1.DummyAgent import DummyAgent, validate_scroll_clicks
from mm_agents.gta1.LMMAgent import LMMAgent
from mm_agents.gta1.utils.parsing_utils import (
    UBUNTU_APP_SETUP,
    SET_CELL_VALUES_CMD,
    extract_first_agent_function,
    fix_quotes_in_function_string,
    parse_single_code_from_string,
    regex_parse_function_call,
)
from mm_agents.gta1.utils.llm_utils import call_llm_safe


from PIL import Image


import ast
import base64
import inspect
import logging
import os
import re
import textwrap
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple, Union

# Logger instance (can be set externally, defaults to module logger)
logger = logging.getLogger("desktopenv.agent")

# SET_CELL_VALUES_CMD imported from utils.parsing_utils


class OSWorldACI:
    """
    OSWorldACI converts text-based actions into clickable coordinates.
    classes borrow from https://github.com/simular-ai/Agent-S/blob/a0c5c9bf0c526119b1f023c8948563c780729428/gui_agents/s2/agents/grounding.py#L159
    """

    def _check_coords(self, coords, name: str):
        """Helper to check if coordinates are set."""
        if coords is None:
            raise ValueError(
                f"{name} coordinates not set. Call assign_coordinates first."
            )
        return coords

    PHRASE_TO_WORD_COORDS_PROMPT = textwrap.dedent(
        """
    You are an expert in graphical user interfaces. Your task is to process a phrase of text, and identify the most relevant word on the computer screen.
    You are provided with a phrase, a table with all the text on the screen, and a screenshot of the computer screen. You will identify the single word id that is best associated with the provided phrase.
    This single word must be displayed on the computer screenshot, and its location on the screen should align with the provided phrase.
    Each row in the text table provides 2 pieces of data in the following order. 1st is the unique word id. 2nd is the corresponding word.

    To be successful, it is very important to follow all these rules:
    1. First, think step by step and generate your reasoning about which word id to click on.
    2. Then, output the unique word id. Remember, the word id is the 1st number in each row of the text table.
    3. If there are multiple occurrences of the same word, use the surrounding context in the phrase to choose the correct one. Pay very close attention to punctuation and capitalization.

    """
    )

    OCR_TEXT_SPAN_SELECTOR_PROMPT = textwrap.dedent(
        """
    Select the word id that matches the requested phrase edge in the provided
    OCR table and screenshot. Reply with exactly one non-negative integer word
    id. Do not include reasoning, labels, punctuation, or any other text.
    """
    )

    def __init__(
        self,
        platform: str = "linux",
        width: int = 1920,
        height: int = 1080,
        model: str = "o3",
        vllm_policy_base_url: Optional[str] = None,
        vllm_policy_api_key: Optional[str] = None,
    ):
        self.platform = (
            platform  # Dictates how the switch_applications agent action works.
        )

        # Try to use vLLM if available (from args or env), otherwise fall back to OpenAI
        vllm_policy_base_url = (
            vllm_policy_base_url
            or os.environ.get("VLLM_POLICY_BASE_URL")
            or os.environ.get("VLLM_PLANNER_BASE_URL")
        )
        vllm_policy_api_key = (
            vllm_policy_api_key
            or os.environ.get("VLLM_POLICY_API_KEY", "EMPTY")
            or os.environ.get("VLLM_PLANNER_API_KEY", "EMPTY")
        )
        openai_api_key = os.environ.get("OPENAI_API_KEY")

        if vllm_policy_base_url:
            # Use vLLM if vLLM server is configured (supports Qwen, OpenCUA, etc.)
            engine_params_for_generation = {
                "engine_type": "qwen_vllm",
                "model": model,
                "base_url": vllm_policy_base_url,
                "api_key": vllm_policy_api_key,
            }
        elif openai_api_key:
            # Fall back to OpenAI if API key is available
            engine_params_for_generation = {
                "engine_type": "openai",
                "model": model,
                "base_url": "",
                "api_key": openai_api_key,
            }
        else:
            # Use dummy OpenAI config (will fail on actual use)
            engine_params_for_generation = {
                "engine_type": "openai",
                "model": model,
                "base_url": "",
                "api_key": "dummy-key-not-set",
            }

        # Configure scaling
        self.width = width
        self.height = height

        # Maintain state for save_to_knowledge
        self.notes = []

        # Coordinates used during ACI execution
        self.coords1 = None
        self.coords2 = None

        # Configure text grounding agent
        self._text_span_engine_params = dict(engine_params_for_generation)
        self.text_span_agent = LMMAgent(
            engine_params=engine_params_for_generation,
            system_prompt=self.PHRASE_TO_WORD_COORDS_PROMPT,
        )

        self.dummy_agent = DummyAgent(platform=platform)

    # Given the state and worker's referring expression, use the grounding model to generate (x,y)
    def generate_coords(self, ref_expr: str, obs: Dict, request_vllm) -> List[int]:
        return request_vllm(image=obs["screenshot"], prompt=ref_expr)

    def generate_coordinate_pair(
        self,
        first_ref_expr: str,
        second_ref_expr: str,
        obs: Dict,
        request_vllm,
    ) -> Tuple[List[int], List[int]]:
        """Ground two independent descriptions concurrently."""
        with ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="coordinate-pair-grounding"
        ) as executor:
            first_future = executor.submit(
                self.generate_coords, first_ref_expr, obs, request_vllm
            )
            second_future = executor.submit(
                self.generate_coords, second_ref_expr, obs, request_vllm
            )
            return first_future.result(), second_future.result()

    def _ground_text_span_endpoint(
        self,
        phrase: str,
        obs: Dict,
        request_vllm,
        *,
        alignment: str,
    ) -> List[int]:
        """Ground one text-span edge with the dedicated grounding model.

        ``request_vllm`` returns normalized coordinates, while
        ``highlight_text_span`` consumes screen pixels directly.
        """
        if alignment == "start":
            edge, position = "left", "first"
        elif alignment == "end":
            edge, position = "right", "last"
        else:
            raise ValueError(f"Unsupported text-span alignment: {alignment!r}")

        prompt = (
            f"the {edge} edge of the {position} word in the visible text phrase "
            f"{phrase!r}"
        )
        normalized = request_vllm(image=obs["screenshot"], prompt=prompt)
        try:
            x, y = float(normalized[0]), float(normalized[1])
        except (TypeError, ValueError, IndexError) as exc:
            raise ValueError(
                f"Invalid grounding coordinates for text span {phrase!r}: {normalized!r}"
            ) from exc
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError(
                f"Out-of-range grounding coordinates for text span {phrase!r}: "
                f"{normalized!r}"
            )
        return [
            min(max(round(x * self.width), 0), self.width - 1),
            min(max(round(y * self.height), 0), self.height - 1),
        ]

    def _generate_text_span_coords_with_grounding(
        self,
        starting_phrase: str,
        ending_phrase: str,
        obs: Dict,
        request_vllm,
    ) -> Tuple[List[int], List[int]]:
        """Ground both endpoints concurrently after OCR-list index failure."""
        with ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="text-span-grounding"
        ) as executor:
            start_future = executor.submit(
                self._ground_text_span_endpoint,
                starting_phrase,
                obs,
                request_vllm,
                alignment="start",
            )
            end_future = executor.submit(
                self._ground_text_span_endpoint,
                ending_phrase,
                obs,
                request_vllm,
                alignment="end",
            )
            start_coords = start_future.result()
            end_coords = end_future.result()
        if start_coords == end_coords:
            raise ValueError(
                "Grounding returned identical text-span endpoints; refusing a "
                "zero-length drag"
            )
        return start_coords, end_coords

    # Calls pytesseract to generate word level bounding boxes for text grounding
    def get_ocr_elements(self, b64_image_data: Union[str, bytes]) -> Tuple[str, List]:
        # Import lazily: pytesseract imports pandas/pytz, which is expensive on
        # shared filesystems and can stall every worker before VM launch.
        import pytesseract
        from pytesseract import Output

        if isinstance(b64_image_data, str):
            image = Image.open(BytesIO(base64.b64decode(b64_image_data)))
        else:
            image = Image.open(BytesIO(b64_image_data))
        image_data = pytesseract.image_to_data(image, output_type=Output.DICT)

        # Clean text by removing leading and trailing spaces and non-alphabetical characters, but keeping punctuation
        for i, word in enumerate(image_data["text"]):
            image_data["text"][i] = re.sub(
                r"^[^a-zA-Z\s.,!?;:\-\+]+|[^a-zA-Z\s.,!?;:\-\+]+$", "", word
            )
        ocr_elements = []
        ocr_table = "Text Table:\nWord id\tText\n"
        # Obtain the <id, text, group number, word number> for each valid element
        grouping_map = defaultdict(list)
        ocr_id = 0
        for i in range(len(image_data["text"])):
            block_num = image_data["block_num"][i]
            if image_data["text"][i]:
                grouping_map[block_num].append(image_data["text"][i])
                ocr_table += f"{ocr_id}\t{image_data['text'][i]}\n"
                ocr_elements.append(
                    {
                        "id": ocr_id,
                        "text": image_data["text"][i],
                        "group_num": block_num,
                        "word_num": len(grouping_map[block_num]),
                        "left": image_data["left"][i],
                        "top": image_data["top"][i],
                        "width": image_data["width"][i],
                        "height": image_data["height"][i],
                    }
                )
                ocr_id += 1

        return ocr_table, ocr_elements

    # Given the state and worker's text phrase, generate the coords of the first/last word in the phrase
    def generate_text_coords(
        self, phrase: str, obs: Dict, alignment: str = ""
    ) -> List[int]:
        ocr_table, ocr_elements = self.get_ocr_elements(obs["screenshot"])

        alignment_prompt = ""
        if alignment == "start":
            alignment_prompt = "**Important**: Output the word id of the FIRST word in the provided phrase.\n"
        elif alignment == "end":
            alignment_prompt = "**Important**: Output the word id of the LAST word in the provided phrase.\n"

        # Load LLM prompt
        self.text_span_agent.reset()
        self.text_span_agent.add_message(
            alignment_prompt + "Phrase: " + phrase + "\n" + ocr_table, role="user"
        )
        self.text_span_agent.add_message(
            "Screenshot:\n", image_content=obs["screenshot"], role="user"
        )

        # Obtain the target element
        response = call_llm_safe(self.text_span_agent)
        # print("TEXT SPAN AGENT RESPONSE:", response)
        numericals = re.findall(r"\d+", response)
        if len(numericals) > 0:
            text_id = int(numericals[-1])
        else:
            text_id = 0
        elem = ocr_elements[text_id]

        # Compute the element coordinates
        if alignment == "start":
            coords = [elem["left"], elem["top"] + (elem["height"] // 2)]
        elif alignment == "end":
            coords = [elem["left"] + elem["width"], elem["top"] + (elem["height"] // 2)]
        else:
            coords = [
                elem["left"] + (elem["width"] // 2),
                elem["top"] + (elem["height"] // 2),
            ]
        return coords

    def _new_text_span_agent(self) -> LMMAgent:
        """Create isolated request state for parallel OCR-list selection."""
        return LMMAgent(
            engine_params=dict(self._text_span_engine_params),
            system_prompt=self.OCR_TEXT_SPAN_SELECTOR_PROMPT,
        )

    def _select_ocr_text_coords(
        self,
        phrase: str,
        alignment: str,
        screenshot: Union[str, bytes],
        ocr_table: str,
        ocr_elements: List[Dict],
    ) -> List[int]:
        """Select one bounded OCR word ID with a short isolated LLM call."""
        if not ocr_elements:
            raise IndexError("OCR returned no text elements")

        phrase_tokens = set(re.findall(r"[a-z0-9]+", phrase.casefold()))
        ocr_tokens = {
            token
            for elem in ocr_elements
            for token in re.findall(r"[a-z0-9]+", str(elem["text"]).casefold())
        }
        if phrase_tokens and phrase_tokens.isdisjoint(ocr_tokens):
            raise IndexError(
                f"OCR contains none of the requested phrase tokens for {phrase!r}"
            )

        if alignment == "start":
            edge_prompt = "Output the word id of the FIRST word in the phrase."
        elif alignment == "end":
            edge_prompt = "Output the word id of the LAST word in the phrase."
        else:
            raise ValueError(f"Unsupported text-span alignment: {alignment!r}")

        text_span_agent = self._new_text_span_agent()
        text_span_agent.add_message(
            f"{edge_prompt}\nPhrase: {phrase}\n{ocr_table}\n"
            "Output only one integer word id. No explanation or reasoning.",
            role="user",
        )
        text_span_agent.add_message(
            "Screenshot:\n", image_content=screenshot, role="user"
        )
        # This isolated selector deliberately does not use call_llm_safe:
        # engine/transport failures must propagate, not become an empty
        # response that looks like an invalid OCR ID and triggers UI fallback.
        response = text_span_agent.get_response(max_new_tokens=32)
        match = re.fullmatch(r"\s*(\d+)\s*", response or "")
        if match is None:
            raise IndexError(
                f"OCR selector returned a non-ID response for {phrase!r}: "
                f"{(response or '')[:120]!r}"
            )

        text_id = int(match.group(1))
        if not 0 <= text_id < len(ocr_elements):
            raise IndexError(
                f"OCR selector returned word id {text_id} for {phrase!r}; "
                f"valid range is 0..{len(ocr_elements) - 1}"
            )
        elem = ocr_elements[text_id]

        if alignment == "start":
            return [elem["left"], elem["top"] + (elem["height"] // 2)]
        return [
            elem["left"] + elem["width"],
            elem["top"] + (elem["height"] // 2),
        ]

    def _generate_text_span_coords_with_ocr(
        self,
        starting_phrase: str,
        ending_phrase: str,
        obs: Dict,
    ) -> Tuple[List[int], List[int]]:
        """Run Tesseract once, then select both OCR endpoints concurrently."""
        ocr_table, ocr_elements = self.get_ocr_elements(obs["screenshot"])
        with ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="text-span-ocr-selector"
        ) as executor:
            start_future = executor.submit(
                self._select_ocr_text_coords,
                starting_phrase,
                "start",
                obs["screenshot"],
                ocr_table,
                ocr_elements,
            )
            end_future = executor.submit(
                self._select_ocr_text_coords,
                ending_phrase,
                "end",
                obs["screenshot"],
                ocr_table,
                ocr_elements,
            )
            outcomes = []
            failures = []
            for future in (start_future, end_future):
                try:
                    outcomes.append(future.result())
                except Exception as exc:  # keep both endpoint outcomes observable
                    outcomes.append(None)
                    failures.append(exc)

        # A transport/runtime failure must never be hidden by a peer's invalid
        # OCR index. Only an all-IndexError failure set may enter UI fallback.
        for failure in failures:
            if not isinstance(failure, IndexError):
                raise failure
        if failures:
            raise failures[0]
        return outcomes[0], outcomes[1]

    def generate_text_span_coords(
        self,
        starting_phrase: str,
        ending_phrase: str,
        obs: Dict,
        request_vllm,
    ) -> Tuple[List[int], List[int]]:
        """Prefer OCR-list grounding; use UI grounding on invalid OCR index."""
        try:
            return self._generate_text_span_coords_with_ocr(
                starting_phrase, ending_phrase, obs
            )
        except IndexError as exc:
            logger.warning(
                "OCR text-span selection failed (%s); falling back to UI grounding",
                exc,
            )
            return self._generate_text_span_coords_with_grounding(
                starting_phrase, ending_phrase, obs, request_vllm
            )

    def sync_screen_size(self, obs: Optional[Dict]) -> None:
        """Scale normalized grounding coords to the real screen size.

        ScienceBoard VMs are 1260x784, not the 1920x1080 OSWorld default.
        Keeps the current size when the screenshot is missing or unreadable.
        """
        screenshot = (obs or {}).get("screenshot")
        if hasattr(screenshot, "shape"):
            self.height, self.width = screenshot.shape[:2]
            return
        if isinstance(screenshot, str):
            try:
                screenshot = base64.b64decode(screenshot)
            except ValueError:
                return
        if isinstance(screenshot, bytes):
            try:
                self.width, self.height = Image.open(BytesIO(screenshot)).size
            except OSError:
                pass

    # Takes a description based action and assigns the coordinates for any coordinate based action
    # Raises an error if function can't be parsed
    def compute_coordinates(self, plan: str, obs: Dict, request_vllm):
        """Parse `plan` and return `(coords1, coords2)` without mutating self.

        Thread-safe variant of `assign_coordinates`: callable concurrently
        for K candidates in parallel GT-Rollout. `generate_coords` is a
        stateless wrapper around `request_vllm`, and `parse_function_args`
        uses only locals, so K concurrent invocations batch safely inside
        vLLM without racing on `self.coords1/2`.

        Returns (coords1, coords2) where either may be None for actions
        that don't need that coordinate. Raises on parse / validation
        failures (same conditions as `assign_coordinates`).
        """
        coords1 = None
        coords2 = None
        plan = plan or ""
        # Callers eval the returned coords through resize_coordinates.
        # Every parallel caller passes the same screenshot, so this is race-free.
        self.sync_screen_size(obs)
        try:
            if "Grounded Action" in plan:
                action_text = plan.split("Grounded Action")[-1]
            elif "Action:" in plan:
                action_text = plan.split("Action:")[-1]
            else:
                action_text = plan
            action = parse_single_code_from_string(action_text)
            extracted_action = extract_first_agent_function(action)
            if extracted_action:
                action = extracted_action
            match = re.match(r"(\w+\.\w+)\(", action)
            if match is None:
                raise RuntimeError(
                    f"Could not parse function name from action: {action[:100]}"
                )
            function_name = match.group(1)
            args = self.parse_function_args(action)
        except Exception as e:
            raise RuntimeError(
                f"Error in parsing grounded action: {e}. Plan excerpt: {plan}"
            ) from e

        if (
            function_name
            in ["agent.click", "agent.type", "agent.scroll", "agent.hover"]
            and len(args) >= 1
            and args[0] is not None
        ):
            coords1 = self.generate_coords(args[0], obs, request_vllm)
        elif function_name == "agent.drag_and_drop" and len(args) >= 2:
            coords1, coords2 = self.generate_coordinate_pair(
                args[0], args[1], obs, request_vllm
            )
        elif function_name == "agent.highlight_text_span" and len(args) >= 2:
            coords1, coords2 = self.generate_text_span_coords(
                args[0], args[1], obs, request_vllm
            )

        if function_name in ["agent.click", "agent.scroll", "agent.hover"]:
            if coords1 is None:
                raise RuntimeError(
                    f"Action {function_name} requires a description argument for grounding. "
                    f"Parsed args: {args}. Plan excerpt: {plan[:200]}"
                )
        elif function_name == "agent.drag_and_drop":
            if coords1 is None or coords2 is None:
                raise RuntimeError(
                    f"Action {function_name} requires two description arguments. "
                    f"Parsed args: {args}. Plan excerpt: {plan[:200]}"
                )
        elif function_name == "agent.highlight_text_span":
            if coords1 is None or coords2 is None:
                raise RuntimeError(
                    f"Action {function_name} requires two text arguments. "
                    f"Parsed args: {args}. Plan excerpt: {plan[:200]}"
                )
        return coords1, coords2

    def assign_coordinates(self, plan: str, obs: Dict, request_vllm):
        plan = plan or ""
        # Reset coords from previous action generation
        self.coords1, self.coords2 = None, None
        self.sync_screen_size(obs)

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
            raise RuntimeError(
                f"Error in parsing grounded action: {e}. Plan excerpt: {plan}"
            ) from e

        # arg0 is a description
        if (
            function_name
            in ["agent.click", "agent.type", "agent.scroll", "agent.hover"]
            and len(args) >= 1
            and args[0] is not None
        ):
            if logger:
                logger.info(
                    f"Calling grounding model for {function_name} with description: {args[0]}"
                )
            self.coords1 = self.generate_coords(args[0], obs, request_vllm)
        # arg0 and arg1 are descriptions
        elif function_name == "agent.drag_and_drop" and len(args) >= 2:
            if logger:
                logger.info(
                    f"Calling grounding model for {function_name} with descriptions: {args[0]}, {args[1]}"
                )
            self.coords1, self.coords2 = self.generate_coordinate_pair(
                args[0], args[1], obs, request_vllm
            )
        # arg0 and arg1 are text phrases
        elif function_name == "agent.highlight_text_span" and len(args) >= 2:
            if logger:
                logger.info(
                    f"Resolving OCR-list endpoints for {function_name} with UI grounding fallback"
                )
            self.coords1, self.coords2 = self.generate_text_span_coords(
                args[0], args[1], obs, request_vllm
            )
        else:
            if logger:
                logger.info(
                    f"Action {function_name} does not require grounding model (no coordinates needed)"
                )

        # Coordinate-requiring actions must have coords set (avoid "coords1 not set" at eval time)
        # agent.type is allowed without coords (types at current focus).
        if function_name in ["agent.click", "agent.scroll", "agent.hover"]:
            if self.coords1 is None:
                raise RuntimeError(
                    f"Action {function_name} requires a description argument for grounding (e.g. instruction=... or element_description=...). "
                    f"Parsed args: {args}. Plan excerpt: {plan[:200]}"
                )
        elif function_name == "agent.drag_and_drop":
            if self.coords1 is None or self.coords2 is None:
                raise RuntimeError(
                    f"Action {function_name} requires two description arguments. Parsed args: {args}. Plan excerpt: {plan[:200]}"
                )
        elif function_name == "agent.highlight_text_span":
            if self.coords1 is None or self.coords2 is None:
                raise RuntimeError(
                    f"Action {function_name} requires two text arguments. Parsed args: {args}. Plan excerpt: {plan[:200]}"
                )

    # Resize from normalized grounding coords into screen pixels (see sync_screen_size)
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
                # Note: _regex_fallback_parse raises SyntaxError if it also fails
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
        """Move the cursor to the element WITHOUT clicking. Use this for
        submenu parents (rows with a ▶ arrow, e.g. Image → Mode → ...),
        tooltips, and any UI that reveals on hover. A normal click on a
        submenu parent does NOT open the submenu — only hover does.
        Args:
            instruction:str, describe the element to hover over (same conventions as click).
        """
        coords1 = self._check_coords(self.coords1, "coords1")
        x, y = self.resize_coordinates(coords1)
        # A menu-opening click can leave the pointer already inside the target
        # row. Moving directly to the same row then emits no meaningful
        # leave/re-enter sequence, so GTK may keep the submenu closed. Cross a
        # nearby row first, return over the target, and dwell long enough for
        # the toolkit's submenu/tooltip timer to fire.
        reentry_offset = 30
        near_radius = 8
        reentry_y = (
            max(0, min(self.height - 1, y - reentry_offset))
            if y >= reentry_offset
            else min(self.height - 1, y + reentry_offset)
        )
        return (
            "import pyautogui; import time; "
            f"_hover_pos = pyautogui.position(); "
            f"_hover_near = (abs(_hover_pos[0] - {x}) <= {near_radius} "
            f"and abs(_hover_pos[1] - {y}) <= {near_radius}); "
            f"pyautogui.moveTo({x}, {reentry_y}, duration=0.1) if _hover_near else None; "
            f"pyautogui.moveTo({x}, {y}, duration=0.2); "
            "time.sleep(0.25)"
        )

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
        # GNOME Activities search only works with filenames, not full paths.
        # Strip any directory components so "/home/user/Desktop/report.xlsx" → "report.xlsx".
        import os as _os

        name = _os.path.basename(app_or_filename) or app_or_filename
        # A task app can map its window after the step screenshot. If that
        # window already has focus, the Super key does not reach GNOME and the
        # name is typed into the app (KAlgebra's input line got 'KAlgebra').
        # Exact title match only: 'KAlgebra - Wikipedia - Mozilla Firefox' must
        # still launch. getoutput never raises; a failed probe launches as before.
        return (
            "import pyautogui; import time; import subprocess; "
            "_active = subprocess.getoutput('timeout 5 xdotool getactivewindow getwindowname 2>/dev/null'); "
            f"(pyautogui.hotkey('win'), time.sleep(0.5), pyautogui.write({repr(name)}), time.sleep(2.0), pyautogui.hotkey('enter'), time.sleep(0.5)) "
            f"if _active.strip().lower() != {repr(name.lower())} else None"
        )

    @staticmethod
    def _type_text_command(text: str, clear: bool = False, delete: bool = True) -> str:
        """Generate pyautogui command to type text.

        Non-ASCII text (CJK, accented chars, etc.): uses xclip clipboard +
        Ctrl+V paste.  xdotool type silently drops CJK characters because they
        have no X11 keysym entries, producing garbled non-deterministic output.

        Pure ASCII text: uses xdotool type, which is more reliable in terminal
        emulators where Ctrl+V means 'literal next character'.

        clear=True selects all before typing (overwrite) and, with delete=True,
        deletes the selection too (a grid app such as Calc or GIMP turns
        Ctrl+A+Backspace into a whole-sheet/image delete, so the no-coords
        path keeps Ctrl+A alone). In a code editor (window title ending in
        "Visual Studio Code" or "TeXstudio") Ctrl+A selects the whole
        document, so there the clear is skipped and only the text already
        selected is replaced; multi-line or non-ASCII text is pasted as one
        block there (Shift+Insert in VS Code, so its terminal takes it too),
        because a Return per line lets the editor's auto-indent stack
        indentation, while single-line ASCII is still typed (the Lean
        extension rewrites typed abbreviations such as \\to).

        xdotool/xclip are verified at VM start by desktop_env setup. Resolve
        them again inside the guest so generated commands do not depend on
        the guest PATH being identical across VM images."""
        # Always define _xenv so the enter-press in type() can reference it.
        _xdot_env = (
            "{**__import__('os').environ, "
            "'XMODIFIERS': '@im=none', "
            "'IBUS_DISABLE_SNOOPER': '1', "
            "'GTK_IM_MODULE': '', "
            "'QT_IM_MODULE': ''}"
        )
        uses_clipboard = any(ord(c) > 127 for c in text)
        lines = text.split("\n")

        def paste(chunk: str, editor: bool = False) -> str:
            encoded = repr(chunk.encode("utf-8"))
            # Write to xclip stdin and close it, but don't wait for xclip
            # to exit — xclip stays alive as clipboard owner until the paste
            # reads from it, so communicate() would deadlock here. Redirect
            # stdout/stderr so that lingering xclip does not keep the VM
            # server's captured /execute pipes open after python exits.
            # Then wait (up to 1 s) until xclip owns the clipboard, or the
            # paste would insert the previous clipboard text.
            # In a VS Code window, Shift+Insert instead of Ctrl+V: the
            # integrated terminal pastes the PRIMARY selection on Shift+Insert
            # (Ctrl+V is quoted-insert there) and the editor pane pastes the
            # clipboard, so the text goes to both selections. TeXstudio's
            # QCodeEdit widget is only known to paste on Ctrl+V.
            selections = ("clipboard", "primary") if editor else ("clipboard",)
            writes = ", ".join(
                f"(_xcp := subprocess.Popen([_xclip, '-selection', '{sel}'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True), _xcp.stdin.write({encoded}), _xcp.stdin.close())"
                for sel in selections
            )
            key = "*(('shift', 'insert') if _vscode else ('ctrl', 'v'))" if editor else "'ctrl', 'v'"
            # A readback that hangs past 1 s raises TimeoutExpired: the step
            # fails loudly instead of pasting stale text. A mismatch rewrites
            # the selections: VS Code claims PRIMARY for the word the
            # double-click selected, sometimes after xclip did, and the xclip
            # that lost the selection has exited.
            owned = " and ".join(
                f"subprocess.run([_xclip, '-o', '-selection', '{sel}'], capture_output=True, timeout=1).stdout == {encoded}"
                for sel in selections
            )
            return (
                f"{writes}, "
                f"any(({owned}) or (({writes}), time.sleep(0.05))[1] for _ in range(20)) or (_ for _ in ()).throw(RuntimeError('xclip did not take the selection')), "
                f"pyautogui.hotkey({key})"
            )

        paste_parts = []
        for i, line in enumerate(lines):
            paste_parts.append(paste(line))
            if i < len(lines) - 1:
                paste_parts.append("pyautogui.press('return')")
        # Type each line, press Return between them
        xdotool_parts = []
        for i, line in enumerate(lines):
            xdotool_parts.append(
                f"subprocess.run([_xdotool, 'type', '--clearmodifiers', '--delay', '12', '--', {repr(line)}], env=_xenv, check=True)"
            )
            if i < len(lines) - 1:
                xdotool_parts.append(
                    "subprocess.run([_xdotool, 'key', 'Return'], env=_xenv, check=True)"
                )
        # KAlgebra's input line reorders keys that arrive 12 ms apart
        # ('abs(6' became 'a(6bs': 6/12 replays scrambled, 5/24 at 25 ms);
        # a clipboard paste is one edit (0/24), so paste when it has focus.
        # xdotool type drops CJK/Unicode chars — always paste those.
        # shortcut: the title names the app, not the focused widget, so VS
        # Code's find/settings boxes and its terminal count as the editor
        # too; upgrade to a focus probe if an OSWorld vs_code task needs it.
        multi_line = len(lines) > 1
        typing_code = (
            "_win = (subprocess.run([_xdotool, 'getactivewindow', 'getwindowname'], env=_xenv, capture_output=True, text=True).stdout or '').lower().rstrip(); "
            "_vscode = _win.endswith('visual studio code'); _editor = _vscode or _win.endswith('texstudio'); "
            + (
                "_paste = True; "
                if uses_clipboard
                else f"_paste = {'_editor or ' if multi_line else ''}'kalgebra' in _win; "
            )
            + "_xclip = _require_guest_executable('xclip', _resolve_guest_executable('xclip')) if _paste else None; "
            + (
                "(pyautogui.hotkey('ctrl', 'a'), time.sleep(0.3)"
                + (", pyautogui.press('backspace'), time.sleep(0.3)" if delete else "")
                + ") if not _editor else "
                # overwrite with empty text: delete the selected word
                + ("pyautogui.press('backspace')" if delete and not text else "None")
                + "; "
                if clear
                else ""
            )
            + (f"({paste(text, editor=True)}) if _editor else " if uses_clipboard or multi_line else "")
            + f"({', '.join(paste_parts)}) if _paste else ({', '.join(xdotool_parts)})"
        )
        return (
            f"import subprocess, shutil, os; "
            f"_xenv = {_xdot_env}; "
            "_resolve_guest_executable = lambda _name: next(("
            "_candidate for _candidate in ('/usr/bin/' + _name, shutil.which(_name)) "
            "if _candidate and os.path.isfile(_candidate) and os.access(_candidate, os.X_OK)), None); "
            "_require_guest_executable = lambda _name, _path: _path if _path else "
            "(_ for _ in ()).throw(RuntimeError('Guest executable ' + _name + "
            "' not found or not executable (PATH or /usr/bin)')); "
            "_xdotool = _require_guest_executable('xdotool', _resolve_guest_executable('xdotool')); "
            f"{typing_code}; "
            f"time.sleep(0.3); "
        )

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

        if self.coords1 is not None:
            # If a node is found, retrieve its coordinates and size
            # Start typing at the center of the element

            coords1 = self._check_coords(self.coords1, "coords1")
            x, y = self.resize_coordinates(coords1)

            command = "import pyautogui; import time; "

            if overwrite:
                # A single click on a spreadsheet grid cell only selects the
                # cell — it does not enter edit mode. Ctrl+A there is
                # interpreted as Select-All-Sheet, and the following
                # Backspace can trigger a destructive "Delete Contents"
                # dialog across the entire sheet. doubleClick forces genuine
                # edit-mode entry in grid widgets; in ordinary text widgets
                # (dialog fields, search/address bars) it's a harmless
                # word-selection immediately superseded by Ctrl+A; in a code
                # editor (no Ctrl+A) that word is what gets replaced.
                command += f"pyautogui.doubleClick({x}, {y}); time.sleep(0.5); "
            else:
                command += f"pyautogui.click({x}, {y}); time.sleep(0.5); "

            command += self._type_text_command(text, clear=overwrite)

            if enter:
                command += "subprocess.run([_xdotool, 'key', '--clearmodifiers', 'Return'], env=_xenv, check=True); "
        else:
            # If no element is found, start typing at the current cursor location.
            # Ctrl+A only: no doubleClick put a grid cell into edit mode, so
            # a Backspace could delete the whole sheet.
            command = "import pyautogui; import time; "

            command += self._type_text_command(text, clear=overwrite, delete=False)

            if enter:
                command += "subprocess.run([_xdotool, 'key', '--clearmodifiers', 'Return'], env=_xenv, check=True); "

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
        capped = cap_cell_values(cell_values)
        if capped is not cell_values:
            first_dropped = list(cell_values)[len(capped)]
            self.cell_values_truncation_note = (
                f"only the first {len(capped)} of {len(cell_values)} cells were "
                f"written; {first_dropped} onward were NOT set"
            )
        return SET_CELL_VALUES_CMD.format(
            cell_values=capped,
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
