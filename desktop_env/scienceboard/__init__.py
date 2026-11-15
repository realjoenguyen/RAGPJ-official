"""ScienceBoard-on-OSWorld integration layer.

``ScienceBoardDesktopEnv`` boots the ScienceBoard qcow2 through the standard
OSWorld providers (singularity local/remote, provider pool) and runs the
vendored ScienceBoard task setup/eval logic against it via ``adapter``.
"""

from desktop_env.scienceboard.adapter import (
    default_scienceboard_root,
    default_scienceboard_vm_path,
    sb_app_context,
)


def get_scienceboard_env_class():
    from desktop_env.scienceboard.sb_env import ScienceBoardDesktopEnv

    return ScienceBoardDesktopEnv


__all__ = [
    "default_scienceboard_root",
    "default_scienceboard_vm_path",
    "sb_app_context",
    "get_scienceboard_env_class",
]
