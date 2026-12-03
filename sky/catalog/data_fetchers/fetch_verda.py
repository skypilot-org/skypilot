"""A script that fetches Verda Cloud instance types and pricing info.

This script takes about 1 minute to finish.
"""

import csv
import io
import json
import logging
import os
import re
import sys
from typing import Dict, List

import requests

from sky import sky_logging

logger = sky_logging.init_logger('fetch_verda')


def _fetch_instance_types(base_url: str) -> List[Dict]:
    """Fetch all instance types and their location-specific prices."""
    url = f'{base_url}/instance-types'
    response = requests.get(url, params={'currency': 'usd'}, timeout=30)
    response.raise_for_status()
    return response.json()


def _extract_gpu_model(instance: Dict) -> str:
    """Extract GPU model from instance attributes or description.

    Args:
        instance: Instance type dictionary from Verda API

    Returns:
        str: GPU model name or empty string
    """
    # Try to get model from instance dictionary
    if 'model' in instance and instance['model']:
        return instance['model']

    # Fall back to extracting from GPU description
    if ('gpu' in instance and instance['gpu'] and
            'description' in instance['gpu']):
        gpu_desc = instance['gpu'].get('description', '')
        # Extract model name (e.g., "RTX A6000" from "1x NVIDIA RTX A6000 48GB")
        match = re.search(r'(?:NVIDIA\s+)?([A-Z0-9]+\s+[A-Z0-9]+|[A-Z0-9]+)',
                          gpu_desc)
        if match:
            return match.group(1).strip()

    return ''


def _format_accelerator_name(gpu_model: str, gpu_memory_gb: float) -> str:
    """Format accelerator name for catalog format.

    Only A100 models need memory suffix (40GB/80GB) since there are two types.
    Other GPU models should not include memory in the name.
    Also drop Tesla- prefix for Tesla GPUs,
    as SkyPilot assumes all Tesla GPUs are named as "V100"
    """
    if not gpu_model:
        return ''

    # Normalize GPU model name for catalog format
    accelerator_name = gpu_model.replace(' ', '-')

    # No need of "Tesla-" prefix for Tesla GPUs,
    # as SkyPilot assumes all Tesla GPUs are named as "V100"
    if accelerator_name.startswith('Tesla-'):
        accelerator_name = accelerator_name.replace('Tesla-', '')

    # Only A100 needs suffix if it 80GB, or else it is assumed it is 40GB
    if accelerator_name.startswith('A100-'):
        # Check if memory is already in the name
        if gpu_memory_gb == 40:
            accelerator_name = 'A100'
        elif gpu_memory_gb == 80:
            accelerator_name = 'A100-80GB'
        else:
            raise ValueError(f'Unsupported A100 memory: {gpu_memory_gb}')

    if gpu_model != accelerator_name:
        print(f'Accelerator name: {gpu_model} -> {accelerator_name}')
    return accelerator_name


def _build_gpu_info(accelerator_name: str, num_gpus: int,
                    gpu_memory_gb: float) -> str:
    """Build GpuInfo JSON string.

    Args:
        accelerator_name: Formatted accelerator name
        num_gpus: Number of GPUs
        gpu_memory_gb: GPU memory per GPU in GB

    Returns:
        str: JSON string for GpuInfo field
    """
    if num_gpus <= 0 or not accelerator_name or gpu_memory_gb <= 0:
        return ''

    total_gpu_memory_mib = gpu_memory_gb * 1024
    gpu_memory_mib = int(total_gpu_memory_mib / num_gpus)
    gpu_info_dict = {
        'Gpus': [{
            'Name': accelerator_name,
            'Count': num_gpus,
            'MemoryInfo': {
                'SizeInMiB': gpu_memory_mib
            },
        }],
        'TotalGpuMemoryInMiB': total_gpu_memory_mib,
    }
    # Convert to JSON string (csv.writer will handle proper escaping)
    return json.dumps(gpu_info_dict)


def create_catalog(output_path: str) -> None:
    """Create Verda Cloud catalog by fetching data from API.

    Args:
        output_path: Path to output CSV file
    """

    base_url = 'https://api.verda.com/v1'
    config_file_path = os.path.expanduser('~/.verda/config.json')
    if os.path.exists(config_file_path):
        with open(config_file_path, 'r', encoding='utf-8') as f:
            base_url = json.load(f).get('base_url', base_url)
    base_url = (os.environ.get('VERDA_BASE_URL', base_url) or
                'https://api.verda.com/v1')

    logger.info('Fetching instance types...')
    instance_types = _fetch_instance_types(base_url)
    logger.info(f'Fetched {len(instance_types)} instance types')

    # Create output directory if needed
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    # Build the CSV in memory to avoid replacing the existing catalog with a
    # partial file if generation fails.
    catalog_rows = 0
    processing_errors = 0
    with io.StringIO() as f:
        writer = csv.writer(f, quoting=csv.QUOTE_MINIMAL)

        # Write header
        writer.writerow([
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
        ])

        for instance in instance_types:
            try:
                # Extract data from instance dictionary
                instance_type_id = instance.get('instance_type', '')
                cpu_data = instance.get('cpu', {})
                memory_data = instance.get('memory', {})
                gpu_data = instance.get('gpu', {})
                gpu_memory_data = instance.get('gpu_memory', {})

                vcpus = (float(cpu_data.get('number_of_cores', 0))
                         if cpu_data else 0)
                memory_gib = (float(memory_data.get('size_in_gigabytes', 0))
                              if memory_data else 0)
                # GPU information
                num_gpus = gpu_data.get('number_of_gpus', 0) if gpu_data else 0
                gpu_memory_gb = (gpu_memory_data.get('size_in_gigabytes', 0)
                                 if gpu_memory_data else 0)

                # Extract and format GPU model
                if num_gpus > 0:
                    gpu_model = _extract_gpu_model(instance)
                    accelerator_name = _format_accelerator_name(
                        gpu_model, int(gpu_memory_gb / num_gpus))
                    gpu_info = _build_gpu_info(accelerator_name, num_gpus,
                                               gpu_memory_gb)
                else:
                    accelerator_name = ''
                    gpu_info = ''

                # location_prices describes the stable type-region offerings
                # and prices. Current free capacity is intentionally not used
                # for catalog generation; Verda checks it when provisioning.
                location_prices = instance.get('location_prices', [])
                if not location_prices:
                    logger.warning('No location prices found for instance type '
                                   f'{instance_type_id}; skipping.')
                    continue

                for location_price in location_prices:
                    spot_price = location_price.get('spot_price')
                    writer.writerow([
                        instance_type_id,
                        instance_type_id,
                        vcpus,
                        memory_gib,
                        accelerator_name,
                        float(num_gpus) if num_gpus > 0 else '',
                        gpu_info,
                        location_price['location_code'],
                        float(location_price['price_per_hour']),
                        float(spot_price) if spot_price is not None else '',
                    ])
                    catalog_rows += 1
            except Exception as e:  # pylint: disable=broad-except
                instance_type_id = instance.get('instance_type', 'unknown')
                logger.warning(
                    f'Error processing instance type {instance_type_id}: {e}')
                processing_errors += 1

        if processing_errors:
            raise RuntimeError('Failed to process one or more Verda instance '
                               'types; keeping the existing catalog.')
        if catalog_rows == 0:
            raise RuntimeError('Verda API returned no catalog offerings.')

        logger.info(f'Writing catalog to {output_path}')
        with open(output_path, 'w', encoding='utf-8') as out:
            out.write(f.getvalue())

    logger.info(f'Verda catalog saved to {output_path}')
    logger.info(f'Processed {len(instance_types)} instance types')


def main() -> None:
    """Write SkyPilot v8 catalog for Verda Cloud.

    The Verda instance-types endpoint is public and requires no credentials.
    Will write to ~/.sky/catalogs/v8/verda/vms.csv if no file name is provided.

    > python sky/catalog/data_fetchers/fetch_verda.py [<file-name>]
    """
    logging.basicConfig(level=logging.INFO,)
    args = sys.argv[1:]
    output_path = args[0] if args else '~/.sky/catalogs/v8/verda/vms.csv'
    output_file = os.path.expanduser(output_path)
    create_catalog(output_file)
    logger.info('Done!')


if __name__ == '__main__':
    main()
