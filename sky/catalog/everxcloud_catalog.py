""" EverXCloud | Catalog

This module loads the service catalog file and can be used to
query instance types and pricing information for EverXCloud.
"""

import typing
from typing import Any, Dict, List, Optional, Tuple, Union

from sky import sky_logging
from sky.adaptors import common as adaptors_common
from sky.catalog import common
from sky.utils import ux_utils

if typing.TYPE_CHECKING:
    import pandas as pd
    import requests
else:
    pd = adaptors_common.LazyImport('pandas')
    requests = adaptors_common.LazyImport('requests')

if typing.TYPE_CHECKING:
    from sky.clouds import cloud

# EverXCloud offers form a live marketplace, so prices move during the day.
# We pull the catalog every 7 hours to keep the information fresh. The final
# offer is always chosen at launch time.
_PULL_FREQUENCY_HOURS = 7
_CATALOG_COLUMNS = [
    'InstanceType', 'AcceleratorName', 'AcceleratorCount', 'vCPUs', 'MemoryGiB',
    'Price', 'SpotPrice', 'Region', 'GpuInfo'
]

logger = sky_logging.init_logger(__name__)


class _CatalogOrEmpty:
    """Catalog that reads as empty when it cannot be downloaded.

    EverXCloud is listed in `ALL_CLOUDS`, so unfiltered queries such as
    `sky show-gpus` load this catalog even for users who never enabled
    EverXCloud. A download failure with no local copy (for example a fresh
    install without network access to the hosted catalog) must not break
    those queries for the other clouds: EverXCloud then contributes no
    offerings. A local copy, even a stale one, is still used as before.
    """

    def __init__(self, lazy_df: common.LazyDataFrame) -> None:
        self._lazy_df = lazy_df

    def _load(self) -> 'pd.DataFrame':
        # Not cached: the download is retried on the next request, so a
        # long-running API server picks the catalog up once it is reachable.
        try:
            # pylint: disable=protected-access
            return self._lazy_df._load_df()
        except requests.exceptions.RequestException as e:
            logger.debug(f'EverXCloud catalog unavailable ({e}); treating it '
                         'as empty.')
            return pd.DataFrame(columns=_CATALOG_COLUMNS)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._load(), name)

    def __getitem__(self, key: Any) -> Any:
        return self._load()[key]


_df = _CatalogOrEmpty(
    common.read_catalog('everxcloud/vms.csv',
                        pull_frequency_hours=_PULL_FREQUENCY_HOURS))


def instance_type_exists(instance_type: str) -> bool:
    return common.instance_type_exists_impl(_df, instance_type)


def validate_region_zone(
        region: Optional[str],
        zone: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if zone is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('EverXCloud does not support zones.')
    return common.validate_region_zone_impl('everxcloud', _df, region, zone)


def get_hourly_cost(instance_type: str,
                    use_spot: bool = False,
                    region: Optional[str] = None,
                    zone: Optional[str] = None) -> float:
    """Returns the cost, or the cheapest cost among all zones for spot."""
    if zone is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('EverXCloud does not support zones.')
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
    del disk_tier, local_disk  # EverXCloud does not support disk tiers.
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
    del local_disk  # unused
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
    """Returns all instance types in EverXCloud offering GPUs."""
    del require_price  # Unused.
    return common.list_accelerators_impl('EverXCloud', _df, gpus_only,
                                         name_filter, region_filter,
                                         quantity_filter, case_sensitive,
                                         all_regions)
