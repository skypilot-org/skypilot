"""Run:ai has no catalog: resources are requested per workload."""
from typing import Dict, List, Optional

from sky.catalog import common


def list_accelerators(
        gpus_only: bool,
        name_filter: Optional[str],
        region_filter: Optional[str],
        quantity_filter: Optional[int],
        case_sensitive: bool = True,
        all_regions: bool = False,
        require_price: bool = True) -> Dict[str, List[common.InstanceTypeInfo]]:
    """Returns nothing: the Run:ai API does not list a project's GPU models."""
    del (gpus_only, name_filter, region_filter, quantity_filter, case_sensitive,
         all_regions, require_price)
    return {}
