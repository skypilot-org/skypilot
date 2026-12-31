"""Tests for Hot Aisle provisioning through the common dispatcher."""

from unittest import mock

import pytest

from sky import provision
from sky.provision import common
from sky.provision.hotaisle import hotaisle_utils


@pytest.fixture
def hotaisle_client(monkeypatch):
    client = mock.Mock(spec=hotaisle_utils.HotAisleClient)
    client.list_virtual_machines.return_value = []
    client.get_virtual_machine_state.return_value = 'running'
    client.provision_virtual_machine.return_value = {'name': 'new-vm'}
    monkeypatch.setattr(hotaisle_utils, 'HotAisleClient', lambda: client)
    return client


def _launch(count=1):
    config = common.ProvisionConfig(
        provider_config={},
        authentication_config={},
        docker_config={},
        node_config={'HotAisleSpec': {
            'cpu_cores': 16
        }},
        count=count,
        tags={},
        resume_stopped_nodes=True,
        ports_to_open_on_launch=None)
    config = provision.bootstrap_instances('HotAisle',
                                           region='global',
                                           cluster_name_on_cloud='cluster-abc',
                                           config=config)
    return provision.run_instances('HotAisle',
                                   'global',
                                   'cluster',
                                   'cluster-abc',
                                   config=config)


def test_launch_tags_new_head(hotaisle_client):
    description = 'skypilot-cluster:cluster-abc:head'
    hotaisle_client.list_virtual_machines.side_effect = [
        [], [{
            'name': 'new-vm',
            'description': description
        }]
    ]

    record = _launch()

    hotaisle_client.provision_virtual_machine.assert_called_once_with(
        {'cpu_cores': 16})
    hotaisle_client.update_virtual_machine.assert_called_once_with(
        'new-vm', description)
    assert record.head_instance_id == 'new-vm'
    assert record.created_instance_ids == ['new-vm']


def test_tag_failure_deletes_only_new_worker(hotaisle_client):
    hotaisle_client.list_virtual_machines.return_value = [{
        'name': 'existing-head',
        'description': 'skypilot-cluster:cluster-abc:head',
    }]
    error = hotaisle_utils.HotAisleAPIError('tag rejected')
    hotaisle_client.update_virtual_machine.side_effect = error

    with pytest.raises(hotaisle_utils.HotAisleAPIError) as exc:
        _launch(count=2)

    assert exc.value is error
    hotaisle_client.update_virtual_machine.assert_called_once_with(
        'new-vm', 'skypilot-cluster:cluster-abc:worker')
    hotaisle_client.delete_virtual_machine.assert_called_once_with('new-vm',
                                                                   force=True)


def test_failed_rollback_identifies_vm_for_manual_cleanup(hotaisle_client):
    hotaisle_client.update_virtual_machine.side_effect = TimeoutError(
        'tag timed out')
    hotaisle_client.delete_virtual_machine.side_effect = (
        hotaisle_utils.HotAisleAPIError('delete rejected'))

    with pytest.raises(common.StopFailoverError) as exc:
        _launch()

    hotaisle_client.delete_virtual_machine.assert_called_once_with('new-vm',
                                                                   force=True)
    assert 'new-vm' in str(exc.value)
    assert 'tag timed out' in str(exc.value)
    assert 'delete rejected' in str(exc.value)
    assert 'manually' in str(exc.value)


def test_failed_promotion_keeps_existing_worker(hotaisle_client):
    hotaisle_client.list_virtual_machines.return_value = [{
        'name': 'existing-worker',
        'description': 'skypilot-cluster:cluster-abc:worker',
    }]
    hotaisle_client.update_virtual_machine.side_effect = (
        hotaisle_utils.HotAisleAPIError('promotion rejected'))

    with pytest.raises(hotaisle_utils.HotAisleAPIError,
                       match='promotion rejected'):
        _launch()

    hotaisle_client.delete_virtual_machine.assert_not_called()
