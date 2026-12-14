"""Which consistency each Kubernetes read asks for.

Reads whose result feeds a write, a control decision, a wait loop or a
permission check read the API server; views and diagnostics may be served
from a cache.
"""
# pylint: disable=redefined-outer-name
import datetime
from unittest import mock

import pytest

from sky.adaptors import kubernetes
from sky.provision.kubernetes import debug
from sky.provision.kubernetes import instance
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import utils
from sky.provision.kubernetes import volume


@pytest.fixture
def made(monkeypatch, kube_reads_via_client):
    for name in ('api_client', 'core_api', 'apps_api', 'storage_api',
                 'node_api', 'custom_objects_api'):
        monkeypatch.setattr(kubernetes, name, mock.MagicMock())
    return kube_reads_via_client


_NOW = datetime.datetime.now(datetime.timezone.utc)


@pytest.mark.parametrize('call,consistency', [
    pytest.param(lambda: instance._get_pod_events('ctx', 'ns', 'p'),
                 reads.FRESH,
                 id='pod events the wait loops classify by'),
    pytest.param(lambda: instance._detect_cluster_event_reason_occurred(
        'ns', 'ctx', _NOW, 'TriggeredScaleUp'),
                 reads.FRESH,
                 id='scale-up events'),
    pytest.param(
        lambda: instance._get_pod_failure_reason_from_status('ctx', 'ns', 'p'),
        reads.CACHED,
        id='failure reason of a pod'),
    pytest.param(
        lambda: utils.get_port('svc', 'ns', 'ctx'), reads.FRESH, id='SSH port'),
    pytest.param(lambda: utils.check_secret_exists('s', 'ns', 'ctx'),
                 reads.FRESH,
                 id='secret before creating it'),
    pytest.param(lambda: utils.create_namespace('ns', 'ctx'),
                 reads.FRESH,
                 id='namespace before creating it'),
    pytest.param(lambda: utils.get_pvc_events('ctx', 'ns', 'pvc'),
                 reads.FRESH,
                 id='PVC events'),
    pytest.param(lambda: utils.diagnose_terminated_pod('ctx', 'ns', 'p'),
                 reads.CACHED,
                 id='terminated pod message'),
    pytest.param(lambda: utils.get_skypilot_pods('ctx'),
                 reads.CACHED,
                 id='SkyPilot pods'),
    pytest.param(lambda: volume._check_storage_class_volume_binding_mode(
        'ctx', mock.MagicMock()),
                 reads.CACHED,
                 id='storage class binding mode'),
    pytest.param(lambda: debug.context_reachable('ctx'),
                 reads.FRESH,
                 id='debug dump reachability'),
])
def test_read_consistency(made, call, consistency):
    # pylint: disable=protected-access
    call()
    assert made
    assert {read_consistency for _, _, read_consistency in made
           } == {consistency}
