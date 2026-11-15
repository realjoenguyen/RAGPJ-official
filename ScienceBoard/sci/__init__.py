"""Overlay on upstream ScienceBoard (benchmarks/ScienceBoard_OG).

Each package that overrides upstream files searches our folder first, then
the upstream folder, so any module we do not have loads from upstream.
"""

import os

_OG_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "benchmarks",
    "ScienceBoard_OG",
)
# Modules we did not override live only in the submodule; fail here, not on a later import.
if not os.path.isfile(os.path.join(_OG_ROOT, "sci", "__init__.py")):
    raise ImportError(
        f"upstream submodule missing at {_OG_ROOT}; run: git submodule update --init"
    )


def og_path(package_name):
    """Upstream folder for a dotted package name, e.g. sci.base."""
    return os.path.join(_OG_ROOT, *package_name.split("."))


__path__.append(og_path(__name__))

import sys
from typing import Annotated

sys.dont_write_bytecode = True
from .base import utils
from .base import TypeSort
from .base import RawType
from .base import VMType

from .base import Log
from .base import VirtualLog
from .base import GLOBAL_VLOG

from .base import Content
from .base import TextContent
from .base import ImageContent
from .base import Message
from .base import Model

from .base import ModelType
from .base import RoleType

from .base import Primitive
from .base import CodeLike

from .base import PromptFactory
from .base import AIOPromptFactory
from .base import PlannerPromptFactory
from .base import GrounderPromptFactory
from .base import CoderPromptFactory
from .base import ActorPromptFactory

from .base import Overflow
from .base import Agent
from .base import AIOAgent
from .base import PlannerAgent
from .base import GrounderAgent
from .base import CoderAgent
from .base import ActorAgent

from .base import Community
from .base import AllInOne
from .base import SeeAct
from .base import Disentangled

from .base import OBS
from .base import Manager
from .base import Task

from .vm import VManager
from .vm import VTask

from . import ChimeraX
from . import KAlgebra
from . import Celestia
from . import TeXstudio
from . import Lean

from . import Presets
from . import Prompts

from .Tester import Counter
from .Tester import Automata

from .Tester import TaskInfo
from .Tester import TaskGroup
from .Tester import Tester

from .osworld_compat import osworld_logs_path
from .osworld_compat import observation_segment

# DO NOT IMPORT TEMPLATE
Template = NotImplemented
