"""Managed task outcomes and cleanup on Kueue Pod groups."""
import copy
from unittest import mock

import pytest

from sky.jobs import kueue
from sky.jobs import state
from sky.utils import common_utils
from sky.utils import schemas

_TARGET = dict(context='local', namespace='jobs', seconds=120)


@pytest.fixture(autouse=True)
def reset_targets():
    kueue.targets.cache_clear()
    yield
    kueue.targets.cache_clear()


def test_config():

    def validate(target):
        common_utils.validate_schema(
            {'jobs': {
                'kueue_workload_retention': [target]
            }}, schemas.get_config_schema(), 'Invalid config: ')

    validate(_TARGET)
    validate(dict(_TARGET, seconds=0))
    for target in [
            dict(_TARGET, seconds=-1),
            dict(_TARGET, seconds='120'),
            dict(_TARGET, namespace=''), {
                'seconds': 120
            }
    ]:
        with pytest.raises(ValueError):
            validate(target)


def test_controller_config_outlives_job_overrides():
    with mock.patch.object(kueue.skypilot_config,
                           'get_nested',
                           return_value=[_TARGET,
                                         dict(_TARGET, seconds=0)]):
        assert kueue.targets() == {('local', 'jobs'): 120}
    with mock.patch.object(kueue.skypilot_config, 'get_nested',
                           return_value=[]):
        assert kueue.targets() == {('local', 'jobs'): 120}


def test_disabled():
    with mock.patch.object(kueue.skypilot_config, 'get_nested', return_value=[]), \
         mock.patch.object(kueue.global_user_state, 'get_handle_from_cluster_name') as handle:
        kueue.record_outcome('cluster', 5, 1, 1000)
        handle.assert_not_called()


@pytest.fixture
def group(monkeypatch):
    pod = mock.Mock()
    pod.metadata.uid = 'pod-uid'
    pod.metadata.annotations = {'skypilot-managed-job-id': '5'}
    core = mock.Mock()
    core.list_namespaced_pod.return_value.items = [pod]
    workload = {
        'metadata': {
            'uid': 'workload-uid',
            'resourceVersion': '10',
            'name': 'cluster',
            'finalizers': ['another.io/keep'],
            'ownerReferences': [
                dict(apiVersion='v1', kind='Pod', uid='pod-uid')
            ],
        },
        'status': {
            'conditions': [dict(type='Admitted', status='True')]
        },
    }
    reader = mock.Mock()
    reader.list_namespaced_custom_object.return_value = {'items': [workload]}
    api = mock.Mock()
    api.patch_namespaced_custom_object_status.return_value = {
        'metadata': dict(workload['metadata'], resourceVersion='11')
    }
    monkeypatch.setattr(kueue.reads, 'core_api', lambda *a, **kw: core)
    monkeypatch.setattr(kueue.reads, 'custom_objects_api',
                        lambda *a, **kw: reader)
    monkeypatch.setattr(kueue.kubernetes, 'custom_objects_api', lambda ctx: api)
    return workload, reader, api


def _publish():
    kueue._publish('local', 'jobs', 'cluster', 5, 1, 'Failed', 1000.25)


def test_publish_preserves_native_status_and_uses_new_version(group):
    workload, reader, api = group
    native = dict(type='Finished', status='True', reason='Succeeded')
    workload['status']['conditions'].append(native)
    _publish()
    assert reader.list_namespaced_custom_object.call_args.kwargs[
        'field_selector'] == 'metadata.name=cluster'
    status = api.patch_namespaced_custom_object_status.call_args.kwargs['body']
    assert status['metadata'] == dict(uid='workload-uid', resourceVersion='10')
    conditions = status['status']['conditions']
    assert conditions[:-1] == workload['status']['conditions']
    assert conditions[-1] == dict(
        type='skypilot.co/JobFinished',
        status='True',
        reason='Failed',
        message='SkyPilot job 5, task 1',
        lastTransitionTime='1970-01-01T00:16:40.250000+00:00')
    meta = api.patch_namespaced_custom_object.call_args.kwargs['body'][
        'metadata']
    assert meta['resourceVersion'] == '11'
    assert meta['finalizers'] == ['another.io/keep', kueue._FINALIZER]
    assert meta['labels'][kueue._FINALIZER] == 'true'
    assert meta['annotations']['skypilot.co/managed-task-id'] == '1'


@pytest.mark.parametrize('case',
                         ['replaced', 'deleting', 'other-kind', 'conflicting'])
def test_ambiguous_workload_is_untouched(group, case):
    workload, _, api = group
    meta = workload['metadata']
    if case == 'replaced':
        meta['ownerReferences'][0]['uid'] = 'old-pod'
    elif case == 'deleting':
        meta['deletionTimestamp'] = '2026-01-01T00:00:00Z'
    elif case == 'other-kind':
        meta['ownerReferences'][0]['kind'] = 'Job'
    else:
        workload['status']['conditions'].append(
            dict(type=kueue._CONDITION, status='True', reason='Succeeded'))
    _publish()
    assert not api.mock_calls


def test_conflict_retry_keeps_concurrent_finalizer(group):
    workload, reader, api = group
    newer = copy.deepcopy(workload)
    newer['metadata']['resourceVersion'] = '12'
    newer['metadata']['finalizers'].append('another.io/new')

    def conflict(**kwargs):
        newer[
            'status'] = api.patch_namespaced_custom_object_status.call_args.kwargs[
                'body']['status']
        api.patch_namespaced_custom_object.side_effect = None
        raise kueue.kubernetes.api_exception()(status=409)

    reader.list_namespaced_custom_object.side_effect = [{
        'items': [workload]
    }, {
        'items': [newer]
    }]
    api.patch_namespaced_custom_object.side_effect = conflict
    _publish()
    api.patch_namespaced_custom_object_status.assert_called_once()
    meta = api.patch_namespaced_custom_object.call_args.kwargs['body'][
        'metadata']
    assert meta['resourceVersion'] == '12'
    assert meta['finalizers'] == [
        'another.io/keep', 'another.io/new', kueue._FINALIZER
    ]


@pytest.mark.parametrize('status, expected', [
    (state.ManagedJobStatus.SUCCEEDED, 'Succeeded'),
    (state.ManagedJobStatus.FAILED, 'Failed'),
    (state.ManagedJobStatus.FAILED_SETUP, 'Failed'),
    (state.ManagedJobStatus.CANCELLED, None),
    (state.ManagedJobStatus.RECOVERING, None),
])
def test_persisted_status(group, monkeypatch, status, expected):
    _, reader, api = group
    handle = mock.Mock(spec=kueue.cloud_vm_ray_backend.CloudVmRayResourceHandle)
    handle.launched_resources = mock.Mock(cloud=kueue.clouds.Kubernetes())
    handle.cluster_name_on_cloud = 'cluster'
    monkeypatch.setattr(kueue, 'targets', lambda: {('local', 'jobs'): 120})
    monkeypatch.setattr(kueue.global_user_state, 'get_handle_from_cluster_name',
                        lambda name: handle)
    monkeypatch.setattr(kueue.global_user_state, 'get_cluster_yaml_dict',
                        lambda path: {'provider': _TARGET})
    monkeypatch.setattr(kueue.kubernetes_utils, 'get_namespace_from_config',
                        lambda provider: 'jobs')
    monkeypatch.setattr(state, 'get_job_status_with_task_id', lambda *a: status)
    kueue.record_outcome('cluster', 5, 1, 1000)
    if expected is None:
        assert not api.mock_calls
        return
    body = api.patch_namespaced_custom_object_status.call_args.kwargs['body']
    assert body['status']['conditions'][-1]['reason'] == expected
    # A controller that cannot list the Workload cannot discover it on
    # restart. It must not add a finalizer or raise into cluster cleanup.
    api.reset_mock()
    reader.list_namespaced_custom_object.side_effect = PermissionError()
    kueue.record_outcome('cluster', 5, 1, 1000)
    assert not api.mock_calls


def test_recovery_uses_deletion_timestamp_and_preserves_other_finalizers(group):
    workload, _, api = group
    meta = workload['metadata']
    meta['finalizers'].append(kueue._FINALIZER)
    kueue._release_expired('local', 'jobs', 120)
    assert not api.mock_calls
    meta['deletionTimestamp'] = '1970-01-01T00:16:40Z'
    with mock.patch.object(kueue.time, 'time', return_value=1119.9):
        kueue._release_expired('local', 'jobs', 120)
        assert not api.mock_calls
    with mock.patch.object(kueue.time, 'time', return_value=1120):
        kueue._release_expired('local', 'jobs', 120)
    patch = api.patch_namespaced_custom_object.call_args.kwargs['body']
    assert patch == {
        'metadata': dict(uid='workload-uid',
                         resourceVersion='10',
                         finalizers=['another.io/keep'],
                         labels={kueue._FINALIZER: None})
    }


def test_zero_drains_even_before_deletion(group):
    workload, _, api = group
    workload['metadata']['finalizers'].append(kueue._FINALIZER)
    kueue._release_expired('local', 'jobs', 0)
    api.patch_namespaced_custom_object.assert_called_once()


def test_client_cannot_enable_retention(tmp_path, monkeypatch):
    config = kueue.skypilot_config
    path = tmp_path / 'config.yaml'
    path.write_text('jobs: {}', encoding='utf-8')
    with monkeypatch.context() as patch:
        patch.setenv(config.ENV_VAR_SKYPILOT_CONFIG, str(path))
        config.reload_config()
        client = {'jobs': {'kueue_workload_retention': [_TARGET]}}
        with config.override_skypilot_config(client, from_loopback=False):
            assert not kueue.targets()
    config.reload_config()


def test_one_unavailable_namespace_does_not_block_another(monkeypatch):
    monkeypatch.setattr(kueue, 'targets', lambda: {
        ('down', 'jobs'): 60,
        ('up', 'jobs'): 120
    })
    release = mock.Mock(side_effect=[TimeoutError(), None])
    monkeypatch.setattr(kueue, '_release_expired', release)
    with mock.patch.object(kueue.time, 'sleep', side_effect=StopIteration):
        with pytest.raises(StopIteration):
            kueue.reconcile_loop()
    assert release.call_args_list == [
        mock.call('down', 'jobs', 60),
        mock.call('up', 'jobs', 120)
    ]


def test_wrong_managed_job(group):
    _, reader, api = group
    kueue._publish('local', 'jobs', 'cluster', 55, 0, 'Succeeded', 1000)
    reader.list_namespaced_custom_object.assert_not_called()
    assert not api.mock_calls


def test_permission_failure_on_status_does_not_add_finalizer(group):
    _, _, api = group
    api.patch_namespaced_custom_object_status.side_effect = (
        kueue.kubernetes.api_exception()(status=403))
    with pytest.raises(kueue.kubernetes.api_exception()):
        _publish()
    api.patch_namespaced_custom_object.assert_not_called()
