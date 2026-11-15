from desktop_env import og_path

__path__.append(og_path(__name__))

from desktop_env.providers.base import VMManager, Provider  # noqa: E402


def create_vm_manager_and_provider(
    provider_name: str, region: str, use_proxy: bool = False
):
    """
    Factory function to get the Virtual Machine Manager and Provider instances based on the provided provider name.

    Args:
        provider_name (str): The name of the provider (e.g., "aws", "vmware", etc.)
        region (str): The region for the provider
        use_proxy (bool): Whether to use proxy-enabled providers (currently only supported for AWS)
    """
    provider_name = provider_name.lower().strip()
    if provider_name == "vmware":
        from desktop_env.providers.vmware.manager import VMwareVMManager
        from desktop_env.providers.vmware.provider import VMwareProvider

        return VMwareVMManager(), VMwareProvider(region)
    elif provider_name == "virtualbox":
        from desktop_env.providers.virtualbox.manager import VirtualBoxVMManager
        from desktop_env.providers.virtualbox.provider import VirtualBoxProvider

        return VirtualBoxVMManager(), VirtualBoxProvider(region)
    elif provider_name in ["aws", "amazon web services"]:
        raise NotImplementedError(
            "The AWS provider is not included in this release; "
            "use provider_name='docker' or 'singularity'."
        )
    elif provider_name == "docker":
        from desktop_env.providers.docker.manager import DockerVMManager
        from desktop_env.providers.docker.provider import DockerProvider

        return DockerVMManager(), DockerProvider(region)
    elif provider_name == "singularity":
        from desktop_env.providers.singularity.manager import SingularityVMManager
        from desktop_env.providers.singularity.provider import SingularityProvider

        return SingularityVMManager(), SingularityProvider(region)
    else:
        raise NotImplementedError(f"{provider_name} not implemented!")
