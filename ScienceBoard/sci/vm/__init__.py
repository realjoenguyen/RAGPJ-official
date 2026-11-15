from sci import og_path

__path__.append(og_path(__name__))

import sys

sys.dont_write_bytecode = True
from .vmanager import VManager
from .vtask import VTask
