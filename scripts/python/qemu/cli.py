"""Diagnostic CLI for exercising QEMU savevm/loadvm snapshots."""

from __future__ import annotations

import argparse
import json
import os
import time
from typing import List, Optional, Tuple, TYPE_CHECKING

from scripts.python.qemu.hmp import QEMUSnapshotManager
from task_helpers import find_task_domain, resolve_task_config

if TYPE_CHECKING:
    from desktop_env.desktop_env import DesktopEnv

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_SCRIPT_DIR)))


def _apply_singularity_server(server: str) -> None:
    if server == "local":
        os.environ["SINGULARITY_SSH_VM_HOST"] = "local"
        os.environ["SINGULARITY_SSH_HOST"] = ""
        os.environ["SINGULARITY_REMOTE_HOST"] = "localhost"
    elif server == "vmhost1":
        os.environ["SINGULARITY_SSH_VM_HOST"] = "vmhost1"
        os.environ["SINGULARITY_SSH_HOST"] = "vmhost1"
    elif server:
        os.environ["SINGULARITY_SSH_VM_HOST"] = server
        os.environ["SINGULARITY_SSH_HOST"] = server
        os.environ.pop("SINGULARITY_REMOTE_HOST", None)
    # Enable QEMU snapshot support (converts pflash to qcow2)
    os.environ["ENABLE_SNAPSHOTS"] = "1"


def _create_desktop_env(args: argparse.Namespace) -> "DesktopEnv":
    from desktop_env.desktop_env import DesktopEnv

    return DesktopEnv(
        path_to_vm=args.path_to_vm,
        action_space="pyautogui",
        provider_name=args.provider_name,
        region="",
        snapshot_name="",
        screen_size=(1920, 1080),
        headless=True,
        os_type="Ubuntu",
        require_a11y_tree=False,
        enable_proxy=True,
        client_password=args.client_password or "password",
    )


def _resolve_task(task_id_arg: str, examples_base: str) -> Tuple[str, str, str]:
    raw = (task_id_arg or "").strip()
    if "/" in raw:
        task_type, task_id = raw.split("/", 1)
        path = resolve_task_config(
            task_type.strip(), task_id.strip(), os.path.dirname(examples_base)
        )
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Task example not found: {path}")
        return task_type.strip(), task_id.strip(), path

    task_id = raw
    task_type = find_task_domain(task_id, os.path.dirname(examples_base))
    if task_type:
        return (
            task_type,
            task_id,
            resolve_task_config(task_type, task_id, os.path.dirname(examples_base)),
        )
    raise FileNotFoundError(f"Task id {task_id} not found under {examples_base}")


def _get_monitor_host_port(env: "DesktopEnv") -> Tuple[str, int]:
    """Extract the QEMU monitor host and port from a running DesktopEnv."""
    provider = env.provider
    monitor_port = getattr(provider, "monitor_port", None)
    if monitor_port is None:
        raise RuntimeError(
            "provider.monitor_port not set. Is this a Singularity provider?"
        )
    # The monitor binds on the VM host (could be remote like vmhost1)
    monitor_host = os.environ.get("SINGULARITY_REMOTE_HOST", "localhost")
    return monitor_host, int(monitor_port)


# ---------------------------------------------------------------------------
# Test actions — simple pyautogui actions to demonstrate state forking
# ---------------------------------------------------------------------------

CANDIDATE_ACTIONS = [
    {
        "name": "click_center",
        "desc": "Click center of screen",
        "action": {"action_type": "CLICK", "x": 960, "y": 540, "button": "left"},
    },
    {
        "name": "click_top_left",
        "desc": "Click top-left corner",
        "action": {"action_type": "CLICK", "x": 100, "y": 100, "button": "left"},
    },
    {
        "name": "type_hello",
        "desc": "Type 'hello world'",
        "action": {"action_type": "TYPING", "text": "hello world"},
    },
    {
        "name": "right_click_center",
        "desc": "Right-click center of screen",
        "action": {"action_type": "RIGHT_CLICK", "x": 960, "y": 540},
    },
]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _wait_for_vm_after_loadvm(
    server_url: str, max_attempts: int = 30
) -> Tuple[bool, float]:
    """Poll the VM screenshot endpoint until it responds. Returns (ok, elapsed)."""
    import requests as _requests

    t0 = time.time()
    for attempt in range(max_attempts):
        try:
            r = _requests.get(f"{server_url}/screenshot", timeout=(3, 5))
            if r.status_code == 200:
                return True, time.time() - t0
        except Exception:
            pass
        time.sleep(0.5)
    return False, time.time() - t0


def main() -> int:
    parser = argparse.ArgumentParser(description="Test QEMU savevm/loadvm snapshots.")
    parser.add_argument(
        "--task_id", help="e.g. chrome/6c4c23a1-... (required unless --reuse)"
    )
    parser.add_argument("--provider_name", default="singularity")
    parser.add_argument(
        "--singularity_server", default="vmhost1", choices=["local", "vmhost1"]
    )
    parser.add_argument("--path_to_vm", default=None)
    parser.add_argument("--client_password", default="password")
    parser.add_argument("--out_dir", default="results/snapshot_test")
    parser.add_argument(
        "--num_actions",
        type=int,
        default=4,
        help="How many candidate actions to test (max 4)",
    )
    parser.add_argument("--log_level", default="INFO")
    # Reuse mode: connect to already-running VM (skip boot+setup)
    parser.add_argument(
        "--reuse",
        action="store_true",
        help="Connect to an already-running VM instead of launching a new one",
    )
    parser.add_argument(
        "--server_port", type=int, help="Server port of running VM (for --reuse)"
    )
    parser.add_argument(
        "--monitor_port", type=int, help="QEMU monitor port of running VM (for --reuse)"
    )
    parser.add_argument(
        "--vm_host", default="vmhost1", help="Host where VM is running (for --reuse)"
    )
    args = parser.parse_args()

    os.chdir(_REPO_ROOT)
    from logging_helper import setup_logging

    logger = setup_logging(args.log_level)

    print("=" * 60)
    print("QEMU Snapshot (savevm/loadvm) Test")
    print("=" * 60)

    # Output directory
    if args.task_id:
        examples_base = os.path.join(_REPO_ROOT, "evaluation_examples", "examples")
        task_type, task_id, example_path = _resolve_task(args.task_id, examples_base)
        with open(example_path, "r") as f:
            example = json.load(f)
        print(f"Task: {task_type}/{task_id}")
        out_dir = os.path.join(_REPO_ROOT, args.out_dir, task_type, task_id)
    else:
        task_type, task_id, example = "reuse", "manual", None
        out_dir = os.path.join(_REPO_ROOT, args.out_dir, "reuse")
    os.makedirs(out_dir, exist_ok=True)
    print(f"Output: {out_dir}")

    env: Optional["DesktopEnv"] = None
    snapshot_mgr: Optional[QEMUSnapshotManager] = None
    controller: Optional["PythonController"] = None
    server_url: Optional[str] = None
    monitor_host: Optional[str] = None
    monitor_port_val: Optional[int] = None
    owns_vm = False  # True if we launched the VM and should close it

    try:
        if args.reuse:
            # --reuse mode: connect to an already-running VM
            if not args.server_port or not args.monitor_port:
                print("ERROR: --reuse requires --server_port and --monitor_port")
                return 1
            from desktop_env.controllers.python import PythonController

            monitor_host = args.vm_host
            monitor_port_val = args.monitor_port
            server_url = f"http://{args.vm_host}:{args.server_port}"
            controller = PythonController(
                vm_ip=args.vm_host, server_port=args.server_port
            )
            print(
                f"\n[1/5] Reusing VM at {server_url} (monitor {monitor_host}:{monitor_port_val})"
            )
            # Quick check
            import requests

            r = requests.get(f"{server_url}/screenshot", timeout=(5, 10))
            if r.status_code != 200:
                print(f"  ERROR: VM not responsive (status {r.status_code})")
                return 1
            print("  VM is responsive.")
        else:
            # Full launch mode
            if not args.task_id:
                print("ERROR: --task_id required when not using --reuse")
                return 1
            if args.provider_name == "singularity":
                _apply_singularity_server(args.singularity_server)
                os.environ.setdefault("OSWORLD_WORKER_INDEX", "0")
                os.environ.setdefault("OSWORLD_NUM_ENVS", "1")

            print("\n[1/5] Launching VM and running task setup...")
            env = _create_desktop_env(args)
            obs = env.reset(task_config=example)
            if not isinstance(obs, dict):
                obs = env._get_obs()
            print("  VM is ready and task setup complete.")
            owns_vm = True
            try:
                env.controller.end_recording("/dev/null", save=False)
            except Exception:
                pass
            controller = env.controller
            monitor_host_raw, monitor_port_val = _get_monitor_host_port(env)
            monitor_host = monitor_host_raw
            server_url = f"http://{monitor_host}:{env.server_port}"

        # 2. Capture baseline screenshot (s_t)
        print("\n[2/5] Capturing baseline screenshot s_t...")
        s_t = controller.get_screenshot()
        if s_t:
            baseline_path = os.path.join(out_dir, "s_t_baseline.png")
            with open(baseline_path, "wb") as f:
                f.write(s_t)
            print(f"  Saved: {baseline_path} ({len(s_t)} bytes)")
        else:
            print("  WARNING: Could not get baseline screenshot")

        # 3. Connect to QEMU monitor and savevm
        print("\n[3/5] Connecting to QEMU monitor and saving VM state...")
        print(f"  Monitor: {monitor_host}:{monitor_port_val}")

        snapshot_mgr = QEMUSnapshotManager(monitor_host, monitor_port_val)
        snapshot_mgr.connect()

        snap_info = snapshot_mgr.info_snapshots()
        print(f"  Existing snapshots:\n{snap_info}")

        snapshot_mgr.savevm("test_state_t")

        # 4. For each candidate action: execute, screenshot, loadvm
        print(
            f"\n[4/5] Testing {min(args.num_actions, len(CANDIDATE_ACTIONS))} candidate actions with savevm/loadvm..."
        )
        actions_to_test = CANDIDATE_ACTIONS[: args.num_actions]
        results: List[dict] = []

        for i, candidate in enumerate(actions_to_test):
            action_name = candidate["name"]
            action_desc = candidate["desc"]
            action = candidate["action"]

            print(f"\n  --- Action {i + 1}/{len(actions_to_test)}: {action_desc} ---")

            t0 = time.time()
            controller.execute_action(action)
            exec_time = time.time() - t0

            time.sleep(1.0)  # UI settle

            s_next = controller.get_screenshot()
            if s_next:
                next_path = os.path.join(out_dir, f"s_t1_{action_name}.png")
                with open(next_path, "wb") as f:
                    f.write(s_next)
                print(f"  s_t+1 saved ({len(s_next)} bytes)")
            else:
                next_path = None
                print("  WARNING: Could not get screenshot after action")

            results.append(
                {
                    "action_name": action_name,
                    "action_desc": action_desc,
                    "action": action,
                    "exec_time_s": round(exec_time, 2),
                    "screenshot_path": next_path,
                    "screenshot_size": len(s_next) if s_next else 0,
                }
            )

            # Restore to s_t
            snapshot_mgr.loadvm("test_state_t")

            ok, elapsed = _wait_for_vm_after_loadvm(server_url)
            if ok:
                print(f"  Restored in {elapsed:.1f}s")
            else:
                print(f"  FAILED to recover after {elapsed:.1f}s!")
                try:
                    diag = snapshot_mgr.info_snapshots(timeout=5)
                    print(f"  QEMU monitor alive. Snapshots: {diag[:200]}")
                except Exception as diag_e:
                    print(f"  QEMU monitor unreachable: {diag_e}")
                print("  Aborting.")
                break

        # 5. Cleanup snapshot
        print("\n[5/5] Cleaning up...")
        try:
            snapshot_mgr.delvm("test_state_t")
            print("  Deleted snapshot 'test_state_t'")
        except Exception as e:
            print(f"  Warning: could not delete snapshot: {e}")

        # Summary
        print("\n" + "=" * 60)
        print("RESULTS SUMMARY")
        print("=" * 60)
        print(f"Task: {task_type}/{task_id}")
        print(f"Baseline: s_t_baseline.png")
        print(f"Actions tested: {len(results)}")
        for r in results:
            print(
                f"  - {r['action_name']}: {r['action_desc']} "
                f"(exec={r['exec_time_s']}s, screenshot={r['screenshot_size']} bytes)"
            )
        print(f"\nAll files in: {out_dir}")
        print("=" * 60)

        # Save summary JSON
        summary_path = os.path.join(out_dir, "snapshot_test_summary.json")
        with open(summary_path, "w") as f:
            json.dump(
                {"task_type": task_type, "task_id": task_id, "results": results},
                f,
                indent=2,
            )
        print(f"Summary: {summary_path}")

        return 0

    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 1
    except Exception as e:
        print(f"\nERROR: {e}")
        import traceback

        traceback.print_exc()
        return 1
    finally:
        if snapshot_mgr:
            snapshot_mgr.close()
        if owns_vm and env is not None:
            try:
                env.close()
                print("VM closed.")
            except Exception as e:
                print(f"Warning: failed to close VM: {e}")
        elif args.reuse:
            print("(VM left running — reuse mode)")
