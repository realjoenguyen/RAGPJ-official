"""DesktopEnv subclass that runs ScienceBoard tasks through OSWorld providers.

The GTA1 worker pipeline hands this env the same synthesized example dict it
hands DesktopEnv (id / instruction / config / evaluator keys), plus the raw
ScienceBoard task under ``_sb`` and its path under ``_sb_path``
(see ``scripts/python/gta1/sb_dataset.py``). The base-class reset performs the
provider-level VM revert and bookkeeping with the synthetic no-op setup
(``config: []``); the ScienceBoard "initialize" steps then run through the
vendored sci task classes bound to this env (see adapter.py), and
``evaluate()`` dispatches to sci's eval chain instead of OSWorld evaluators.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

import requests

from desktop_env.desktop_env import DesktopEnv
from desktop_env.scienceboard import adapter
from desktop_env.step import step_env

logger = logging.getLogger("desktopenv.scienceboard.env")

# Stop the image's own pop-ups from covering the task app:
# - update-notifier opens the Software Updater window about a minute after
#   login (pending security updates) and a "Software Updater is ready" banner;
# - VS Code (Lean tasks) asks the locked GNOME login keyring for its secret
#   store, which opens an "Authentication required" prompt, and shows an
#   "available update" toast;
# - TeXstudio shows an "update available" dialog on startup.
# The pkill pattern uses [/] so it does not match the watcher's command line.
_SB_DESKTOP_CMD = r"""
gsettings set com.ubuntu.update-notifier no-show-notifications true 2>/dev/null
gsettings set org.gnome.desktop.notifications show-banners false 2>/dev/null
# gnome-session starts update-notifier 60 s after login (after this hook runs),
# and it launches update-manager for security updates regardless of the
# auto-launch interval. Kill both for the first 10 min of the session.
# ponytail: fixed 10 min window; bake the removal into the image if tasks run longer after boot.
setsid sh -c "for i in \$(seq 600); do pkill -x update-notifier; pkill -f '[/]usr/bin/update-manager'; sleep 1; done" >/dev/null 2>&1 < /dev/null &
python3 - <<'PY'
import json, pathlib, re
home = pathlib.Path.home()
argv = home / ".vscode/argv.json"
if not argv.exists():
    argv.parent.mkdir(parents=True, exist_ok=True)
    argv.write_text('{\n\t"password-store": "basic"\n}\n')
elif '"password-store"' not in argv.read_text():
    argv.write_text(re.sub(r"^\{", '{\n\t"password-store": "basic",', argv.read_text(), count=1, flags=re.M))
settings = home / ".config/Code/User/settings.json"
try:
    cfg = json.loads(settings.read_text()) if settings.exists() else {}
except ValueError:
    cfg = None  # JSONC with comments: leave the user's settings alone
if cfg is not None and cfg.get("update.mode") != "none":
    cfg["update.mode"] = "none"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(cfg, indent=2))
ini = home / ".config/texstudio/texstudio.ini"
if ini.exists():
    ini.write_text(ini.read_text().replace("Update\\AutoCheck=true", "Update\\AutoCheck=false"))
PY
"""


class ScienceBoardDesktopEnv(DesktopEnv):
    def __init__(self, **kwargs):
        kwargs.setdefault("snapshot_name", "init_state")
        kwargs.setdefault("os_type", "Ubuntu")
        kwargs.setdefault("require_a11y_tree", False)
        kwargs.setdefault("enable_proxy", False)
        # ScienceBoard apps bind a guest REST port (8000); ask the singularity
        # provider to reserve + forward it (guest 8000 -> env.app_port). Set
        # before super().__init__() so the provider sees it at port-allocation
        # time. Harmless for other providers (which forward all guest ports).
        os.environ.setdefault("OSWORLD_ENABLE_APP_PORT", "1")
        if not kwargs.get("path_to_vm"):
            kwargs["path_to_vm"] = adapter.default_scienceboard_vm_path()
            if not kwargs["path_to_vm"]:
                raise RuntimeError(
                    "ScienceBoard guest image not found: set SCIENCEBOARD_VM_PATH "
                    "or place ScienceBoard.qcow2 under docker_vm_data/"
                )
        self._sb_manager = None
        self._sb_task = None
        self._sb_stop: Optional[tuple] = None
        super().__init__(**kwargs)

    # ------------------------------------------------------------------
    # OSWorld-image-specific boot steps that do not apply to the
    # ScienceBoard image (different app set, partitioning unknown).
    # ------------------------------------------------------------------
    def _configure_vm_desktop(self):
        # The OSWorld tweaks target OSWorld's app set; only suppress pop-ups here.
        try:
            r = requests.post(
                f"http://{self.vm_ip}:{self.server_port}/execute",
                json={"command": _SB_DESKTOP_CMD, "shell": True},
                timeout=30,
            )
            result = r.json() if r.ok else {}
            logger.info(
                "ScienceBoard pop-up suppression: status %d returncode %s %s",
                r.status_code,
                result.get("returncode"),
                (result.get("error") or "")[-300:],
            )
        except Exception as e:
            logger.warning("ScienceBoard pop-up suppression failed: %s", e)

    def _maybe_expand_root_filesystem(self) -> None:
        return None

    # ------------------------------------------------------------------
    # Task lifecycle
    # ------------------------------------------------------------------
    def reset(
        self, task_config: Optional[Dict[str, Any]] = None, seed=None, options=None
    ) -> Dict[str, Any]:
        self._release_sb_task()
        self._sb_stop = None

        sb_path = (task_config or {}).get("_sb_path")
        observation = super().reset(task_config=task_config, seed=seed, options=options)
        if not sb_path:
            return observation

        logger.info("Binding ScienceBoard task %s", sb_path)
        self._sb_manager, self._sb_task = adapter.build_sb_task(self, sb_path)
        # initialize launches the app(s) even when it fails, so mark the VM
        # dirty first; otherwise the next reset skips the snapshot revert and
        # inherits the failed task's apps (and their guest port 8000 server).
        self.is_environment_used = True
        if not adapter.run_sb_task_init(self._sb_task):
            raise RuntimeError(
                f"ScienceBoard task initialization failed after retries: {sb_path}"
            )
        # the pre-init observation is stale.
        return self._get_obs()

    def step(self, action, pause=2):
        if self._sb_task is not None:
            answer_text = adapter.parse_answer_action(action)
            if answer_text is not None:
                self._sb_stop = ("ANS", adapter.answer_to_stop_args(answer_text))
                logger.info("ScienceBoard answer submitted: %r", answer_text)
                observation, reward, done, info = step_env(self, "DONE", pause=pause)
                info["answer"] = answer_text
                return observation, reward, done, info

        observation, reward, done, info = step_env(self, action, pause=pause)
        if done and self._sb_task is not None and self._sb_stop is None:
            self._sb_stop = ("FAIL" if info.get("fail") else "DONE", [])
        return observation, reward, done, info

    def evaluate(self):
        if self._sb_task is None:
            return super().evaluate()
        stop_name, stop_args = self._sb_stop or ("TIMEOUT", [])
        logger.info(
            "Evaluating ScienceBoard task (stop=%s args=%s)", stop_name, stop_args
        )
        return adapter.evaluate_sb_task(self._sb_task, stop_name, stop_args)

    def close(self) -> None:
        self._release_sb_task()
        super().close()

    def _release_sb_task(self) -> None:
        if self._sb_manager is not None:
            adapter.release_sb_task(self._sb_manager)
        self._sb_manager = None
        self._sb_task = None
