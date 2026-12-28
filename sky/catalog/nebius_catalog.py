"""Nebius Catalog.

This module loads the service catalog file and can be used to query
instance types and pricing information for Nebius.
"""
import dataclasses
import os
import threading
import time
import typing
from typing import Callable, Dict, List, Optional, Tuple, Union

import pandas as pd

from sky import sky_logging
from sky import skypilot_config
from sky.catalog import common
from sky.clouds import Nebius
from sky.utils import common_utils
from sky.utils import resources_utils
from sky.utils import ux_utils

if typing.TYPE_CHECKING:
    from sky.clouds import cloud

# Keep it synced with the frequency in
# skypilot-catalog/.github/workflows/update-Nebius-catalog.yml
_PULL_FREQUENCY_HOURS = 7
_PERSONAL_PRICING_RETRY_SECONDS = 5 * 60

_vms_file = 'nebius/vms.csv'
_vms_tenant_file = 'nebius/vms_{}.csv'

_static_df = common.read_catalog(_vms_file,
                                 pull_frequency_hours=_PULL_FREQUENCY_HOURS)


@dataclasses.dataclass(frozen=True)
class _PersonalCatalogEntry:
    df: Optional[pd.DataFrame]
    expires_at: float
    retry_after: float = 0.0


_personal_catalogs: Dict[str, _PersonalCatalogEntry] = {}
_personal_catalog_locks: Dict[str, typing.Any] = {}
_personal_catalog_locks_guard = threading.Lock()
logger = sky_logging.init_logger(__name__)


def _get_cached_df(
        entry: Optional[_PersonalCatalogEntry],
        now: float) -> Optional[Union[pd.DataFrame, common.LazyDataFrame]]:
    if entry is None:
        return None
    if entry.df is not None and (now < entry.expires_at or
                                 now < entry.retry_after):
        return entry.df
    if now < entry.retry_after:
        return _static_df
    return None


def _get_personal_catalog_lock(tenant_id: str):
    # Only lock the creation of per-tenant locks. Catalog fetches for different
    # tenants should not block each other.
    with _personal_catalog_locks_guard:
        return _personal_catalog_locks.setdefault(tenant_id, threading.Lock())


# pylint: disable=import-outside-toplevel
def _get_df() -> Union[pd.DataFrame, common.LazyDataFrame]:
    if not skypilot_config.get_nested(
        ('nebius', 'use_personal_pricing'), default_value=True):
        return _static_df

    try:
        from sky.adaptors import nebius
        tenant_id = nebius.get_tenant_id()
    except Exception as e:  # pylint: disable=broad-except
        # Log at debug level: personal pricing is best-effort and falls
        # back to the static catalog, so a flaky external API must not
        # pollute user-facing CLI output (e.g. mid `sky launch`).
        logger.debug('Failed to get Nebius tenant ID. Falling back to the '
                     f'static catalog. {common_utils.format_exception(e)}')
        return _static_df

    if tenant_id is None:
        return _static_df

    now = time.time()
    entry = _personal_catalogs.get(tenant_id)
    cached_df = _get_cached_df(entry, now)
    if cached_df is not None:
        return cached_df

    with _get_personal_catalog_lock(tenant_id):
        # Another request may have populated the cache while this request was
        # waiting for the per-tenant lock.
        now = time.time()
        entry = _personal_catalogs.get(tenant_id)
        cached_df = _get_cached_df(entry, now)
        if cached_df is not None:
            return cached_df

        try:
            user_catalog = _fetch_user_catalog()
            personal_df = pd.concat([
                source.assign(
                    CatalogUpdatedAt=source.attrs.get('catalog_updated_at'))
                for source in (_static_df, user_catalog)
            ]).drop_duplicates(subset=['InstanceType', 'Region'], keep='last')

            catalog_path = common.get_catalog_path(
                _vms_tenant_file.format(tenant_id))
            expires_at = (os.path.getmtime(catalog_path) +
                          _PULL_FREQUENCY_HOURS * 3600)
            _personal_catalogs[tenant_id] = _PersonalCatalogEntry(
                df=personal_df, expires_at=expires_at)
            return personal_df
        except Exception as e:  # pylint: disable=broad-except
            # Log at debug level: personal pricing is best-effort and falls
            # back to the static (or stale personal) catalog, so a flaky
            # external API must not pollute user-facing CLI output (e.g.
            # mid `sky launch`).
            logger.debug('Failed to fetch personal pricing. Falling back to '
                         'the static catalog. '
                         f'{common_utils.format_exception(e)}')
            stale_df = entry.df if entry is not None else None
            _personal_catalogs[tenant_id] = _PersonalCatalogEntry(
                df=stale_df,
                expires_at=0,
                retry_after=time.time() + _PERSONAL_PRICING_RETRY_SECONDS)
            return stale_df if stale_df is not None else _static_df


def instance_type_exists(instance_type: str) -> bool:
    return common.instance_type_exists_impl(_get_df(), instance_type)


def validate_region_zone(
        region: Optional[str],
        zone: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if zone is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Nebius does not support zones.')
    return common.validate_region_zone_impl('nebius', _get_df(), region, zone)


def get_hourly_cost(instance_type: str,
                    use_spot: bool = False,
                    region: Optional[str] = None,
                    zone: Optional[str] = None) -> float:
    """Returns the cost, or the cheapest cost among all zones for spot."""
    if zone is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Nebius does not support zones.')
    return common.get_hourly_cost_impl(_get_df(), instance_type, use_spot,
                                       region, zone)


def get_vcpus_mem_from_instance_type(
        instance_type: str) -> Tuple[Optional[float], Optional[float]]:
    return common.get_vcpus_mem_from_instance_type_impl(_get_df(),
                                                        instance_type)


def _filter_spot_offers(
    df: Union[pd.DataFrame, common.LazyDataFrame],
    spot_offer_filter: Optional[Callable[[str, str], bool]],
) -> Union[pd.DataFrame, common.LazyDataFrame]:
    if spot_offer_filter is None:
        return df
    platforms = df['InstanceType'].str.split('_', n=1).str[0]
    # Drop only the spot offers a rule skips. Keep rows without a spot price:
    # they offer no spot VM, and dropping them would drop the CPU presets
    # that keep the default instance type of a spot request from being a GPU
    # (see common.get_instance_type_for_cpus_mem_impl).
    offers = zip(df['Region'], platforms, df['SpotPrice'])
    kept = [
        pd.isna(spot_price) or spot_offer_filter(region, platform)
        for region, platform, spot_price in offers
    ]
    return df.loc[kept]


def get_default_instance_type(
    cpus: Optional[str] = None,
    memory: Optional[str] = None,
    disk_tier: Optional[resources_utils.DiskTier] = None,
    local_disk: Optional[str] = None,
    region: Optional[str] = None,
    zone: Optional[str] = None,
    use_spot: bool = False,
    max_hourly_cost: Optional[float] = None,
    spot_offer_filter: Optional[Callable[[str, str], bool]] = None,
) -> Optional[str]:
    del local_disk  # unused

    def _filter_disk_type(instance_type: str) -> bool:
        valid, _ = Nebius.check_disk_tier(instance_type, disk_tier)
        return valid

    df = _filter_spot_offers(_get_df(), spot_offer_filter)
    df = df.loc[df['InstanceType'].apply(_filter_disk_type)]
    return common.get_instance_type_for_cpus_mem_impl(df, cpus, memory, region,
                                                      zone, use_spot,
                                                      max_hourly_cost)


def _load_existing_catalog(catalog_file) -> Optional[common.LazyDataFrame]:
    catalog_path = common.get_catalog_path(catalog_file)

    if not os.path.exists(catalog_path):
        return None
    last_update = os.path.getmtime(catalog_path)
    if last_update + _PULL_FREQUENCY_HOURS * 3600 < time.time():
        return None

    return common.read_catalog(catalog_file)


# pylint: disable=import-outside-toplevel
def _get_region_projects() -> Dict[str, str]:
    """Returns a mapping from region to project ID for the current tenant."""
    from sky.adaptors import nebius
    from sky.adaptors.nebius import iam

    projects_response = nebius.sync_call(iam().ProjectServiceClient(
        nebius.sdk()).list(
            iam().ListProjectsRequest(parent_id=nebius.get_tenant_id()),
            timeout=nebius.READ_TIMEOUT))

    region_to_project_id: Dict[str, str] = {}
    for project in projects_response.items:
        region = project.status.region
        if region not in region_to_project_id:
            # Respects the override logic from get_project_by_region.
            config_project_id = skypilot_config.get_effective_region_config(
                cloud='nebius',
                region=region,
                keys=('project_id',),
                default_value=None)
            region_to_project_id[
                region] = config_project_id or project.metadata.id
    return region_to_project_id


# pylint: disable=import-outside-toplevel
def _fetch_user_catalog() -> Union[pd.DataFrame, common.LazyDataFrame]:
    from sky.adaptors import nebius
    from sky.adaptors.nebius import billing
    from sky.catalog.data_fetchers import fetch_nebius

    catalog_file = _vms_tenant_file.format(nebius.get_tenant_id())

    existing_catalog = _load_existing_catalog(catalog_file)
    if existing_catalog is not None:
        return existing_catalog

    presets = []
    total_presets = 0
    for region, project_id in _get_region_projects().items():
        platforms = fetch_nebius.fetch_platforms_for_project(project_id)
        if not platforms:
            continue

        total_presets += sum(
            len(platform.spec.presets) for platform in platforms)
        presets.extend(
            fetch_nebius.estimate_platforms(
                platforms=platforms,
                parent_id=project_id,
                region=region,
                offer_types=[billing().OfferType.OFFER_TYPE_CONTRACT_PRICE]))

    # Unpriceable presets are skipped individually rather than raised, so a
    # systemic failure (expired credentials, a billing outage) would otherwise
    # write a mostly-empty personal catalog and cache it for
    # _PULL_FREQUENCY_HOURS, silently replacing contract prices with the
    # static list prices. Fail instead and let the caller fall back.
    num_failed = total_presets - len(presets)
    if not presets or num_failed * 2 > total_presets:
        raise RuntimeError(
            f'Failed to price {num_failed} out of {total_presets} Nebius '
            'presets; refusing to write a mostly-empty personal catalog.')

    fetch_nebius.write_preset_prices(presets,
                                     common.get_catalog_path(catalog_file))
    return common.read_catalog(catalog_file)


def get_accelerators_from_instance_type(
        instance_type: str) -> Optional[Dict[str, Union[int, float]]]:
    return common.get_accelerators_from_instance_type_impl(
        _get_df(), instance_type)


def get_instance_type_for_accelerator(
    acc_name: str,
    acc_count: int,
    cpus: Optional[str] = None,
    memory: Optional[str] = None,
    use_spot: bool = False,
    local_disk: Optional[str] = None,
    region: Optional[str] = None,
    zone: Optional[str] = None,
    max_hourly_cost: Optional[float] = None,
    spot_offer_filter: Optional[Callable[[str, str], bool]] = None,
) -> Tuple[Optional[List[str]], List[str]]:
    """Filter the instance types based on resource requirements.

    Returns a list of instance types satisfying the required count of
    accelerators with sorted prices and a list of candidates with fuzzy search.
    """
    del local_disk  # unused
    if zone is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Nebius does not support zones.')
    return common.get_instance_type_for_accelerator_impl(
        df=_filter_spot_offers(_get_df(), spot_offer_filter),
        acc_name=acc_name,
        acc_count=acc_count,
        cpus=cpus,
        memory=memory,
        use_spot=use_spot,
        region=region,
        zone=zone,
        max_hourly_cost=max_hourly_cost)


def regions() -> List['cloud.Region']:
    return common.get_region_zones(_get_df(), use_spot=False)


def get_region_zones_for_instance_type(
    instance_type: str,
    use_spot: bool,
    spot_offer_filter: Optional[Callable[[str, str], bool]] = None,
) -> List['cloud.Region']:
    df = _get_df()
    offers = df[df['InstanceType'] == instance_type]
    return common.get_region_zones(
        _filter_spot_offers(offers, spot_offer_filter), use_spot)


def list_accelerators(
        gpus_only: bool,
        name_filter: Optional[str],
        region_filter: Optional[str],
        quantity_filter: Optional[int],
        case_sensitive: bool = True,
        all_regions: bool = False,
        require_price: bool = True) -> Dict[str, List[common.InstanceTypeInfo]]:
    """Returns all instance types in Nebius offering GPUs."""

    del require_price  # Unused.
    return common.list_accelerators_impl('nebius', _get_df(), gpus_only,
                                         name_filter, region_filter,
                                         quantity_filter, case_sensitive,
                                         all_regions)
