"""Context display names in `sky jobs queue` and `sky serve status`.

The API server adds `region_display_name` to the records, since the display
names are in its config; the client builds the INFRA column with it.
"""
from unittest import mock

from sky import skypilot_config
from sky.jobs import state as managed_job_state
from sky.jobs import utils as jobs_utils
from sky.jobs.server import core as jobs_core
from sky.schemas.api import responses
from sky.serve import serve_state
from sky.serve import serve_utils
from sky.serve.server import impl as serve_impl
from sky.server.requests.serializers import encoders
from sky.utils import config_utils

_CONTEXT = 'cluster-a1b2c3d4'
_CONFIG = {
    'kubernetes': {
        'context_configs': {
            _CONTEXT: {
                'display_name': 'training-prod'
            },
            'cluster-shared-1': {
                'display_name': 'shared'
            },
            'cluster-shared-2': {
                'display_name': 'shared'
            },
            'cluster-plain': {},
        }
    }
}


def _config():
    return skypilot_config.replace_skypilot_config_in_process(
        config_utils.Config(_CONFIG))


def _unwrap(fn):
    while hasattr(fn, '__wrapped__'):
        fn = fn.__wrapped__
    return fn


def _queue_records(jobs, **kwargs):
    with _config(), mock.patch.object(jobs_core,
                                      'queue_v2',
                                      return_value=(jobs, len(jobs), {},
                                                    len(jobs), [])):
        records, *_ = _unwrap(jobs_core.queue_v2_api)(refresh=False, **kwargs)
    return records


def _job(job_id, cloud, region, **overrides):
    job = {
        'job_id': job_id,
        'task_id': 0,
        'status': managed_job_state.ManagedJobStatus('RUNNING'),
        'cloud': cloud,
        'region': region,
    }
    job.update(overrides)
    return job


def _job_row(**overrides):
    row = {
        'job_id': 1,
        'task_id': 0,
        'task_name': 'task-1',
        'job_name': 'job-1',
        'workspace': 'default',
        'resources': '1x[CPU:1]',
        'submitted_at': 1_700_000_000.0,
        'start_at': 1_700_000_000.0,
        'end_at': None,
        'job_duration': 10,
        'recovery_count': 0,
        'status': managed_job_state.ManagedJobStatus('RUNNING'),
        'schedule_state': 'ALIVE',
        'failure_reason': None,
        'details': None,
        'pool': None,
        'cloud': 'Kubernetes',
        'region': _CONTEXT,
        'zone': None,
        'infra': f'Kubernetes ({_CONTEXT})',
        'cluster_resources': '1x(cpus=1)',
    }
    row.update(overrides)
    return row


def _job_table_cells(row):
    table = jobs_utils.format_job_table([row],
                                        show_all=True,
                                        show_user=False,
                                        return_rows=True)
    return {str(cell) for table_row in table for cell in table_row}


class TestManagedJobRecords:

    def test_records_carry_the_display_name(self):
        records = _queue_records([
            _job(1, 'Kubernetes', _CONTEXT),
            _job(2, 'Kubernetes', 'cluster-shared-1'),
        ])
        assert records[0].region_display_name == 'training-prod'
        assert records[0].region_display_name_ambiguous is False
        assert records[1].region_display_name == 'shared'
        assert records[1].region_display_name_ambiguous is True
        # The controller-built fields are left as they are.
        assert records[0].region == _CONTEXT

    def test_only_kubernetes_contexts_with_a_display_name(self):
        records = _queue_records([
            _job(1, 'Kubernetes', 'cluster-plain'),
            # Not a Kubernetes context, whatever its name.
            _job(2, 'AWS', _CONTEXT),
            # A job that has not launched has no infra.
            _job(3, '-', '-'),
            _job(4, None, None),
        ])
        for record in records:
            assert record.region_display_name is None
            # Left unset, so that it stays out of the payload.
            assert 'region_display_name' not in record.model_fields_set
            assert 'region_display_name_ambiguous' not in (
                record.model_fields_set)
        payload = encoders.encode_jobs_queue_v2(
            (records, len(records), {}, len(records), []))
        for job in payload['jobs']:
            assert 'region_display_name' not in job

    def test_fields_filter_keeps_the_display_name(self):
        # `sky jobs queue -v` asks for the infra fields; the display name
        # goes with the region.
        records = _queue_records(
            [_job(1, 'Kubernetes', _CONTEXT, job_name='j', resources='r')],
            fields=['job_id', 'cloud', 'region'])
        assert records[0].region_display_name == 'training-prod'
        payload = encoders.encode_jobs_queue_v2((records, 1, {}, 1, []))
        assert payload['jobs'][0]['region_display_name'] == 'training-prod'
        assert payload['jobs'][0]['region_display_name_ambiguous'] is False
        # Without the region, there is nothing to name.
        records = _queue_records([_job(1, 'Kubernetes', _CONTEXT)],
                                 fields=['job_id', 'job_name'])
        assert records[0].region_display_name is None

    def test_old_client_ignores_the_new_fields(self):
        # A client whose record model does not know the fields drops them.
        class OldRecord(responses.ResponseBaseModel):
            job_id: int
            region: str

        record = OldRecord(job_id=1,
                           region=_CONTEXT,
                           region_display_name='training-prod',
                           region_display_name_ambiguous=False)
        assert record.model_dump() == {'job_id': 1, 'region': _CONTEXT}


class TestJobTable:

    def test_infra_shows_the_display_name(self):
        cells = _job_table_cells(
            _job_row(region_display_name='training-prod',
                     region_display_name_ambiguous=False))
        assert 'Kubernetes (training-prod)' in cells
        assert f'Kubernetes ({_CONTEXT})' not in cells

    def test_shared_display_name_is_shown_with_the_context(self):
        cells = _job_table_cells(
            _job_row(region_display_name='shared',
                     region_display_name_ambiguous=True))
        assert f'Kubernetes (shared, {_CONTEXT})' in cells

    def test_record_objects(self):
        record = responses.ManagedJobRecord(
            **_job_row(region_display_name='training-prod', metadata={}))
        assert 'Kubernetes (training-prod)' in _job_table_cells(record)

    def test_old_server_keeps_the_controller_infra(self):
        # No display name in the record: the infra is what the controller
        # built, which is also what an older server sends.
        cells = _job_table_cells(_job_row())
        assert f'Kubernetes ({_CONTEXT})' in cells
        cells = _job_table_cells(
            _job_row(region_display_name=None,
                     region_display_name_ambiguous=None))
        assert f'Kubernetes ({_CONTEXT})' in cells

    def test_job_without_infra(self):
        cells = _job_table_cells(
            _job_row(cloud='-',
                     region='-',
                     zone='-',
                     infra='-',
                     region_display_name='training-prod'))
        assert not any('training-prod' in cell for cell in cells)


def _replica(**overrides):
    replica = {
        'service_name': 'svc',
        'replica_id': 1,
        'version': 1,
        'endpoint': 'http://1.2.3.4:8080',
        'launched_at': 0,
        'status': serve_state.ReplicaStatus.READY,
        'used_by': None,
        'handle': None,
        'cloud': 'Kubernetes',
        'region': _CONTEXT,
        'infra': f'Kubernetes ({_CONTEXT})',
        'resources_str': '1x(cpus=1)',
        'resources_str_full': '1x(cpus=1)',
    }
    replica.update(overrides)
    return replica


def _handle(cloud, region):
    handle = mock.Mock()
    handle.launched_resources.cloud = cloud
    handle.launched_resources.region = region
    return handle


class TestServeReplicaRecords:

    def _decorate(self, replicas):
        records = [{'name': 'svc', 'replica_info': replicas}]
        with _config():
            serve_impl._add_region_display_names(records)
        return replicas

    def test_replicas_carry_the_display_name(self):
        named, shared = self._decorate([
            _replica(),
            _replica(region='cluster-shared-2'),
        ])
        assert named['region_display_name'] == 'training-prod'
        assert named['region_display_name_ambiguous'] is False
        assert shared['region_display_name'] == 'shared'
        assert shared['region_display_name_ambiguous'] is True
        assert named['region'] == _CONTEXT
        assert named['infra'] == f'Kubernetes ({_CONTEXT})'

    def test_only_kubernetes_contexts_with_a_display_name(self):
        replicas = self._decorate([
            _replica(region='cluster-plain'),
            _replica(cloud='AWS'),
            # A replica that has not launched has no cloud and no handle.
            _replica(cloud=None, region=None),
            {
                'replica_id': 2
            },
        ])
        for replica in replicas:
            assert 'region_display_name' not in replica
            assert 'region_display_name_ambiguous' not in replica

    def test_falls_back_to_the_handle(self):
        # An older controller sends the handle without the cloud and region.
        replica = _replica(handle=_handle('Kubernetes', _CONTEXT))
        del replica['cloud'], replica['region']
        self._decorate([replica])
        assert replica['region_display_name'] == 'training-prod'

    def test_no_replicas(self):
        records = [{'name': 'svc', 'replica_info': []}, {'name': 'svc2'}]
        with _config():
            serve_impl._add_region_display_names(records)
        assert records == [{
            'name': 'svc',
            'replica_info': []
        }, {
            'name': 'svc2'
        }]


class TestReplicaTable:

    def _render(self, replica, pool=False):
        return serve_utils._format_replica_table([replica],
                                                 show_all=False,
                                                 pool=pool)

    def test_infra_shows_the_display_name(self):
        for pool in (False, True):
            rendered = self._render(_replica(
                region_display_name='training-prod',
                region_display_name_ambiguous=False),
                                    pool=pool)
            assert 'Kubernetes (training-prod)' in rendered
            assert _CONTEXT not in rendered

    def test_shared_display_name_is_shown_with_the_context(self):
        rendered = self._render(
            _replica(region_display_name='shared',
                     region_display_name_ambiguous=True))
        assert f'Kubernetes (shared, {_CONTEXT})' in rendered

    def test_old_server_keeps_the_controller_infra(self):
        rendered = self._render(_replica())
        assert f'Kubernetes ({_CONTEXT})' in rendered

    def test_falls_back_to_the_handle(self):
        replica = _replica(handle=_handle('Kubernetes', _CONTEXT),
                           region_display_name='training-prod')
        del replica['cloud'], replica['region']
        assert 'Kubernetes (training-prod)' in self._render(replica)

    def test_keeps_the_infra_without_a_region(self):
        replica = _replica(region_display_name='training-prod')
        del replica['cloud'], replica['region']
        assert f'Kubernetes ({_CONTEXT})' in self._render(replica)
