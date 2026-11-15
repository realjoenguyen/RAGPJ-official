import copy
import json
import math
import subprocess
import sys
import re
from typing import Dict


def check_json_keybindings(actual: str, expected: str, **options) -> float:
    """
    Args:
        actual (str): path to result text file
        expected (str): expected dict{}

    Return:
        float: the score
    """

    def direct_load_json(fp):
        try:
            with open(fp, "r") as f:
                data = json.load(f)
            return data
        except:
            return None

    def skip_first_line_load_json(fp):
        try:
            with open(fp, "r") as f:
                f.readline()
                data = json.load(f)
            return data
        except:
            return None

    for func in [direct_load_json, skip_first_line_load_json]:
        data = func(actual)
        if data is not None and type(data) == list:
            break
    else:
        return (0.0, "Could not load keybindings JSON as list from actual file.")
    exp = expected["expected"]
    if exp in data:
        return 1.0
    return (
        0.0,
        f"Expected keybinding entry not found in actual data. Expected: {exp!r}",
    )


def check_json_settings(actual: str, expected: str, **options):
    """Returns 1.0 if all expected key-value pairs present; (0.0, details) on failure."""
    if not actual:
        return (0.0, "No actual file path provided.")
    try:
        with open(actual, "r") as f:
            data = json.load(f)
    except Exception as e:
        return (0.0, f"Could not load JSON from {actual}: {e}")
    expect = expected["expected"]
    for key, value in expect.items():
        if key not in data:
            return (
                0.0,
                f"Key {key!r} missing in settings. Expected keys: {list(expect.keys())}",
            )
        if data[key] != value:
            return (0.0, f"Key {key!r}: expected {value!r}, got {data[key]!r}")
    return 1.0


def compare_text_file(actual: str, expected: str, **options):
    """Returns 1.0 if file contents match; (0.0, details) on failure."""
    if not actual:
        return (0.0, "No actual file path provided.")

    with open(actual) as f1:
        actual_text = f1.read()
    with open(expected) as f2:
        expected_text = f2.read()

    ignore_blanks = options.get("ignore_blanks", False)
    if ignore_blanks:
        actual_text = re.sub(r"[\t\n]", " ", actual_text).strip()
        actual_text = re.sub(r"\s+", " ", actual_text)
        expected_text = re.sub(r"[\t\n]", " ", expected_text).strip()
        expected_text = re.sub(r"\s+", " ", expected_text)

    ignore_case = options.get("ignore_case", False)
    if ignore_case:
        actual_text = actual_text.lower()
        expected_text = expected_text.lower()

    if actual_text == expected_text:
        return 1.0
    return (0.0, "File content does not match expected (exact text comparison).")


import zipfile
from difflib import SequenceMatcher
from io import BytesIO
import PyPDF2


def compare_pdf_content(content1, content2, text_similarity_threshold):
    def extract_text_from_pdf(content):
        pdf_reader = PyPDF2.PdfReader(BytesIO(content))
        text = ""
        for page_num in range(len(pdf_reader.pages)):
            page = pdf_reader.pages[page_num]
            text += page.extract_text()
        return text

    text1 = extract_text_from_pdf(content1)
    text2 = extract_text_from_pdf(content2)

    similarity_ratio = SequenceMatcher(None, text1, text2).ratio()

    return similarity_ratio >= text_similarity_threshold


def compare_zip_files(actual: str, expected: str, **options):
    """Returns 1.0 if zip contents match; (0.0, details) on failure."""
    if not actual:
        return (0.0, "No actual zip path provided.")
    with (
        zipfile.ZipFile(actual, "r") as zip_file1,
        zipfile.ZipFile(expected, "r") as zip_file2,
    ):
        file_list1 = set(zip_file1.namelist())
        file_list2 = set(zip_file2.namelist())
        if file_list1 != file_list2:
            return (
                0.0,
                f"Zip file list mismatch. Expected: {file_list2}, got: {file_list1}",
            )
        for file_name in file_list1:
            content1 = zip_file1.read(file_name)
            content2 = zip_file2.read(file_name)
            if file_name.lower().endswith(".pdf"):
                if not compare_pdf_content(content1, content2, 0.95):
                    return (
                        0.0,
                        f"PDF content in {file_name} did not match (similarity < 0.95).",
                    )
            elif content1 != content2:
                return (0.0, f"File {file_name} content does not match.")
    return 1.0


import json
from typing import Any, Dict


def _is_subset(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        for k, v in expected.items():
            if k not in actual:
                return False
            if not _is_subset(v, actual[k]):
                return False
        return True

    if isinstance(expected, list):
        return expected == actual

    return expected == actual


def compare_config(actual: str, rules: Dict, **options) -> float:
    if not actual:
        return 0.0

    expected_text = rules.get("expected")
    if not expected_text:
        return 0.0

    with open(actual, "r", encoding="utf-8") as f:
        actual_text = f.read()

    # English option key (default True => loose/containment semantics)
    containment_ok = options.get("containment_ok", True)

    if containment_ok:
        # Prefer robust JSON subset check
        try:
            actual_json = json.loads(actual_text)
            expected_json = json.loads(expected_text)
            if _is_subset(expected_json, actual_json):
                return 1.0
        except Exception:
            # Fallback: substring containment
            if expected_text.strip() in actual_text:
                return 1.0
        return 0.0

    # Strict legacy behavior
    if actual_text == expected_text:
        return 1.0

    # Optional: JSON equality ignoring formatting (still strict on extra keys)
    try:
        if json.loads(actual_text) == json.loads(expected_text):
            return 1.0
    except Exception:
        pass

    return 0.0


def compare_answer(actual: str, rules: Dict, **options) -> float:
    """
    Args:
        actual (str): result string
        expected (str): gold string

    Return:
        float: the score
    """
    if not actual:
        return 0.0

    if actual == rules["expected"]:
        return 1.0

    # TODO: can use text embedding to get non-zero return
    return 0.0


def is_extension_installed(actual: str, rules: Dict, **options):
    """Returns 1.0 if extension rule satisfied; (0.0, details) on failure."""
    if rules["type"] == "contain":
        exp = rules["expected"]
        if exp in actual:
            return 1.0
        return (
            0.0,
            f"Expected extension list to contain {exp!r}. Got: {actual[:200]}...",
        )
    elif rules["type"] == "not_contain":
        exp = rules["expected"]
        if exp not in actual:
            return 1.0
        return (0.0, f"Expected extension list not to contain {exp!r}.")
    else:
        raise NotImplementedError


_TEST_SUITE_SUBPROCESS_TIMEOUT_SECONDS = 120
_TEST_SUITE_CHILD_CODE = r"""
import importlib.util
import json
import math
import os
import random
import sys
import uuid

def _score_test_result(result):
    if isinstance(result, bool):
        return 1.0 if result else 0.0
    if isinstance(result, (int, float)):
        value = float(result)
        if not math.isfinite(value):
            return 0.0
        return max(0.0, min(1.0, value))
    return 1.0 if bool(result) else 0.0


def main():
    seed_provided = sys.argv[1] == "1"
    seed = json.loads(sys.argv[2]) if seed_provided else None
    test_file_path = os.path.abspath(sys.argv[3])
    test_function_name = json.loads(sys.argv[4])
    actual_dirs = [
        os.path.abspath(path) for path in json.loads(sys.argv[5])
    ]
    result_path = os.path.abspath(sys.argv[6])
    nonce = sys.argv[7]
    test_dir = os.path.dirname(test_file_path)
    execution_dir = actual_dirs[0] if actual_dirs else test_dir
    original_cwd = os.getcwd()
    original_sys_path = sys.path.copy()
    module_name = f"dynamic_test_module_{uuid.uuid4().hex}"

    try:
        os.chdir(execution_dir)
        for import_dir in reversed(actual_dirs + [test_dir]):
            if import_dir in sys.path:
                sys.path.remove(import_dir)
            sys.path.insert(0, import_dir)

        if seed_provided:
            random.seed(seed)
        spec = importlib.util.spec_from_file_location(module_name, test_file_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Could not load test file: {test_file_path}")

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

        test_function = getattr(module, test_function_name)
        if not callable(test_function):
            raise TypeError(f"{test_function_name!r} is not callable")

        score = _score_test_result(test_function())
        with open(result_path, "w", encoding="utf-8") as result_file:
            json.dump(
                {"nonce": nonce, "score": score},
                result_file,
                allow_nan=False,
                separators=(",", ":"),
            )
    finally:
        sys.modules.pop(module_name, None)
        sys.path[:] = original_sys_path
        try:
            os.chdir(original_cwd)
        except OSError:
            pass


if __name__ == "__main__":
    main()
"""


def check_python_file_by_test_suite(actual_files, test_file, **options) -> float:
    """Check the python file by running the test suite in the given test file.

    This function is now more robust and handles various error conditions:
    - File existence validation
    - Module loading errors
    - Function execution errors
    - Proper resource cleanup
    - Working directory management
    """
    import os
    import uuid
    import logging
    import signal
    import tempfile
    from pathlib import Path

    logger = logging.getLogger(__name__)
    test_function_name = options.get("test_function_name", "test")
    test_random_seeds = options.get("test_random_seeds")

    def _score_test_result(result):
        logger.debug(f"Test function returned: {result} (type: {type(result)})")

        if isinstance(result, bool):
            return 1.0 if result else 0.0
        if isinstance(result, (int, float)):
            value = float(result)
            if not math.isfinite(value):
                logger.warning(
                    "Test result %r is non-finite, treating as 0.0",
                    result,
                )
                return 0.0
            normalized = max(0.0, min(1.0, value))
            if normalized != result:
                logger.warning(f"Test result {result} normalized to {normalized}")
            return normalized

        bool_result = bool(result)
        logger.warning(
            f"Test returned non-boolean/numeric value {result}, treating as {bool_result}"
        )
        return 1.0 if bool_result else 0.0

    def _actual_file_dirs(files):
        if not files:
            return []
        if isinstance(files, (str, os.PathLike)):
            file_iter = [files]
        else:
            file_iter = files

        dirs = []
        seen = set()
        for file_path in file_iter:
            if not file_path:
                continue
            try:
                parent = Path(file_path).resolve().parent
            except TypeError:
                continue
            parent_str = str(parent)
            if parent.exists() and parent_str not in seen:
                dirs.append(parent)
                seen.add(parent_str)
        return dirs

    def _run_test_subprocess(test_file_path, actual_dirs, *, seed_provided, seed=None):
        execution_dir = actual_dirs[0] if actual_dirs else test_file_path.parent
        result_path = None
        seed_context = (
            f"under deterministic random seed {seed!r}"
            if seed_provided
            else "without deterministic random seed"
        )
        process = None
        try:
            nonce = uuid.uuid4().hex
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="osworld_vscode_test_",
                suffix=".json",
                delete=False,
            ) as result_file:
                result_path = result_file.name
                json.dump({"nonce": nonce}, result_file)

            try:
                command = [
                    sys.executable,
                    "-c",
                    _TEST_SUITE_CHILD_CODE,
                    "1" if seed_provided else "0",
                    json.dumps(seed) if seed_provided else "",
                    str(test_file_path),
                    json.dumps(test_function_name),
                    json.dumps([str(path) for path in actual_dirs]),
                    result_path,
                    nonce,
                ]
            except (TypeError, ValueError) as e:
                logger.error(
                    "Could not serialize test configuration %s: %s",
                    seed_context,
                    e,
                )
                return None

            child_env = None
            if seed_provided:
                child_env = os.environ.copy()
                child_env.setdefault("PYTHONHASHSEED", "0")

            try:
                process = subprocess.Popen(
                    command,
                    cwd=str(execution_dir),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=child_env,
                    start_new_session=True,
                )
                process.wait(timeout=_TEST_SUITE_SUBPROCESS_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                logger.error(
                    "Test subprocess timed out %s",
                    seed_context,
                )
                if process is not None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except OSError:
                        process.kill()
                    process.wait()
                return None
            except OSError as e:
                logger.error(
                    "Could not run test subprocess %s: %s",
                    seed_context,
                    e,
                )
                return None
            except Exception as e:
                logger.error(
                    "Unexpected error running test subprocess %s: %s",
                    seed_context,
                    e,
                )
                return None

            if process.returncode != 0:
                logger.error(
                    "Test subprocess failed %s (return code %s)",
                    seed_context,
                    process.returncode,
                )
                return None

            try:
                with open(result_path, "r", encoding="utf-8") as result_file:
                    payload = json.load(result_file)
                if not isinstance(payload, dict) or set(payload) != {
                    "nonce",
                    "score",
                }:
                    raise ValueError("result file has unexpected fields")
                if payload["nonce"] != nonce:
                    raise ValueError("result file nonce mismatch")
                score = payload["score"]
                if isinstance(score, bool) or not isinstance(score, (int, float)):
                    raise ValueError("result file score is not numeric")
                if not math.isfinite(float(score)):
                    raise ValueError("result file score is not finite")
            except (
                OSError,
                TypeError,
                ValueError,
                OverflowError,
                KeyError,
                json.JSONDecodeError,
            ) as e:
                logger.error(
                    "Malformed test subprocess result %s: %s",
                    seed_context,
                    e,
                )
                return None

            return _score_test_result(score)
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
            if result_path is not None:
                try:
                    os.unlink(result_path)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    logger.warning(
                        "Could not remove test subprocess result file %s: %s",
                        result_path,
                        e,
                    )

    # Validate inputs
    if not test_file:
        logger.error("test_file is None or empty")
        return 0.0

    # Convert to absolute path and check existence
    test_file_path = Path(test_file).resolve()
    if not test_file_path.exists():
        logger.error(f"Test file does not exist: {test_file_path}")
        return 0.0

    if not test_file_path.is_file():
        logger.error(f"Test file path is not a file: {test_file_path}")
        return 0.0

    if test_random_seeds is not None:
        try:
            test_random_seeds = list(test_random_seeds)
        except TypeError as e:
            logger.error(f"Invalid test_random_seeds value: {e}")
            return 0.0

    actual_dirs = _actual_file_dirs(actual_files)
    try:
        if test_random_seeds is not None:
            if not test_random_seeds:
                logger.error("Explicit test_random_seeds value is empty")
                return 0.0

            for seed in test_random_seeds:
                score = _run_test_subprocess(
                    test_file_path,
                    actual_dirs,
                    seed_provided=True,
                    seed=seed,
                )
                if score is None or score < 1.0:
                    logger.info(
                        "Test function failed under deterministic random seed %r",
                        seed,
                    )
                    return 0.0
            return 1.0

        score = _run_test_subprocess(
            test_file_path,
            actual_dirs,
            seed_provided=False,
        )
        return 0.0 if score is None else score
    except Exception as e:
        logger.error(f"Error executing test suite: {e}")
        return 0.0


def check_python_file_by_gold_file(actual_files, gold_file: str, **options) -> float:
    pass


def check_html_background_image(src_path: str, rule: Dict = None):
    """Returns 1.0 if background-image URL matches; (0.0, details) on failure."""
    if not src_path:
        return (0.0, "No source path provided.")
    from bs4 import BeautifulSoup

    with open(src_path, "r") as f:
        html_content = f.read()
    soup = BeautifulSoup(html_content, "html.parser")
    styles = soup.find_all("style")
    expected_url = rule["value"]
    for style in styles:
        if f"background-image: url('{expected_url}')" in style.text:
            return 1.0
    return (
        0.0,
        f"Expected background-image: url('{expected_url}') not found in style blocks.",
    )


def compare_result_files(src_path, tgt_path):
    """Returns 1.0 if file contents match; (0.0, details) on failure."""
    if not src_path or not tgt_path:
        return (0.0, "Missing src_path or tgt_path.")

    with open(src_path, "r") as f:
        src_content = f.read().strip()
    with open(tgt_path, "r") as f:
        tgt_content = f.read().strip()
    try:
        # Compare the content as numbers
        tgt_content_num = float(tgt_content)
        if tgt_content in src_content:
            # If the content of tgt is in src, return 1.0 since output src might be
            # a superset(language description+number) of tgt
            return 1.0
        src_content_num = float(src_content)
        if abs(src_content_num - tgt_content_num) < 1e-4:
            return 1.0
        return (0.0, f"Numeric content mismatch: {src_content} vs {tgt_content}")
    except Exception:
        if src_content == tgt_content:
            return 1.0
    return (0.0, "File content does not match (exact comparison).")
