"""Overlay on upstream OSWorld (benchmarks/OSWorld_OG).

Each package that overrides upstream files searches our folder first, then
the upstream folder, so any module we do not have loads from upstream.
"""

import os

_OG_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "benchmarks",
    "OSWorld_OG",
)
# Modules we did not override live only in the submodule; fail here, not on a later import.
if not os.path.isfile(os.path.join(_OG_ROOT, "desktop_env", "__init__.py")):
    raise ImportError(
        f"upstream submodule missing at {_OG_ROOT}; run: git submodule update --init"
    )


def og_path(package_name):
    """Upstream folder for a dotted package name, e.g. desktop_env.evaluators."""
    return os.path.join(_OG_ROOT, *package_name.split("."))


__path__.append(og_path(__name__))
