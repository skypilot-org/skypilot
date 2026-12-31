"""Hot Aisle configuration bootstrapping."""

from sky.provision import common


def bootstrap_instances(
        region: str, cluster_name_on_cloud: str,
        config: common.ProvisionConfig) -> common.ProvisionConfig:
    """Hot Aisle requires no auxiliary resources before VM creation."""
    del region, cluster_name_on_cloud
    return config
