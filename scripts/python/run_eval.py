from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

_SCRIPTS_PYTHON = Path(__file__).resolve().parent
if str(_SCRIPTS_PYTHON) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_PYTHON))

from eval_harness.benchmarks import get_benchmark


def _extract_option(argv: list[str], flag: str) -> tuple[str | None, list[str]]:
    remaining: list[str] = []
    value: str | None = None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == flag:
            if idx + 1 >= len(argv):
                raise SystemExit(f"{flag} requires a value")
            value = argv[idx + 1]
            idx += 2
            continue
        if arg.startswith(f"{flag}="):
            value = arg.split("=", 1)[1]
            idx += 1
            continue
        remaining.append(arg)
        idx += 1
    return value, remaining


def _has_option(argv: list[str], flag: str) -> bool:
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in argv)


def build_gta1_argv(argv: list[str]) -> list[str]:
    dataset_name, remaining = _extract_option(argv, "--dataset")
    spec = get_benchmark(dataset_name)

    resolved = list(remaining)
    if not _has_option(resolved, "--result_dir"):
        resolved.extend(["--result_dir", spec.default_result_dir])
    if not _has_option(resolved, "--test_all_meta_path"):
        resolved.extend(["--test_all_meta_path", spec.default_task_manifest])
    return resolved


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if "--help" in raw_argv or "-h" in raw_argv:
        parser = argparse.ArgumentParser(
            description="Run the GTA1 evaluator against a selected benchmark."
        )
        parser.add_argument(
            "--dataset", default="osworld", choices=["osworld", "scienceboard"]
        )
        parser.add_argument("gta1_args", nargs=argparse.REMAINDER)
        parser.print_help()
        return 0

    gta1_argv = build_gta1_argv(raw_argv)
    script = Path(__file__).resolve().with_name("run_multienv_gta1.py")
    completed = subprocess.run([sys.executable, str(script), *gta1_argv], check=False)
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
