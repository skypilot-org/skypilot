"""Tests for the GCP catalog fetcher."""
import importlib
from unittest import mock

import pandas as pd
import pytest


@pytest.fixture
def fetch_gcp():
    # The fetcher looks up credentials and builds API clients on import.
    with mock.patch('google.auth.default', return_value=(None, 'project')), \
            mock.patch('googleapiclient.discovery.build'):
        yield importlib.import_module('sky.catalog.data_fetchers.fetch_gcp')


def _sku(description, resource_group, usage_type, nanos):
    return {
        'description': description,
        'serviceRegions': ['us-central1'],
        'category': {
            'resourceFamily': 'Compute',
            'resourceGroup': resource_group,
            'usageType': usage_type,
        },
        'pricingInfo': [{
            'pricingExpression': {
                'tieredRates': [{
                    'unitPrice': {
                        'units': '0',
                        'nanos': nanos
                    }
                }]
            }
        }],
    }


def test_shared_core_e2_price(fetch_gcp, monkeypatch):
    """Shared-core E2 types show 2 vCPUs but are billed for a fraction."""
    machine_types = pd.DataFrame([{
        'InstanceType': instance_type,
        'vCPUs': 2,
        'MemoryGiB': memory,
        'Region': 'us-central1',
        'AvailabilityZone': 'us-central1-a',
    } for instance_type, memory in [
        ('e2-micro', 1.0),
        ('e2-small', 2.0),
        ('e2-medium', 4.0),
        ('e2-standard-2', 8.0),
    ]])
    monkeypatch.setattr(fetch_gcp, '_get_machine_types',
                        lambda region_prefix: machine_types)
    skus = [
        _sku('E2 Instance Core running in Americas', 'CPU', 'OnDemand',
             21811590),
        _sku('E2 Instance Ram running in Americas', 'RAM', 'OnDemand', 2923530),
        _sku('Spot Preemptible E2 Instance Core running in Americas', 'CPU',
             'Preemptible', 10000000),
        _sku('Spot Preemptible E2 Instance Ram running in Americas', 'RAM',
             'Preemptible', 1000000),
    ]

    df = fetch_gcp.get_vm_df(skus, 'us-').set_index('InstanceType')

    # The us-central1 on-demand prices that Google lists:
    # https://cloud.google.com/products/compute/pricing/general-purpose
    assert df['Price'].to_dict() == pytest.approx(
        {
            'e2-micro': 0.008376,
            'e2-small': 0.016753,
            'e2-medium': 0.033506,
            'e2-standard-2': 0.067011,
        },
        abs=1e-6)
    assert df['SpotPrice'].to_dict() == pytest.approx({
        'e2-micro': 0.0035,
        'e2-small': 0.007,
        'e2-medium': 0.014,
        'e2-standard-2': 0.028,
    })
    # The catalog still lists the vCPUs that the VM sees.
    assert (df['vCPUs'] == 2).all()
