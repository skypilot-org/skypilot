"""A script that generates the EverXCloud catalog.

Usage:
    python fetch_everxcloud.py [--output-dir DIR]

The catalog is built from the public pricing endpoint, which needs no API key.
The result is written to `<DIR>/everxcloud/vms.csv` (default: the current
directory).
"""
import argparse
import csv
import json
import os
import re
from typing import Any, Dict, List

import requests

ENDPOINT = 'https://api.everxcloud.ai/v1/public/pricing'
USER_AGENT = 'skypilot/everxcloud-catalog-fetcher'
# Full GPUs are sold in these counts. Slices (MIG, shared) are sold one at a
# time. Whether a given count is in stock is only known at launch time, when
# SkyPilot picks the cheapest live offer.
_FULL_GPU_COUNTS = (1, 2, 4, 8)

_MODEL_RE = re.compile(r'^(?P<base>.+?)-(?P<vram>\d+)gb(?P<rest>-.*)?$')
_VRAM_RE = re.compile(r'(\d+)gb')

# There is no AvailabilityZone column: EverXCloud has regions only, and a
# blank zone would make SkyPilot drop the row.
COLUMNS = [
    'InstanceType', 'AcceleratorName', 'AcceleratorCount', 'vCPUs', 'MemoryGiB',
    'Price', 'SpotPrice', 'Region', 'GpuInfo'
]


def _split_model(gpu_model: str):
    match = _MODEL_RE.match(gpu_model)
    if match is None:
        return gpu_model, None, ''
    return (match.group('base'), int(match.group('vram')),
            match.group('rest') or '')


def accelerator_name(gpu_model: str) -> str:
    """'rtx-pro-6000-96gb-mig-1g-24gb' -> 'RTXPRO6000-MIG-1g-24gb'."""
    base, _, rest = _split_model(gpu_model)
    name = base.upper().replace('-', '')
    if rest:
        kind, _, tail = rest.lstrip('-').partition('-')
        name += f'-{kind.upper()}' + (f'-{tail}' if tail else '')
    return name


def _vram_gb(row: Dict[str, Any]) -> int:
    """VRAM of one accelerator; for slices it is encoded in the model id."""
    if row.get('vram_gb'):
        return int(row['vram_gb'])
    _, vram, rest = _split_model(row['gpu_model'])
    found = _VRAM_RE.search(rest)
    if found:
        return int(found.group(1))
    return vram or 0


def build_rows(pricing: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Turns /v1/public/pricing rows into catalog rows."""
    rows = []
    for item in pricing:
        price_micro = item.get('from_hourly_price_micro')
        vcpu = item.get('vcpu_per_gpu')
        ram = item.get('ram_gb_per_gpu')
        if not price_micro or not vcpu or not ram:
            # No live capacity data for this model and region.
            continue
        gpu_model = item['gpu_model']
        _, _, rest = _split_model(gpu_model)
        counts = (1,) if rest else _FULL_GPU_COUNTS
        name = accelerator_name(gpu_model)
        vram_mib = _vram_gb(item) * 1024
        for count in counts:
            gpu_info = {
                'Gpus': [{
                    'Name': name,
                    'Manufacturer': 'NVIDIA',
                    'Count': float(count),
                    'MemoryInfo': {
                        'SizeInMiB': vram_mib
                    },
                    'TotalGpuMemoryInMiB': vram_mib * count,
                }],
                'TotalGpuMemoryInMiB': vram_mib * count,
            }
            rows.append({
                'InstanceType': f'{gpu_model}_{count}x',
                'AcceleratorName': name,
                'AcceleratorCount': count,
                'vCPUs': float(vcpu * count),
                'MemoryGiB': ram * count,
                'Price': price_micro / 1e6 * count,
                'SpotPrice': '',
                'Region': item['region'],
                'GpuInfo': json.dumps(gpu_info).replace('"', '\''),
            })
    return rows


def create_catalog(output_dir: str) -> str:
    resp = requests.get(ENDPOINT,
                        params={'currency': 'USD'},
                        headers={'User-Agent': USER_AGENT},
                        timeout=30)
    resp.raise_for_status()
    rows = build_rows(resp.json()['data'])
    out_dir = os.path.join(output_dir, 'everxcloud')
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, 'vms.csv')
    with open(path, 'w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(
            sorted(rows, key=lambda r: (r['InstanceType'], r['Region'])))
    return path


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output-dir', default='.')
    args = parser.parse_args()
    print(f'EverXCloud catalog saved to {create_catalog(args.output_dir)}')
