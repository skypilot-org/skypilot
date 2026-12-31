"""Tests for the vSphere catalog fetcher."""
import csv

import pytest

from sky.catalog.data_fetchers import fetch_vsphere


@pytest.mark.parametrize('device_name,model', [
    ('Quadro M4000', 'M4000'),
    ('GeForce RTX 2080 Ti', '2080 Ti'),
    ('GeForce RTX 2080', '2080'),
    ('Tesla V100-PCIE-16GB', 'V100'),
    ('Unknown GPU', None),
])
def test_find_preset_gpu_prefers_longest_model(device_name, model):
    gpu = fetch_vsphere._find_preset_gpu(device_name,
                                         fetch_vsphere.PRESET_GPU_LIST)
    assert (gpu['Model'] if gpu else None) == model


def test_vms_csv_uses_specs_of_matched_gpu(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_vsphere, 'get_accelerators_from_csv',
                        lambda: fetch_vsphere.PRESET_GPU_LIST)
    hosts = [{
        'Cluster': 'cluster',
        'TotalCPUcores': 32,
        'GpuInfo': {},
        'Accelerators': [{
            'DeviceName': 'Quadro M4000'
        }, {
            'DeviceName': 'GeForce RTX 2080 Ti'
        }],
    }]
    vms_csv = tmp_path / 'vms.csv'
    fetch_vsphere.initialize_vms_csv(str(vms_csv), hosts, 'vcenter')

    with open(vms_csv, encoding='utf-8') as f:
        rows = {row[0]: row for row in csv.reader(f)}
    assert rows['gpu.M4000'][3:5] == ['4', '8.0']
    assert rows['gpu.2080 Ti'][3:5] == ['4', '11.0']
