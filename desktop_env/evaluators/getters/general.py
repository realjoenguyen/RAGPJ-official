import logging
from typing import Dict
import requests

logger = logging.getLogger("desktopenv.getters.general")


def _execute_vm_command(env, config: Dict[str, str]):
    command = config["command"]
    shell = config.get("shell", False)
    controller = getattr(env, "controller", None)
    if controller is not None and hasattr(controller, "execute_command"):
        kwargs = {"shell": shell}
        if "timeout" in config:
            kwargs["timeout_s"] = config["timeout"]
        return controller.execute_command(command, **kwargs)

    vm_ip = env.vm_ip
    port = env.server_port
    try:
        response = requests.post(
            f"http://{vm_ip}:{port}/execute",
            json={"command": command, "shell": shell},
            timeout=config.get("timeout", 30),
        )
    except Exception as e:
        logger.error("Failed to execute VM command: %s", e)
        return None

    if response.status_code == 200:
        return response.json()

    logger.error(
        "Failed to execute VM command. Status code: %d",
        response.status_code,
    )
    return None


def get_vm_command_line(env, config: Dict[str, str]):
    result = _execute_vm_command(env, config)
    if result is not None:
        return result.get("output")
    logger.error("Failed to get vm command line.")
    return None


def get_vm_command_error(env, config: Dict[str, str]):
    result = _execute_vm_command(env, config)
    if result is not None:
        return result.get("error")
    logger.error("Failed to get vm command line error.")
    return None


def get_vm_terminal_output(env, config: Dict[str, str]):
    return env.controller.get_terminal_output()
