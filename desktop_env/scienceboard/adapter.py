"""Bridge ScienceBoard's vendored ``sci`` package onto a running DesktopEnv.

ScienceBoard tasks carry their own setup ("initialize") and evaluation
("evaluate") logic implemented by per-app ``VMTask``/``VMManager`` classes in
``ScienceBoard/sci``. Instead of re-implementing that logic as OSWorld
evaluators, this adapter instantiates the original sci classes and binds them
to an existing :class:`desktop_env.desktop_env.DesktopEnv` (the one created by
the GTA1 worker pipeline through ``--provider``/``--providers``), so:

  * task setup runs through the guest server (:5000) and the forwarded
    app REST port (guest 8000, see ``DesktopEnv.app_port``);
  * task evaluation calls the unmodified upstream eval logic
    (states/info/eqn/file/compile checks + DONE/FAIL/ANS stop handling).

Why the patching below is needed (all confined to this module):

  * ``sci.base.log`` monkeypatches ``logging.Logger._log`` for the whole
    process at import time, and instantiating ``sci.base.log.Log`` flips a
    global "naturalization" tactic that reroutes *our* logging through sci's
    logger. We undo the patch right after import and never create a sci Log;
    tasks/managers get a :class:`FakeVLog` instead.
  * ``sci.vm.VManager`` owns a lazy DesktopEnv factory (module-global ``ENVS``)
    that would boot its own VM. We overwrite the manager's slot with the
    worker's already-running env, which also makes ``manager.entered`` True.
  * ``VManager._request`` targets ``vm_ip:<guest_port>`` directly, which only
    works with bridged networking (VMware). Under the singularity/docker
    providers the guest is NATed, so requests must go to the forwarded host
    ports instead (guest 5000 -> env.server_port, guest 8000 -> env.app_port).
  * Per-app ``ManagerMixin`` (Celestia/KAlgebra/GrassGIS) builds a base URL
    from ``controller.vm_ip:port`` in ``_post__enter__``; we rebind it to the
    forwarded app port.
  * ``sci.base.init.vm_download`` uses VMware's ``vmrun CopyFileFromHostToGuest``;
    we replace it with the guest server's ``/setup/download_file``.
  * ``VTask._init`` reverts to a VMware snapshot and runs the guest
    ``reset.sh``; the env-level revert is already done by
    ``ScienceBoardDesktopEnv.reset`` so the first attempt becomes a no-op and
    retry attempts use the provider's loadvm/cold-restart path.
"""

from __future__ import annotations

import ast
import inspect
import logging
import math
import os
import re
import sys
import types
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("desktopenv.scienceboard")

_GUEST_SERVER_PORT = 5000
# Guest-side port every app REST server binds to. GrassGIS task configs
# hardcode FLASK_PORT=8000; for the other apps we fill «PORTLIKE» with the
# manager's ``port`` attribute, which we keep at 8000 as well.
GUEST_APP_PORT = 8000
# Lean's grader (POST /lean/check) runs `lake build` in the guest, which on a
# loaded host can take longer than sci's 240s HOMO_TIMEOUT; a timeout there
# scores the task 0.
LEAN_CHECK_TIMEOUT_ENV = "SCIENCEBOARD_LEAN_CHECK_TIMEOUT"
LEAN_CHECK_DEFAULT_TIMEOUT = 900
# VS Code's Lean server (lake serve, lean --server, a lean --worker on
# Basic.lean at 2.3-2.9G RSS) plus the grader's own lean (3.0-3.7G) exceed the
# 4.9G guest, which swaps; on a loaded host /lean/check then runs past the
# timeout. The grader reads Basic.lean from disk, so killing them first leaves
# the verdict unchanged. The [l] keeps pkill off the /execute shell itself.
LEAN_IDE_KILL_COMMAND = "pkill -f '[l]ean --(worker|server)|[l]ake serve'; true"

_sci_cache: Dict[str, Any] = {}


def default_scienceboard_root() -> str:
    """Repo-local ScienceBoard checkout (override with SCIENCEBOARD_ROOT)."""
    env_root = os.environ.get("SCIENCEBOARD_ROOT", "").strip()
    if env_root:
        return os.path.abspath(os.path.expanduser(env_root))
    repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    return os.path.join(repo_root, "ScienceBoard")


def default_scienceboard_vm_path() -> Optional[str]:
    """Resolve the ScienceBoard guest image path.

    Order: SCIENCEBOARD_VM_PATH env var, then ``docker_vm_data/ScienceBoard.qcow2``
    next to the repo (the same convention as the OSWorld Ubuntu images).
    """
    explicit = os.environ.get("SCIENCEBOARD_VM_PATH", "").strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    candidate = os.path.join(repo_root, "docker_vm_data", "ScienceBoard.qcow2")
    if os.path.exists(candidate):
        return os.path.realpath(candidate)
    return None


def _ensure_typing_backports() -> None:
    """Backport 3.11+ ``typing`` names used by the sci package onto ``typing``.

    sci does ``from typing import Self, NotRequired, ...`` at import time, which
    raises ImportError on Python 3.10. Pull the missing names from
    typing_extensions so the unmodified sci modules import on 3.10.
    """
    import typing

    try:
        import typing_extensions as te
    except ImportError:  # pragma: no cover - typing_extensions is a common dep
        return
    for name in ("Self", "NotRequired", "Required", "Unpack", "TypeAlias"):
        if not hasattr(typing, name) and hasattr(te, name):
            setattr(typing, name, getattr(te, name))


def _import_sci():
    """Import the vendored sci package once, defusing its global side effects."""
    if "sci" in _sci_cache:
        return _sci_cache["sci"]

    sb_root = default_scienceboard_root()
    if not os.path.isdir(os.path.join(sb_root, "sci")):
        raise RuntimeError(
            f"ScienceBoard checkout not found at {sb_root} (set SCIENCEBOARD_ROOT)"
        )
    if sb_root not in sys.path:
        sys.path.insert(0, sb_root)

    # The vendored sci package targets Python 3.11+ and does
    # ``from typing import Self, NotRequired, ...`` at import time; the osworld
    # env is 3.10, where those names live only in typing_extensions. Backport
    # the missing names onto ``typing`` so the sci imports succeed.
    _ensure_typing_backports()

    saved_dont_write_bytecode = sys.dont_write_bytecode
    import sci  # noqa: F401
    from sci.base import log as sb_log

    # sci modules set sys.dont_write_bytecode = True globally; restore.
    sys.dont_write_bytecode = saved_dont_write_bytecode
    # sci.base.log replaces logging.Logger._log at import time and reroutes all
    # process logging through its own machinery once any Log() exists. Restore
    # the original (it keeps a reference) and pin the passthrough tactic.
    if getattr(sb_log, "_logger_log", None) is not None:
        logging.Logger._log = sb_log._logger_log
    sb_log.Log.TACTIC = sb_log.Log.Tactic.OVERLOOK

    # VMware-only file push -> guest server download endpoint.
    from sci.base import init as sb_init

    def vm_download(url: str, path: str, manager) -> bool:
        response = manager._request(
            "POST/setup/download_file", {"json": {"url": url, "path": path}}
        )
        return response.status_code == 200

    vm_download.__name__ = "vm_download"  # Task.init injects manager= by name
    sb_init.vm_download = vm_download

    _sci_cache["sci"] = sci
    return sci


def _null_community():
    """A Community with no agents: Task.init/eval require one to be present,
    but the GTA1 pipeline drives prediction itself (task.predict is never
    called)."""
    if "null_community" not in _sci_cache:
        sci = _import_sci()

        @dataclass
        class NullCommunity(sci.Community):
            def __call__(self, *args, **kwargs):  # pragma: no cover - never used
                raise RuntimeError(
                    "NullCommunity should never be called: the GTA1 agent "
                    "replaces ScienceBoard's predict loop"
                )

        _sci_cache["null_community"] = NullCommunity
    return _sci_cache["null_community"]()


class FakeVLog:
    """Drop-in for sci's VirtualLog that never instantiates ``sci.base.log.Log``.

    ``Log.result_handler`` (wrapping every task ``eval``) writes
    ``vlog.result_file_path`` and calls ``vlog._finalize_osworld``; our runner
    writes the authoritative ``result.txt`` itself, so the sci-side result file
    goes to a scratch path and the OSWorld finalizer is a no-op.
    """

    def __init__(self, result_file_path: str):
        self.result_file_path = result_file_path

    def _finalize_osworld(self, score) -> None:
        return None

    def save(self, *args, **kwargs) -> None:
        return None

    def register(self, *args, **kwargs) -> None:
        return None

    def set(self, *args, **kwargs) -> None:
        return None

    def fallback(self) -> "FakeVLog":
        return self

    def input(self, msg: str, **kwargs) -> str:  # pragma: no cover - debug only
        raise RuntimeError("interactive sci log input is not supported")

    def __getattr__(self, attr: str):
        if attr in {
            "log",
            "debug",
            "info",
            "warn",
            "warning",
            "exception",
            "error",
            "fatal",
            "critical",
        }:
            return getattr(logger, attr if attr != "warn" else "warning")
        raise AttributeError(attr)


def load_sb_config(sb_config_path: str) -> Dict[str, Any]:
    import json

    with open(sb_config_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _resolve_app_module(sci, sb_type: str):
    modules = sci.Presets.spawn_modules()
    if sb_type not in modules:
        raise RuntimeError(f"Unknown ScienceBoard app type: {sb_type!r}")
    return modules[sb_type]


def _patch_manager_request(manager, env) -> None:
    """Route VManager._request through the provider's forwarded host ports."""
    sci = _import_sci()
    homo_timeout = sci.Manager.HOMO_TIMEOUT

    def _request(self, query: str, param: Dict[str, Any]):
        import requests as _requests

        match = re.search(r"(GET|POST)(:\d+)?(.+)", query)
        if match is None:
            raise ValueError(f"Unparseable sci request query: {query!r}")
        method, port_text, pathname = match.groups()
        guest_port = int(port_text[1:]) if port_text else _GUEST_SERVER_PORT

        if guest_port == _GUEST_SERVER_PORT:
            host_port = env.server_port
        elif guest_port in (GUEST_APP_PORT, getattr(self, "port", GUEST_APP_PORT)):
            host_port = _require_app_port(env)
        else:
            raise RuntimeError(
                f"No host forwarding for guest port {guest_port} (query={query!r})"
            )

        if method == "POST":
            headers = param.setdefault("headers", {})
            headers.setdefault("Content-Type", "application/json")
        request = getattr(_requests, method.lower())
        url = f"http://{env.vm_ip}:{host_port}{pathname}"
        if pathname == "/chimerax/run":
            # The guest :5000 server can be ready before ChimeraX's :8000
            # server. Probe through the same bridge used by ChimeraX AND
            # TeXstudio tasks; never replay a possibly applied app command.
            _wait_for_chimerax_ready(self, url, param.get("json", {}))
        timeout = homo_timeout
        if pathname == "/lean/check":
            try:
                lean = float(os.environ.get(LEAN_CHECK_TIMEOUT_ENV, LEAN_CHECK_DEFAULT_TIMEOUT))
            except ValueError:
                lean = LEAN_CHECK_DEFAULT_TIMEOUT
            if not math.isfinite(lean):  # nan/inf would break requests
                lean = LEAN_CHECK_DEFAULT_TIMEOUT
            timeout = max(homo_timeout, lean)
            try:
                _requests.post(
                    f"http://{env.vm_ip}:{host_port}/execute",
                    json={"command": LEAN_IDE_KILL_COMMAND, "shell": True},
                    timeout=30,
                )
            except _requests.RequestException as exc:
                logger.warning("Could not stop the guest Lean IDE server before /lean/check: %s", exc)
        return request(url, timeout=timeout, **param)

    manager._request = types.MethodType(_request, manager)


def _require_app_port(env) -> int:
    app_port = getattr(env, "app_port", None)
    if not app_port:
        raise RuntimeError(
            "DesktopEnv has no forwarded app port (env.app_port). ScienceBoard "
            "apps (Celestia/KAlgebra/GrassGIS) need guest port 8000 forwarded; "
            "use the singularity provider with HOST_APP_PORT support."
        )
    return int(app_port)


def _rebind_manager_mixin(manager, env) -> None:
    """Point per-app ManagerMixin base_url at the forwarded app port.

    Celestia/KAlgebra/GrassGIS mixins expose ``__init__(self, ip, port)`` that
    just sets ``base_url``/``_get``/``_post``; ChimeraX's mixin raises in
    ``__init__`` (it proxies through :5000) and Lean/TeXstudio have none.
    """
    for cls in type(manager).__mro__:
        if cls.__name__ != "ManagerMixin":
            continue
        try:
            params = list(inspect.signature(cls.__init__).parameters)
        except (TypeError, ValueError):  # pragma: no cover - builtins
            break
        if params[:3] == ["self", "ip", "port"]:
            cls.__init__(manager, env.vm_ip, _require_app_port(env))
            _wait_for_app_before_requests(manager)
        break


# Task launch waits (GrassGIS: 5 s) do not guarantee app readiness.
_APP_READY_TIMEOUT_S = float(os.environ.get("SB_APP_READY_TIMEOUT_S", "120"))


def _wait_for_app_ready(manager, probe, ready, endpoint: str) -> None:
    """Retry a read-only probe, not task mutations, once per init attempt."""
    import time

    import requests as _requests

    if not manager._sb_wait_app:
        return
    started = time.monotonic()
    deadline = started + _APP_READY_TIMEOUT_S
    last_error = "no probe completed"
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            # requests applies this limit separately to connect and read.
            response = probe(min(5, remaining / 2))
            last_error = f"HTTP {response.status_code}: {response.text[:200]!r}"
            # A read timeout limits inactivity, not total response duration.
            if time.monotonic() >= deadline:
                break
            if (
                response.status_code == 200
                and ready(response)
                and time.monotonic() < deadline
            ):
                manager._sb_wait_app = False
                logger.info(
                    "ScienceBoard app ready at %s after %.1fs",
                    endpoint, time.monotonic() - started,
                )
                return
        except (_requests.RequestException, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    # Leave the gate armed. In particular, do not send an init request after
    # timing out: it may hit a different app or an uninitialized GUI.
    raise RuntimeError(
        f"ScienceBoard app at {endpoint} not ready after "
        f"{_APP_READY_TIMEOUT_S:g}s ({last_error})"
    )


def _wait_for_chimerax_ready(manager, url: str, payload: Dict[str, Any]) -> None:
    import requests as _requests

    _wait_for_app_ready(
        manager,
        lambda timeout: _requests.post(
            url, json={**payload, "command": "version"}, timeout=timeout,
        ),
        lambda r: isinstance(data := r.json(), dict)
        and "error" in data and data["error"] is None,
        url,
    )


def _wait_for_app_before_requests(manager) -> None:
    """Gate mixin requests on a valid app response, including GrassGIS's GUI."""
    import requests as _requests

    grass = hasattr(manager, "operate_map")
    endpoint = manager.base_url + ("/dump" if grass else "/version")
    manager._sb_wait_app = True

    def _wait() -> None:
        def ready(response):
            if grass:
                data = response.json()
                return isinstance(data, dict) and isinstance(data.get("toolbars"), dict)
            return bool(response.text.strip())

        _wait_for_app_ready(
            manager, lambda timeout: _requests.get(endpoint, timeout=timeout),
            ready, endpoint,
        )

    get, post = manager._get, manager._post

    def _get(path):
        _wait()
        return get(path)

    def _post(path, **kwargs):
        _wait()
        response = post(path, **kwargs)
        if path.startswith("/init/") and response.text != "OK":
            logger.error(
                "ScienceBoard init %s%s failed: HTTP %s body=%r",
                manager.base_url, path, response.status_code, response.text[:200],
            )
        return response

    manager._get, manager._post = _get, _post
    manager._sb_check_app_ready = _wait


def _prepare_grass_map_init(manager) -> bool:
    """Patch the guest GUI before launch; retries install into their fresh VM."""
    import shlex
    from pathlib import Path

    script = Path(__file__).with_name("grass_map_init.py").read_text()
    command = "printf '%s\\n' password | sudo -S python3 -c " + shlex.quote(script)
    response = manager._request(
        "POST/execute", {"json": {"command": ["bash", "-c", command]}},
    )
    response.raise_for_status()
    result = response.json()
    if result.get("status") != "success" or result.get("returncode") != 0:
        raise RuntimeError(f"GrassGIS map-init patch failed: {result}")
    logger.info("%s", result.get("output", "").strip())
    return True


def kalgebra_launch_step(step: Dict[str, Any]) -> Dict[str, Any]:
    """Launch KAlgebra with one malloc arena; other steps pass through.

    kalgebra-kai http_server.cpp:226 memcpy's 4096 bytes from a ~100-byte
    response; in a thread arena that over-read segfaults the app mid-init
    (RemoteDisconnected). One arena keeps heap room above the string.
    """
    if step.get("func") == "launch" and "/app/bin/kalgebra" in str(step.get("command", "")):
        return {**step, "command": "MALLOC_ARENA_MAX=1 " + step["command"]}
    return step


def build_sb_task(env, sb_config_path: str) -> Tuple[Any, Any]:
    """Construct the per-app (VMManager, VMTask) pair bound to ``env``.

    The manager's lazy DesktopEnv slot is replaced with the already-running
    env, so the sci classes use the worker's VM (and its forwarded ports)
    instead of booting their own.
    """
    sci = _import_sci()
    from sci.vm import vmanager as sb_vmanager

    sb_config = load_sb_config(sb_config_path)
    sb_type = sb_config.get("type")
    if sb_config.get("sort") != "VM":
        raise RuntimeError(
            f"Only sort=VM ScienceBoard tasks are supported (got {sb_config.get('sort')!r})"
        )

    module = _resolve_app_module(sci, sb_type)
    manager_cls = getattr(module, "VMManager")
    task_cls = getattr(module, "VMTask")

    vlog = FakeVLog(os.path.join(getattr(env, "result_dir", "/tmp"), "result.out"))

    manager = manager_cls(
        version=sb_config.get("version", "0.1"),
        provider_name=env.provider_name,
        path_to_vm=env.path_to_vm,
        headless=True,
        port=GUEST_APP_PORT,
    )
    manager.vlog = vlog
    # Replace the lazy DesktopEnv factory with the live env (entered=True).
    sb_vmanager.ENVS[manager.key] = env

    _patch_manager_request(manager, env)
    _rebind_manager_mixin(manager, env)

    task = task_cls(
        config_path=sb_config_path,
        manager=manager,
        community=_null_community(),
        obs_types={sci.OBS.screenshot},
        primitives=set(),
        debug=False,
        relative=False,
    )
    task.vlog = vlog

    # VTask._init = VMware snapshot revert + guest reset.sh. The env-level
    # revert already happened in ScienceBoardDesktopEnv.reset, so attempt #1
    # is a no-op; init-retry attempts go through the provider revert path.
    init_state = {"attempt": 0}

    def _init(self) -> bool:
        init_state["attempt"] += 1
        manager._sb_wait_app = True  # the (re)started app needs the readiness wait again
        if init_state["attempt"] == 1:
            return True
        logger.warning(
            "ScienceBoard init retry %d for %s: reverting VM",
            init_state["attempt"] - 1,
            os.path.basename(sb_config_path),
        )
        try:
            with env.restart_hold():
                if not env._revert_to_snapshot():
                    env._start_emulator()
            # Cold restarts can allocate different host ports. Reset the
            # original mixin before wrapping it, so wrappers do not accumulate.
            _rebind_manager_mixin(manager, env)
            return True
        except Exception:
            logger.exception("VM revert during ScienceBoard init retry failed")
            return False

    task._init = types.MethodType(_init, task)
    if sb_type == "GrassGIS":
        task._sb_prepare_grass = lambda: _prepare_grass_map_init(manager)
        task.initialize = [{"func": "sb_prepare_grass"}, *task.initialize]
    # TeXstudio A-04 also launches KAlgebra, so match the command, not the type.
    task.initialize = [kalgebra_launch_step(step) for step in task.initialize]
    if sb_type in {"Celestia", "KAlgebra", "GrassGIS", "ChimeraX"}:
        def _app_ready() -> bool:
            if manager._sb_wait_app:
                if sb_type == "ChimeraX":
                    _wait_for_chimerax_ready(
                        manager, f"http://{env.vm_ip}:{env.server_port}/chimerax/run", {},
                    )
                else:
                    # Look up the current closure: a retry may have rebound it.
                    manager._sb_check_app_ready()
            return True

        # Task.init catches failures in init steps and reverts before retrying.
        # Launch-only tasks must pass readiness here, before init can succeed.
        task._sb_app_ready = _app_ready
        task.initialize = [*task.initialize, {"func": "sb_app_ready"}]
    return manager, task


def release_sb_task(manager) -> None:
    """Drop the live-env injection so a stale manager can't reach a closed env."""
    if manager is None:
        return
    try:
        from sci.vm import vmanager as sb_vmanager

        key = getattr(manager, "key", None)
        if key is not None:
            sb_vmanager.ENVS.pop(key, None)
    except Exception:  # pragma: no cover - best effort
        pass


def run_sb_task_init(task) -> bool:
    """Run the task's initialize steps (launch app, load files, ...)."""
    initialized = bool(task.init())
    if initialized:
        # Available app probes have passed inside the init retry loop.
        task.manager._sb_wait_app = False
    return initialized


class SBEvalUnavailableError(RuntimeError):
    """An eval request to the guest failed, so the score is unknown, not 0.

    post_task writes result.txt=ERROR for it (marks_task_error), and a plain
    --resume reruns the task.
    """

    marks_task_error = True


def evaluate_sb_task(task, stop_name: str, stop_args: List[str]) -> float:
    """Evaluate via the unmodified upstream eval chain.

    ``stop_name`` is one of DONE / FAIL / ANS / TIMEOUT, mirroring sci's
    Primitive names; ANS carries whitespace-split answer tokens (the same
    convention sci's ``CodeLike`` uses when parsing ``ANS foo bar``).
    """
    sci = _import_sci()
    stop_type = getattr(sci.Primitive, stop_name)
    import requests as _requests

    try:
        passed = task.eval(stop_type, list(stop_args))
    except _requests.ConnectionError as exc:
        # e.g. POST/lean/check reset by the guest: an infra failure. A read
        # timeout or a non-JSON (500) reply still scores 0: both can repeat
        # on every rerun when the agent's proof or file causes them.
        raise SBEvalUnavailableError(
            f"ScienceBoard evaluation request failed: {type(exc).__name__}: {exc}"
        ) from exc
    except Exception:
        logger.exception("ScienceBoard evaluation crashed; scoring 0")
        return 0.0
    return 1.0 if passed else 0.0


def parse_answer_action(action: Any) -> Optional[str]:
    """Extract the answer text from a GTA1 ``agent.answer(...)`` action string.

    Returns None when the action is not an answer submission.
    """
    command = action.get("command") if isinstance(action, dict) else action
    if not isinstance(command, str) or "agent.answer" not in command:
        return None
    match = re.search(r"agent\.answer\((.*)\)", command, re.DOTALL)
    if match is None:
        return None
    try:
        call = ast.parse(f"_f({match.group(1)})", mode="eval").body
        kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
        args = [ast.literal_eval(arg) for arg in call.args]
    except (SyntaxError, ValueError):
        logger.warning("Unparseable agent.answer action: %r", command)
        return None
    text = kwargs.get("answer_text", args[0] if args else "")
    return str(text)


def answer_to_stop_args(answer_text: str) -> List[str]:
    """Mirror sci's `ANS foo bar` -> ("foo", "bar") whitespace tokenization.

    sci compares the token list exactly. Drop a leading ``ANS`` (instructions
    say "answer via `ANS raster`", so policies echo it: GrassGIS A-09 lost 9
    runs) and anything after a leading number (a unit, "9.39 Å": ChimeraX
    C-06); every numeric expected answer is a single token."""
    tokens = str(answer_text).split()
    if tokens and tokens[0] == "ANS":
        tokens = tokens[1:]
    if len(tokens) > 1:
        try:
            float(tokens[0])
        except ValueError:
            pass
        else:
            tokens = tokens[:1]
    return tokens


def sb_app_context(sb_config: Dict[str, Any]) -> str:
    """Per-app guidance block appended to the task instruction.

    Reuses ScienceBoard's own per-app intro (``<APP>_IS``) and VM tips
    (``<APP>_VM_TIPS``) so the GTA1 policy/judge get the same domain warnings
    ScienceBoard's native agents receive.
    """
    sci = _import_sci()
    from sci import Prompts

    sb_type = sb_config.get("type", "")
    upper = sb_type.upper()
    parts: List[str] = []
    intro = getattr(Prompts, f"{upper}_IS", "")
    if intro:
        parts.append(f"You are working with {sb_type}, {intro}.")
    tips = getattr(Prompts, f"{upper}_VM_TIPS", getattr(Prompts, f"{upper}_TIPS", []))
    usage = getattr(Prompts, f"{upper}_VM_USAGE", [])
    for line in list(usage) + list(tips):
        parts.append(f"- {line}")

    expects_answer = any(
        item.get("type") == "stop" and item.get("value") == "ANS"
        for item in sb_config.get("evaluate", [])
    )
    if expects_answer:
        parts.append(
            "- This task requires submitting an answer: once you determined "
            "it, finish with the `answer` action containing only the answer "
            "value (no explanation)."
        )
    return "\n".join(parts)
