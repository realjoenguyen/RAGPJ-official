"""Install the ScienceBoard map-init fix in a disposable guest, before GRASS starts.

The host sends this stdlib-only script to the guest's Python. The base image
and upstream checkout are not modified.
"""

import ast
import os
from pathlib import Path
import tempfile


MAP_INIT = '''def init_map():
    # OSWorld: wait for this GUI operation, then verify its actual mapset.
    params = request.get_json()
    completed = threading.Event()
    result = {"ok": False}

    def switch_and_verify():
        try:
            from grass.script.core import gisenv

            switched = frame.datacatalog.tree.SwitchMapset(
                grassdb=params["grassdb"], location=params["location"],
                mapset=params["mapset"], show_confirmation=False,
            )
            current = gisenv()
            result["ok"] = bool(switched) and (
                os.path.realpath(current["GISDBASE"])
                == os.path.realpath(params["grassdb"])
                and current["LOCATION_NAME"] == params["location"]
                and current["MAPSET"] == params["mapset"]
            )
            if not result["ok"]:
                flask.logger.error("Map init mismatch: requested=%r actual=%r", params, current)
        except Exception:
            flask.logger.exception("Map initialization failed")
        finally:
            completed.set()

    import time as _time

    deadline = _time.monotonic() + 60
    # /dump answers while the data catalog still loads in a thread; a switch
    # then raises IndexError in the tree refresh after g.mapset succeeded.
    # ReloadTreeItems sets tree.busy, _loadItemsDone deletes it.
    while hasattr(frame.datacatalog.tree, "busy"):
        if _time.monotonic() >= deadline:
            flask.logger.error("Map initialization: catalog still loading after 60 seconds: %r", params)
            return "ERROR"
        _time.sleep(0.2)
    wx.CallAfter(switch_and_verify)
    if not completed.wait(timeout=max(0.0, deadline - _time.monotonic())):
        flask.logger.error("Map initialization exceeded 60 seconds: %r", params)
        return "ERROR"
    return "OK" if result["ok"] else "ERROR"
'''


def patch_file(path):
    source = path.read_text()
    functions = [node for node in ast.parse(source).body
                 if isinstance(node, ast.FunctionDef) and node.name == "init_map"]
    if len(functions) != 1:
        raise RuntimeError(f"Expected one GrassGIS init_map handler in {path}")
    node = functions[0]
    lines = source.splitlines(keepends=True)
    old = "".join(lines[node.lineno - 1:node.end_lineno])
    if old.rstrip() == MAP_INIT.rstrip():
        return
    if not all(part in old for part in (
        "frame.InitMapset", "response_event.wait(timeout=FLASK_TIMEOUT)",
    )):
        raise RuntimeError(f"Unrecognized GrassGIS init_map handler in {path}")
    updated = "".join(lines[:node.lineno - 1]) + MAP_INIT + "".join(lines[node.end_lineno:])
    compile(updated, str(path), "exec")
    # Atomic replacement: a failed install cannot leave a truncated GUI script.
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".osworld-grass-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(updated)
        os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


if __name__ == "__main__":
    paths = list(Path("/usr/lib").glob("grass*/gui/wxpython/wxgui.py"))
    if len(paths) != 1:
        raise RuntimeError(f"Expected one installed GrassGIS GUI, found {paths}")
    patch_file(paths[0])
    print("GrassGIS map initialization: 60s deadline and mapset verification installed")
