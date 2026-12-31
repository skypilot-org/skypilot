"""Hot Aisle Cloud service catalog."""

import hashlib
import json
import os
import re
import typing
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, Union

from sky.adaptors import common as adaptors_common
from sky.catalog import common
from sky.provision.hotaisle import hotaisle_utils
from sky.utils import annotations
from sky.utils import resources_utils
from sky.utils import ux_utils
from sky.utils.db import kv_cache

if typing.TYPE_CHECKING:
    import pandas as pd

    from sky.clouds import cloud
else:
    pd = adaptors_common.LazyImport('pandas')

_REGION = 'global'
_EMPTY_COLUMNS = [
    'InstanceType',
    'AcceleratorName',
    'AcceleratorCount',
    'vCPUs',
    'MemoryGiB',
    'Price',
    'Region',
    'GpuInfo',
    'SpotPrice',
    'Spec',
]


def _bytes_to_gib(value: Optional[Union[int, float]]) -> Optional[float]:
    if value is None:
        return None
    return float(value) / (1024**3)


def _display_number(value: Optional[float]) -> str:
    if value is None:
        return '0'
    if value.is_integer():
        return str(int(value))
    return f'{value:.1f}'.rstrip('0').rstrip('.')


def _slug(value: str) -> str:
    return re.sub(r'[^A-Za-z0-9]+', '-', value).strip('-').lower() or 'gpu'


def _gpu_name(gpus: List[Dict[str, Any]]) -> Optional[str]:
    if not gpus:
        return None
    gpu = gpus[0]
    model = str(gpu.get('model') or '').strip()
    if model:
        return model.replace(' ', '_')
    manufacturer = str(gpu.get('manufacturer') or '').strip()
    if manufacturer:
        return manufacturer.replace(' ', '_')
    return 'GPU'


def _gpu_count(gpus: List[Dict[str, Any]]) -> int:
    return sum(int(gpu.get('count', 0) or 0) for gpu in gpus)


def _instance_type_from_specs(specs: Dict[str, Any]) -> str:
    spec_json = json.dumps(specs, sort_keys=True, separators=(',', ':'))
    spec_hash = hashlib.sha1(spec_json.encode('utf-8')).hexdigest()[:8]
    memory_gib = _bytes_to_gib(specs.get('ram_capacity'))
    disk_gib = _bytes_to_gib(specs.get('disk_capacity'))
    name = (f'ha-c{specs.get("cpu_cores")}-'
            f'm{_display_number(memory_gib)}-'
            f'd{_display_number(disk_gib)}')
    gpus = specs.get('gpus') or []
    gpu_count = _gpu_count(gpus)
    gpu_name = _gpu_name(gpus)
    if gpu_count > 0 and gpu_name is not None:
        name += f'-g{gpu_count}x{_slug(gpu_name)}'
    return f'{name}-{spec_hash}'


def _gpu_info(gpus: List[Dict[str, Any]]) -> Optional[str]:
    if not gpus:
        return None
    return str({
        'Gpus': [{
            'Name': _gpu_name(gpus),
            'Count': _gpu_count(gpus),
            'Manufacturer': gpus[0].get('manufacturer'),
            'MemoryInfo': {
                'SizeInMiB': 0
            },
        }]
    })


def _row_from_available_vm(vm_type: Dict[str, Any]) -> Dict[str, Any]:
    specs = dict(vm_type.get('Specs') or {})
    gpus = specs.get('gpus') or []
    gpu_name = _gpu_name(gpus)
    gpu_count = _gpu_count(gpus)
    price_cents = vm_type.get('OnDemandPrice')
    price = None if price_cents is None else float(price_cents) / 100.0
    return {
        'InstanceType': _instance_type_from_specs(specs),
        'AcceleratorName': gpu_name,
        'AcceleratorCount': gpu_count if gpu_count > 0 else None,
        'vCPUs': specs.get('cpu_cores'),
        'MemoryGiB': _bytes_to_gib(specs.get('ram_capacity')),
        'Price': price,
        'Region': _REGION,
        'GpuInfo': _gpu_info(gpus),
        'SpotPrice': None,
        'Spec': json.dumps(specs, sort_keys=True),
    }


class _Catalog(NamedTuple):
    available: 'pd.DataFrame'
    metadata: 'pd.DataFrame'


def _cache_prefix(client: hotaisle_utils.HotAisleClient) -> str:
    scope = json.dumps([client.endpoint, client.get_team()])
    return 'hotaisle:' + hashlib.sha256(scope.encode()).hexdigest() + ':'


def _get_catalog() -> _Catalog:
    # Concurrent local requests may have different shell credentials.
    return _load_catalog(
        os.environ.get(hotaisle_utils.HOTAISLE_API_TOKEN_ENV_VAR),
        os.environ.get(hotaisle_utils.HOTAISLE_ENDPOINT_ENV_VAR),
        os.environ.get(hotaisle_utils.HOTAISLE_TEAM_ENV_VAR))


@annotations.lru_cache(scope='request')
def _load_catalog(api_token: Optional[str], endpoint: Optional[str],
                  team: Optional[str]) -> _Catalog:
    try:
        client = hotaisle_utils.HotAisleClient(api_token, endpoint, team)
        prefix = _cache_prefix(client)
    except Exception:  # pylint: disable=broad-except
        empty = pd.DataFrame(columns=_EMPTY_COLUMNS)
        return _Catalog(empty, empty)
    try:
        inventory = client.list_available_virtual_machines()
    except Exception:  # pylint: disable=broad-except
        inventory = []

    offers: Dict[str, Dict[str, Any]] = {}
    metadata: Dict[str, Dict[str, Any]] = {}
    for vm_type in inventory:
        row = _row_from_available_vm(vm_type)
        if int(vm_type.get('Quantity', 0) or 0) > 0:
            offers.setdefault(row['InstanceType'], row)
        else:
            metadata[row['InstanceType']] = row

    # The last allocation may remove a shape from inventory altogether.
    # Prefer its launch price over a sold-out entry with no current price.
    for value in kv_cache.get_cache_entries_by_prefix(prefix).values():
        row = json.loads(value)
        metadata[row['InstanceType']] = row
    available = pd.DataFrame(offers.values(), columns=_EMPTY_COLUMNS)
    if metadata.keys() <= offers.keys():
        return _Catalog(available, available)
    metadata.update(offers)
    return _Catalog(available, pd.DataFrame(metadata.values()))


def instance_type_exists(instance_type: str) -> bool:
    return common.instance_type_exists_impl(_get_catalog().metadata,
                                            instance_type)


def validate_region_zone(
        region: Optional[str],
        zone: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if zone is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Hot Aisle does not support zones.')
    if region is None:
        return None, None
    if region.lower() != _REGION:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'Invalid region {region!r} for Hot Aisle. '
                             f'Expected {_REGION!r}.')
    return _REGION, None


def get_hourly_cost(instance_type: str,
                    use_spot: bool = False,
                    region: Optional[str] = None,
                    zone: Optional[str] = None) -> float:
    if use_spot:
        raise ValueError('Hot Aisle does not support spot instances.')
    if zone is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Hot Aisle does not support zones.')
    return common.get_hourly_cost_impl(_get_catalog().metadata, instance_type,
                                       use_spot, region, zone)


def get_vcpus_mem_from_instance_type(
        instance_type: str) -> Tuple[Optional[float], Optional[float]]:
    return common.get_vcpus_mem_from_instance_type_impl(_get_catalog().metadata,
                                                        instance_type)


def get_accelerators_from_instance_type(
        instance_type: str) -> Optional[Dict[str, Union[int, float]]]:
    return common.get_accelerators_from_instance_type_impl(
        _get_catalog().metadata, instance_type)


def get_default_instance_type(
    cpus: Optional[str] = None,
    memory: Optional[str] = None,
    disk_tier: Optional[resources_utils.DiskTier] = None,
    local_disk: Optional[str] = None,
    region: Optional[str] = None,
    zone: Optional[str] = None,
    use_spot: bool = False,
    max_hourly_cost: Optional[float] = None,
) -> Optional[str]:
    del disk_tier, local_disk
    if cpus is None and memory is None:
        cpus = '1+'
    return common.get_instance_type_for_cpus_mem_impl(_get_catalog().available,
                                                      cpus, memory, region,
                                                      zone, use_spot,
                                                      max_hourly_cost)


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
) -> Tuple[Optional[List[str]], List[str]]:
    del local_disk
    if use_spot:
        return None, ['Spot instances are not supported on Hot Aisle.']
    if zone is not None:
        with ux_utils.print_exception_no_traceback():
            raise ValueError('Hot Aisle does not support zones.')
    return common.get_instance_type_for_accelerator_impl(
        df=_get_catalog().available,
        acc_name=acc_name,
        acc_count=acc_count,
        cpus=cpus,
        memory=memory,
        use_spot=use_spot,
        region=region,
        zone=zone,
        max_hourly_cost=max_hourly_cost)


def regions() -> List['cloud.Region']:
    return common.get_region_zones(_get_catalog().available, use_spot=False)


def get_region_zones_for_instance_type(instance_type: str,
                                       use_spot: bool) -> List['cloud.Region']:
    if use_spot:
        return []
    df = _get_catalog().available
    df = df[df['InstanceType'] == instance_type]
    return common.get_region_zones(df, use_spot=False)


def get_offer_from_instance_type(
        instance_type: str) -> Tuple[str, Optional[float]]:
    """Snapshot the JSON specs and hourly price before inventory changes."""
    df = _get_catalog().metadata
    df = df[df['InstanceType'] == instance_type]
    if df.empty:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(f'No Hot Aisle instance type {instance_type}.')
    row = df.iloc[0]
    price = None if pd.isna(row['Price']) else float(row['Price'])
    return row['Spec'], price


def record_deployment(client: hotaisle_utils.HotAisleClient,
                      specs: Dict[str, Any], price: Optional[float]) -> None:
    """Keep the launch offer for restarts even if the last VM sold out."""
    row = _row_from_available_vm({'Specs': specs})
    row['Price'] = price
    key = _cache_prefix(client) + row['InstanceType']
    kv_cache.add_or_update_cache_entry(key, json.dumps(row), float('inf'))


def list_accelerators(
    gpus_only: bool,
    name_filter: Optional[str],
    region_filter: Optional[str],
    quantity_filter: Optional[int],
    case_sensitive: bool = True,
    all_regions: bool = False,
    require_price: bool = True,
) -> Dict[str, List[common.InstanceTypeInfo]]:
    del require_price
    return common.list_accelerators_impl('HotAisle',
                                         _get_catalog().available, gpus_only,
                                         name_filter, region_filter,
                                         quantity_filter, case_sensitive,
                                         all_regions)
