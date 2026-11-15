"""AWS instance management utilities for run_multienv_gta1."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
from typing import Optional

logger = logging.getLogger("run_multienv_gta1")


from mm_agents.gta1.utils.errors import InstanceFailedError  # noqa: F401 – re-export for backwards compat


def _skip_aws_termination(provider_name: Optional[str] = None) -> bool:
    """True if we should not terminate instances. In debug mode only skip for AWS; for docker/singularity always terminate."""
    if provider_name is not None and provider_name != "aws":
        return False
    return os.getenv("OSWORLD_DEBUG_MODE", "0") == "1"


def terminate_aws_instance_ids(region: str, instance_ids: list) -> None:
    """
    Terminate only the given AWS instance IDs (e.g. instances used in this run).

    Args:
        region: AWS region
        instance_ids: List of instance ID strings to terminate
    """
    if not instance_ids:
        return
    try:
        import boto3

        ec2 = boto3.client("ec2", region_name=region)
        ec2.terminate_instances(InstanceIds=list(instance_ids))
        logger.info(
            f"Terminated {len(instance_ids)} instance(s) from this run: {instance_ids}"
        )
        # Wait for them to be terminated
        waiter = ec2.get_waiter("instance_terminated")
        waiter.wait(InstanceIds=list(instance_ids))
        logger.info("✅ Instances from this run are terminated.")
    except Exception as e:
        logger.error(f"Error terminating instances {instance_ids}: {e}")


def terminate_aws_instances_via_script(region: str):
    """
    Terminate all AWS instances using terminate_all_instances.sh script with --wait flag.

    Args:
        region: AWS region to check for instances
    """
    script_path = os.path.join(os.path.dirname(__file__), "terminate_all_instances.sh")
    if not os.path.exists(script_path):
        logger.warning(
            f"terminate_all_instances.sh not found at {script_path}, skipping AWS cleanup"
        )
        return

    try:
        logger.info(
            f"Running terminate_all_instances.sh --wait --provider_name aws for region {region}..."
        )
        # Set AWS_REGION environment variable and run the script with --wait
        env = os.environ.copy()
        env["AWS_REGION"] = region
        result = subprocess.run(
            ["bash", script_path, "--wait", "--provider_name", "aws"],
            env=env,
            capture_output=True,
            text=True,
            timeout=300,  # 5 minute timeout for safety
        )
        if result.returncode == 0:
            logger.info("✅ All AWS instances terminated successfully")
            if result.stdout:
                logger.info(f"Script output: {result.stdout}")
        else:
            logger.warning(
                f"terminate_all_instances.sh exited with code {result.returncode}"
            )
            if result.stderr:
                logger.warning(f"Script error: {result.stderr}")
    except subprocess.TimeoutExpired:
        logger.error("terminate_all_instances.sh timed out after 5 minutes")
    except Exception as e:
        logger.error(f"Error running terminate_all_instances.sh: {e}")


def _register_aws_instance(
    env,
    args: argparse.Namespace,
    run_instance_ids: list | None,
    run_dir: str | None,
) -> None:
    """Append env's instance ID to run_instance_ids and write instance_ids.txt if applicable."""
    if (
        run_instance_ids is None
        or args.provider_name != "aws"
        or _skip_aws_termination(args.provider_name)
        or not getattr(env, "path_to_vm", None)
    ):
        return
    run_instance_ids.append(env.path_to_vm)
    if not run_dir:
        return
    try:
        with open(
            os.path.join(run_dir, "instance_ids.txt"), "w", encoding="utf-8"
        ) as f:
            f.write("\n".join(run_instance_ids))
    except OSError:
        pass


def _unregister_aws_instance(
    env,
    run_instance_ids: list | None,
    run_dir: str | None,
) -> None:
    """Remove env's instance ID from run_instance_ids and rewrite instance_ids.txt."""
    if not run_instance_ids or not env or not getattr(env, "path_to_vm", None):
        return
    try:
        run_instance_ids.remove(env.path_to_vm)
    except ValueError:
        pass
    if not run_dir:
        return
    try:
        with open(
            os.path.join(run_dir, "instance_ids.txt"), "w", encoding="utf-8"
        ) as f:
            f.write("\n".join(run_instance_ids))
    except OSError:
        pass
