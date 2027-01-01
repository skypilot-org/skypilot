"""Unit tests for sky.provision.vast.utils."""
import shlex
from unittest import mock

from packaging import requirements
import pytest

from sky import exceptions
from sky.adaptors import vast as vast_adaptor
from sky.provision.vast import instance as vast_instance
from sky.provision.vast import utils as vast_utils
from sky.setup_files import dependencies


def _use_listing(monkeypatch, listing):
    sdk = mock.Mock()
    sdk.show_instances.return_value = listing
    monkeypatch.setattr(vast_adaptor, 'vast', lambda: sdk)


def test_list_instances_keys_instances_by_id(monkeypatch):
    _use_listing(monkeypatch, [
        {
            'id': 101,
            'actual_status': 'running',
            'label': 'c1-head',
            'ssh_port': 2222
        },
        {
            'id': 102,
            'actual_status': None,
            'label': 'c1-worker'
        },
    ])

    instances = vast_utils.list_instances()

    assert set(instances) == {'101', '102'}
    assert instances['101']['status'] == 'RUNNING'
    assert instances['101']['name'] == 'c1-head'
    assert instances['102']['status'] == 'UNKNOWN'


def test_list_instances_empty_account(monkeypatch):
    _use_listing(monkeypatch, [])

    assert not vast_utils.list_instances()


# '' is what vastai-sdk releases before 1.1.0 return once Vast rejects their
# /api/v0/instances/ call (#10517); the others are other non-listings.
@pytest.mark.parametrize('listing', [
    '',
    None,
    {
        'success': False,
        'error': 'deprecated_endpoint'
    },
])
def test_list_instances_rejects_non_list(monkeypatch, listing):
    _use_listing(monkeypatch, listing)

    with pytest.raises(exceptions.ClusterStatusFetchingError,
                       match=r'vastai-sdk>=1\.1\.0'):
        vast_utils.list_instances()


def test_query_instances_does_not_report_unlisted_cluster_as_gone(monkeypatch):
    # An empty status dict would tell the status refresh that the cluster was
    # terminated, while its instances keep running.
    _use_listing(monkeypatch, '')

    with pytest.raises(exceptions.ClusterStatusFetchingError):
        vast_instance.query_instances('c1', 'c1-abcd', provider_config={})


def test_vast_extra_survives_controller_shell_quoting():
    # Controller setup passes each cloud dependency to the shell as
    # "<requirement>", so a double quote inside it would be stripped and
    # leave an invalid marker.
    sdk_specs = [
        spec for spec in dependencies.extras_require['vast']
        if spec.startswith('vastai-sdk')
    ]
    assert len(sdk_specs) == 1
    words = shlex.split(f'"{sdk_specs[0]}"')
    assert len(words) == 1
    req = requirements.Requirement(words[0])
    assert req.name == 'vastai-sdk'
    assert req.specifier.contains('1.1.0')
    assert not req.specifier.contains('1.0.13')
    assert not req.specifier.contains('0.2.5')
