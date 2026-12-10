"""A script that generates the Fluence catalog.

Fluence lists its GPU VM offers in a public API that needs no credentials.

Usage:
    python fetch_fluence.py [<output-file>]

Writes ~/.sky/catalogs/v8/fluence/vms.csv when no file name is given.
"""

import csv
import io
import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import requests

from sky.provision.fluence import utils

logger = logging.getLogger(__name__)

API_URL = os.environ.get('FLUENCE_API_URL', 'https://api.fluence.dev')
OFFERS_PATH = '/v3/gpu/offers'
PAGE_SIZE = 200
REQUEST_TIMEOUT_SECONDS = 60

# Fluence's model slug (and, for models sold in more than one memory size, the
# memory per GPU in GiB) to SkyPilot's canonical accelerator name. A model that
# is not listed here is skipped, so that nothing is published under a name
# that SkyPilot users cannot request.
_ACCELERATOR_NAMES: Dict[str, str] = {
    'a10': 'A10',
    'a40': 'A40',
    'a4000': 'RTXA4000',
    'a5000': 'RTXA5000',
    'rtxa6000': 'RTXA6000',
    'b200': 'B200',
    'b300': 'B300',
    'h100': 'H100',
    'h200': 'H200',
    'l4': 'L4',
    'l40': 'L40',
    'l40s': 'L40S',
    'rtx4090': 'RTX4090',
    'rtx5090': 'RTX5090',
    'rtx6000ada': 'RTX6000-Ada',
    'rtxpro6000': 'RTXPRO6000',
}
# SkyPilot names the 40 GB A100 'A100' and the 32 GB V100 'V100-32GB'.
_ACCELERATOR_NAMES_BY_VRAM: Dict[Tuple[str, int], str] = {
    ('a100', 40): 'A100',
    ('a100', 80): 'A100-80GB',
    ('v100', 16): 'V100',
    ('v100', 32): 'V100-32GB',
}
# Only NVIDIA GPUs run SkyPilot's default CUDA images.
_VENDORS = ('nvidia',)

_HEADER = [
    'InstanceType',
    'UpstreamCloudId',
    'vCPUs',
    'MemoryGiB',
    'AcceleratorName',
    'AcceleratorCount',
    'GpuInfo',
    'Region',
    'Price',
    'SpotPrice',
]


def accelerator_name(model: str, vram_gib: int) -> Optional[str]:
    """Returns SkyPilot's name of a Fluence GPU model, or None if unknown."""
    name = _ACCELERATOR_NAMES_BY_VRAM.get((model, vram_gib))
    return name or _ACCELERATOR_NAMES.get(model)


def _gpu_info(name: str, count: int, vram_gib: int) -> str:
    memory_mib = vram_gib * 1024
    return json.dumps({
        'Gpus': [{
            'Name': name,
            'Count': count,
            'MemoryInfo': {
                'SizeInMiB': memory_mib
            },
        }],
        'TotalGpuMemoryInMiB': memory_mib * count,
    })


def fetch_offers() -> List[Dict[str, Any]]:
    """Returns every on-demand GPU VM offer that is on sale."""
    offers: List[Dict[str, Any]] = []
    page = 1
    while True:
        response = requests.get(f'{API_URL}{OFFERS_PATH}',
                                params={
                                    'workload': 'vm',
                                    'rentalType': 'on_demand',
                                    'nodes': 1,
                                    'page': page,
                                    'perPage': PAGE_SIZE,
                                },
                                timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        answer = response.json()
        offers.extend(answer['items'])
        if page >= answer['pagination']['totalPages']:
            return offers
        page += 1


def offers_to_rows(offers: List[Dict[str, Any]]) -> List[List[Any]]:
    """Turns offers into catalog rows, the cheapest per type and region."""
    cheapest: Dict[Tuple[str, str], List[Any]] = {}
    for offer in offers:
        try:
            gpu = offer['hardware']['gpu']
            if gpu['vendor'] not in _VENDORS:
                continue
            if offer['availability']['status'] == 'sold_out':
                continue
            name = accelerator_name(gpu['model'], int(gpu['vramGib']))
            if name is None:
                logger.warning(f'Skipping unknown GPU model {gpu["model"]!r}.')
                continue
            instance_type = utils.instance_type_from_offer(offer)
            region = offer['region']['label']
            price = float(offer['price']['perHour'])
            key = (instance_type, region)
            if key in cheapest and cheapest[key][8] <= price:
                continue
            count = int(gpu['count'])
            cheapest[key] = [
                instance_type,
                instance_type,
                float(offer['hardware']['vcpu']),
                float(offer['hardware']['memoryGib']),
                name,
                float(count),
                _gpu_info(name, count, int(gpu['vramGib'])),
                region,
                price,
                '',
            ]
        except (KeyError, TypeError, ValueError) as e:
            logger.warning(f'Skipping offer {offer.get("id")}: {e!r}')
    return [cheapest[key] for key in sorted(cheapest)]


def create_catalog(output_path: str) -> None:
    rows = offers_to_rows(fetch_offers())
    if not rows and os.path.exists(output_path):
        logger.warning('No GPU offer is on sale. Keeping the existing catalog '
                       f'at {output_path}.')
        return
    buffer = io.StringIO()
    writer = csv.writer(buffer, quoting=csv.QUOTE_MINIMAL)
    writer.writerow(_HEADER)
    writer.writerows(rows)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(buffer.getvalue())
    logger.info(f'Wrote {len(rows)} rows to {output_path}.')


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    args = sys.argv[1:]
    output_path = args[0] if args else '~/.sky/catalogs/v8/fluence/vms.csv'
    create_catalog(os.path.expanduser(output_path))


if __name__ == '__main__':
    main()
