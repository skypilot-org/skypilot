""" Fluence | Catalog

This module loads the service catalog file and can be used to
query instance types and pricing information for Fluence.
"""

import typing
from typing import Dict, List, Optional, Tuple, Union

from sky import sky_logging
from sky.adaptors import common as adaptors_common
from sky.catalog import common
from sky.utils import annotations

if typing.TYPE_CHECKING:
    import pandas as pd
    import requests

    from sky.clouds import cloud
else:
    pd = adaptors_common.LazyImport('pandas')
    requests = adaptors_common.LazyImport('requests')

logger = sky_logging.init_logger(__name__)

# Fluence capacity and prices change often, so pull the catalog every 7 hours.
_PULL_FREQUENCY_HOURS = 7

_COLUMNS = [
    'InstanceType', 'UpstreamCloudId', 'vCPUs', 'MemoryGiB', 'AcceleratorName',
    'AcceleratorCount', 'GpuInfo', 'Region', 'Price', 'SpotPrice'
]


class _FluenceCatalog:
    """The Fluence catalog, or an empty one when it cannot be downloaded.

    Until the hosted catalog has a Fluence file, downloading it fails. An
    empty catalog keeps every other cloud's listings and the optimizer
    working; Fluence just offers nothing until the catalog exists.
    """

    def __init__(self) -> None:
        self._catalog = common.read_catalog(
            'fluence/vms.csv', pull_frequency_hours=_PULL_FREQUENCY_HOURS)

    @annotations.lru_cache(scope='request')
    def _load_df(self) -> 'pd.DataFrame':
        try:
            return self._catalog.copy()
        except requests.exceptions.RequestException as e:
            logger.warning(f'The Fluence catalog is not available ({e}). '
                           'No Fluence instance types are offered.')
            return pd.DataFrame(columns=_COLUMNS).astype(
                {'AcceleratorName': str})

    def __getattr__(self, name: str):
        return getattr(self._load_df(), name)

    def __getitem__(self, key):
        return self._load_df()[key]


_df = _FluenceCatalog()


def instance_type_exists(instance_type: str) -> bool:
    return common.instance_type_exists_impl(_df, instance_type)


def validate_region_zone(
        region: Optional[str],
        zone: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    return common.validate_region_zone_impl('fluence', _df, region, zone)


def get_hourly_cost(instance_type: str,
                    use_spot: bool = False,
                    region: Optional[str] = None,
                    zone: Optional[str] = None) -> float:
    """Returns the cost, or the cheapest cost among all zones for spot."""
    return common.get_hourly_cost_impl(_df, instance_type, use_spot, region,
                                       zone)


def get_vcpus_mem_from_instance_type(
        instance_type: str) -> Tuple[Optional[float], Optional[float]]:
    return common.get_vcpus_mem_from_instance_type_impl(_df, instance_type)


def get_default_instance_type(
        cpus: Optional[str] = None,
        memory: Optional[str] = None,
        disk_tier: Optional[str] = None,
        local_disk: Optional[str] = None,
        region: Optional[str] = None,
        zone: Optional[str] = None,
        use_spot: bool = False,
        max_hourly_cost: Optional[float] = None) -> Optional[str]:
    del disk_tier, local_disk  # Fluence does not support disk tiers.
    # NOTE: After expanding catalog to multiple entries, you may
    # want to specify a default instance type or family.
    return common.get_instance_type_for_cpus_mem_impl(_df, cpus, memory, region,
                                                      zone, use_spot,
                                                      max_hourly_cost)


def get_accelerators_from_instance_type(
        instance_type: str) -> Optional[Dict[str, Union[int, float]]]:
    return common.get_accelerators_from_instance_type_impl(_df, instance_type)


def get_instance_type_for_accelerator(
    acc_name: str,
    acc_count: int,
    cpus: Optional[str] = None,
    memory: Optional[str] = None,
    use_spot: bool = False,
    local_disk: Optional[str] = None,
    region: Optional[str] = None,
    zone: Optional[str] = None,
    max_hourly_cost: Optional[float] = None
) -> Tuple[Optional[List[str]], List[str]]:
    """Returns a list of instance types that have the given accelerator."""
    del local_disk  # Fluence does not support local disk.
    return common.get_instance_type_for_accelerator_impl(
        df=_df,
        acc_name=acc_name,
        acc_count=acc_count,
        cpus=cpus,
        memory=memory,
        use_spot=use_spot,
        region=region,
        zone=zone,
        max_hourly_cost=max_hourly_cost)


def get_region_zones_for_instance_type(instance_type: str,
                                       use_spot: bool) -> List['cloud.Region']:
    df = _df[_df['InstanceType'] == instance_type]
    return common.get_region_zones(df, use_spot)


def list_accelerators(
        gpus_only: bool,
        name_filter: Optional[str],
        region_filter: Optional[str],
        quantity_filter: Optional[int],
        case_sensitive: bool = True,
        all_regions: bool = False,
        require_price: bool = True) -> Dict[str, List[common.InstanceTypeInfo]]:
    """Returns all instance types in Fluence offering accelerators."""
    del require_price  # Unused.
    return common.list_accelerators_impl('Fluence', _df, gpus_only, name_filter,
                                         region_filter, quantity_filter,
                                         case_sensitive, all_regions)
