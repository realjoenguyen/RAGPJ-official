import os
from abc import ABC, abstractmethod

# Central RAM defaults per provider type.  Every place that needs a RAM_SIZE
# value should import from here so we have a single source of truth.
DEFAULT_RAM_SIZE: dict[str, str] = {
    "singularity": "5G",
    "docker": "4G",
}

# GT-Rollout resource defaults used by the worker process.
GT_ROLLOUT_RAM_SIZE: str = os.environ.get("RAM_SIZE", "6G")

# Keep VM CPU count constant for a run. Older builds promoted chrome/gimp tasks
# to 4 vCPUs, but changing CPU_CORES between tasks forces full VM restarts.


def resolve_task_cpu_cores(
    task_config: dict | None, default: str | int | None = None
) -> str:
    """Resolve the CPU core count a task should launch/reset with."""
    default_cores = str(
        default if default is not None else os.environ.get("CPU_CORES", "2")
    )
    explicit_cores = os.environ.get("CPU_CORES")
    if explicit_cores is not None and str(explicit_cores).strip():
        return str(explicit_cores).strip()
    return default_cores


class Provider(ABC):
    def __init__(self, region: str = None):
        """
        Region of the cloud service.
        """
        self.region = region

    @abstractmethod
    def start_emulator(self, path_to_vm: str, headless: bool, *args, **kwargs):
        """
        Method to start the emulator.
        """
        pass

    @abstractmethod
    def get_ip_address(self, path_to_vm: str) -> str:
        """
        Method to get the private IP address of the VM. Private IP means inside the VPC.
        """
        pass

    @abstractmethod
    def save_state(self, path_to_vm: str, snapshot_name: str):
        """
        Method to save the state of the VM.
        """
        pass

    @abstractmethod
    def revert_to_snapshot(self, path_to_vm: str, snapshot_name: str) -> str:
        """
        Method to revert the VM to a given snapshot.
        """
        pass

    @abstractmethod
    def stop_emulator(self, path_to_vm: str):
        """
        Method to stop the emulator.
        """
        pass


class VMManager(ABC):
    checked_and_cleaned = False

    @abstractmethod
    def initialize_registry(self, **kwargs):
        """
        Initialize registry.
        """
        pass

    @abstractmethod
    def add_vm(self, vm_path, **kwargs):
        """
        Add the path of new VM to the registration.
        """
        pass

    @abstractmethod
    def delete_vm(self, vm_path, **kwargs):
        """
        Delete the registration of VM by path.
        """
        pass

    @abstractmethod
    def occupy_vm(self, vm_path, pid, **kwargs):
        """
        Mark the path of VM occupied by the pid.
        """
        pass

    @abstractmethod
    def list_free_vms(self, **kwargs):
        """
        List the paths of VM that are free to use allocated.
        """
        pass

    @abstractmethod
    def check_and_clean(self, **kwargs):
        """
        Check the registration list, and remove the paths of VM that are not in use.
        """
        pass

    @abstractmethod
    def get_vm_path(self, **kwargs):
        """
        Get a virtual machine that is not occupied, generate a new one if no free VM.
        """
        pass
