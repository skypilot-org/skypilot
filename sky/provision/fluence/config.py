"""Fluence configuration bootstrapping."""

from sky.provision import common


def bootstrap_instances(
        region: str, cluster_name_on_cloud: str,
        config: common.ProvisionConfig) -> common.ProvisionConfig:
    """Bootstraps instances for the given cluster."""
    del region, cluster_name_on_cloud  # unused
    return config
