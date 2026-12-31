"""Unit tests for the jobs server queue."""
import asyncio
import time
from typing import Any, Dict, List, Optional
from unittest import mock

import fastapi
import pytest

from sky import exceptions
from sky.jobs import constants as managed_job_constants
from sky.jobs import state as managed_job_state
from sky.jobs import utils as jobs_utils
# Target under test
from sky.jobs.server import core as jobs_core
from sky.jobs.server import server as jobs_server
from sky.server.requests import payloads
from sky.skylet import constants as skylet_constants
from sky.workspaces import constants as workspace_constants


def _unwrap(fn):
    while hasattr(fn, '__wrapped__'):
        fn = fn.__wrapped__
    return fn


def test_v1_queue_handler_defaults_to_lightweight_fields():
    """The deprecated v1 queue path (core.queue) must narrow fields so old
    clients hitting /jobs/queue don't trigger a full-payload pull."""
    raw_queue = _unwrap(jobs_core.queue)
    with mock.patch.object(jobs_core,
                           'queue_v2',
                           return_value=([], 0, {}, 0, [])) as mock_queue_v2:
        raw_queue(refresh=False,
                  skip_finished=False,
                  all_users=False,
                  job_ids=None)
    _, kwargs = mock_queue_v2.call_args
    assert kwargs['fields'] == list(
        managed_job_constants.DEFAULT_MANAGED_JOB_FIELDS)


def _make_job(job_id: int,
              user_name: Optional[str] = 'alice',
              workspace: Optional[str] = 'ws',
              job_name: Optional[str] = 'train',
              pool: Optional[str] = 'default',
              status_obj: Any = None) -> Dict[str, Any]:
    status = status_obj
    if status is None:

        class DummyStatus:

            def is_terminal(self):
                return False

            @property
            def value(self):
                return 'PENDING'

        status = DummyStatus()
    return {
        'job_id': job_id,
        'user_name': user_name,
        'workspace': workspace,
        'job_name': job_name,
        'pool': pool,
        'status': status,
    }


class TestFilterJobs:

    def test_filter_jobs_no_filters_returns_all_and_total(self):
        jobs = [_make_job(i) for i in range(5)]
        filtered, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, None, None, None, None)
        assert total == 5
        assert len(filtered) == 5
        assert [j['job_id'] for j in filtered] == list(range(0, 5))
        assert status_counts == {'PENDING': 5}

    def test_filter_jobs_match_filters(self):
        jobs = [
            _make_job(1, workspace='ws-a', job_name='aa', pool='p1'),
            _make_job(2, workspace='ws-b', job_name='ab', pool='p2'),
            _make_job(3, workspace='ws-b', job_name='ba', pool='p2'),
        ]

        # workspace match
        filtered, total, status_counts = jobs_utils.filter_jobs(
            jobs, '-b', None, None, None, None)
        assert total == 2
        assert [j['job_id'] for j in filtered] == [2, 3]
        assert status_counts == {'PENDING': 2}

        # job name match
        filtered, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, 'a', None, None, None)
        assert total == 3
        assert [j['job_id'] for j in filtered] == [1, 2, 3]
        assert status_counts == {'PENDING': 3}

        # pool match
        filtered, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, None, '2', None, None)
        assert total == 2
        assert [j['job_id'] for j in filtered] == [2, 3]
        assert status_counts == {'PENDING': 2}

    def test_filter_jobs_pagination(self):
        jobs = [_make_job(i) for i in range(1, 26)]
        # page 1, limit 10
        page1, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, None, None, 1, 10)
        assert total == 25
        assert [j['job_id'] for j in page1] == list(range(1, 11))
        assert status_counts == {'PENDING': 25}

        # page 3, limit 10
        page3, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, None, None, 3, 10)
        assert total == 25
        # Remaining 5 items
        assert [j['job_id'] for j in page3] == list(range(21, 26))
        assert status_counts == {'PENDING': 25}

        # invalid page/limit combinations in helper should raise assertion
        with pytest.raises(AssertionError):
            jobs_utils.filter_jobs(jobs, None, None, None, 1, None)

    def test_filter_jobs_missing_keys_and_empty_values(self):
        jobs = [
            {},  # completely empty
            {
                'job_id': 1,
            },  # empty user_name
            {
                'job_id': 2,
            },  # minimal user case
            {
                'job_id': 3,
                'workspace': ''
            },  # empty workspace
            {
                'job_id': 4,
                'job_name': 'train'
            },
            {
                'job_id': 5,
                'pool': None
            },
        ]
        # Add status to jobs that don't have it
        for job in jobs:
            if 'status' not in job:
                job['status'] = type('S', (), {
                    'is_terminal': lambda self: False,
                    'value': 'PENDING'
                })()

        # With workspace match
        filtered, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, 'ws', None, None, None)
        assert total == 0
        assert status_counts == {}

        # With pool match
        filtered, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, None, 'p2', None, None)
        assert total == 0
        assert status_counts == {}

        # With job name match
        filtered, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, 'tr', None, None, None)
        assert total == 1
        assert [j['job_id'] for j in filtered] == [4]
        assert status_counts == {'PENDING': 1}

    def test_filter_jobs_non_string_values(self):
        jobs = [
            {
                'job_id': 1,
                'pool': 1234,
                'workspace': 'w',
                'job_name': 'j',
                'status': type('S', (), {
                    'is_terminal': lambda self: False,
                    'value': 'PENDING'
                })()
            },
            {
                'job_id': 2,
                'pool': 56,
                'workspace': 'w',
                'job_name': 'j',
                'status': type('S', (), {
                    'is_terminal': lambda self: False,
                    'value': 'PENDING'
                })()
            },
        ]
        # pool as int should be cast to str and matched by startswith
        filtered, total, status_counts = jobs_utils.filter_jobs(
            jobs, None, None, '12', None, None)
        assert total == 1
        assert [j['job_id'] for j in filtered] == [1]
        assert status_counts == {'PENDING': 1}


class TestQueue:

    def _patch_backend_and_utils(self, monkeypatch: pytest.MonkeyPatch,
                                 jobs: List[Dict[str, Any]]):
        # Create a dummy backend class and patch CloudVmRayBackend to it
        class DummyCloudVmRayBackend:  # acts as the expected base
            pass

        class DummyBackend(DummyCloudVmRayBackend):

            def run_on_head(self,
                            handle,
                            code,
                            require_outputs,
                            stream_logs,
                            separate_stderr=False):
                # Simulate a successful return and echo back the 'code' payload
                return 0, code, ''

        class DummyHandle:

            @property
            def is_grpc_enabled_with_flag(self) -> bool:
                return False

        def fake_maybe_restart_controller(refresh, stopped_message,
                                          spinner_message):
            return DummyHandle()

        def fake_get_backend_from_handle(handle):
            return DummyBackend()

        def fake_get_workspaces():
            # Allow all workspaces
            # Maintain the structure: mapping of workspace name -> anything
            workspaces = {
                j.get('workspace', skylet_constants.SKYPILOT_DEFAULT_WORKSPACE)
                for j in jobs
            }
            return {w: {} for w in workspaces}

        def fake_get_accessible_workspace_names(action):
            # Match fake_get_workspaces so queue_v2 sees the same workspace set.
            # The job listing must ask for the READ set, so that a non-member of
            # a read-only-visible workspace still sees its jobs.
            assert action == workspace_constants.WORKSPACE_ACTION_READ, action
            return set(fake_get_workspaces().keys())

        def fake_get_job_table(skip_finished,
                               accessible_workspaces,
                               job_ids,
                               workspace_match,
                               name_match,
                               pool_match,
                               infra_match,
                               page,
                               limit,
                               user_hashes,
                               statuses,
                               fields,
                               sort_by,
                               sort_order,
                               submitted_after=None,
                               submitted_before=None,
                               include_tree=False,
                               after_job_id=None,
                               include_counts=True):
            # Return a payload containing all args for the loader to consume
            return {
                'skip_finished': skip_finished,
                'accessible_workspaces': accessible_workspaces,
                'job_ids': job_ids,
                'include_tree': include_tree,
                'after_job_id': after_job_id,
                'include_counts': include_counts,
                'workspace_match': workspace_match,
                'name_match': name_match,
                'pool_match': pool_match,
                'infra_match': infra_match,
                'page': page,
                'limit': limit,
                'user_hashes': user_hashes,
                'statuses': statuses,
                'fields': fields,
                'sort_by': sort_by,
                'sort_order': sort_order,
                'submitted_after': submitted_after,
                'submitted_before': submitted_before,
            }

        def fake_load_managed_job_queue(payload):
            # Start from provided jobs
            result = list(jobs)

            # 1) Filter by accessibility
            accessible = set(payload.get('accessible_workspaces') or [])
            if accessible:
                result = [j for j in result if j.get('workspace') in accessible]

            # 2) Filter by explicit job_ids
            job_ids = payload.get('job_ids')
            if job_ids:
                result = [j for j in result if j.get('job_id') in set(job_ids)]

            # 3) Filter by user hashes if provided
            user_hashes = payload.get('user_hashes')
            if user_hashes is not None:
                result = [
                    j for j in result if j.get('user_hash') in set(user_hashes)
                ]

            # 4) Skip-finished semantics: include all tasks of jobs that have any non-terminal task
            if payload.get('skip_finished'):
                active_job_ids = set()
                by_job = {}
                for j in result:
                    by_job.setdefault(j.get('job_id'), []).append(j)
                for jid, items in by_job.items():
                    if any(not getattr(it.get('status'), 'is_terminal')()
                           for it in items):
                        active_job_ids.add(jid)
                result = [
                    j for j in result if j.get('job_id') in active_job_ids
                ]

            # 5) Apply name/workspace/pool filters and pagination using the shared helper
            workspace_match = payload.get('workspace_match')
            name_match = payload.get('name_match')
            pool_match = payload.get('pool_match')
            page = payload.get('page')
            limit = payload.get('limit')
            statuses = payload.get('statuses')

            filtered, total, status_counts = jobs_utils.filter_jobs(
                result,
                workspace_match,
                name_match,
                pool_match,
                page,
                limit,
                statuses=statuses)

            # Return as server queue() does: (jobs, total, result_type,
            # total_no_filter, status_counts, infra_options)
            total_no_filter = len(jobs)  # Original total before any filtering
            return (filtered, total, jobs_utils.ManagedJobQueueResultType.DICT,
                    total_no_filter, status_counts, [])

        # Patch symbols used by queue()
        monkeypatch.setattr(jobs_core.backends,
                            'CloudVmRayBackend',
                            DummyCloudVmRayBackend,
                            raising=True)
        monkeypatch.setattr(jobs_core, '_maybe_restart_controller',
                            fake_maybe_restart_controller)
        monkeypatch.setattr(jobs_core.backend_utils, 'get_backend_from_handle',
                            fake_get_backend_from_handle)
        monkeypatch.setattr(jobs_core.workspaces_core, 'get_workspaces',
                            fake_get_workspaces)
        monkeypatch.setattr(jobs_core.workspaces_core,
                            'get_accessible_workspace_names',
                            fake_get_accessible_workspace_names)

        # Patch codegen to return a payload and loader to compute results
        monkeypatch.setattr(jobs_core.managed_job_utils.ManagedJobCodeGen,
                            'get_job_table', fake_get_job_table)
        monkeypatch.setattr(jobs_core.managed_job_utils,
                            'load_managed_job_queue',
                            fake_load_managed_job_queue)

    def test_queue_returns_filtered_and_total(self, monkeypatch):
        jobs = [
            _make_job(1, workspace='w1', job_name='a', pool='p'),
            _make_job(2, workspace='w2', job_name='b', pool='p'),
            _make_job(3, workspace='w2', job_name='ab', pool='q'),
        ]
        # Attach user_hash for new user_match semantics: jobs 1 and 3 belong to 'hashA'
        jobs[0]['user_hash'] = 'hashA'
        jobs[1]['user_hash'] = 'hashB'
        jobs[2]['user_hash'] = 'hashA'
        self._patch_backend_and_utils(monkeypatch, jobs)

        # Patch name -> user hash resolution; 'a' should resolve to ['hashA']
        monkeypatch.setattr(jobs_core.global_user_state,
                            'get_user_by_name_match',
                            lambda pattern: [type('U', (), {'id': 'hashA'})()])

        # Filter by user match 'a', page 1, limit 10
        (filtered, total, status_counts, total_no_filter,
         _) = jobs_core.queue_v2(
             refresh=False,
             skip_finished=False,
             all_users=True,
             job_ids=None,
             user_match='a',
             workspace_match=None,
             name_match=None,
             pool_match=None,
             page=None,
             limit=10,
         )
        # queue() returns Tuple[List[Dict], int, Dict[str, int], int]
        assert total == 2
        assert [j['job_id'] for j in filtered] == [1, 3]
        assert total_no_filter == 3

    def test_queue_user_match_none(self, monkeypatch):
        jobs = [_make_job(i, workspace='ws') for i in range(1, 31)]
        self._patch_backend_and_utils(monkeypatch, jobs)

        # Patch get_user_by_name_match to return empty list
        monkeypatch.setattr(jobs_core.global_user_state,
                            'get_user_by_name_match', lambda pattern: [])

        (filtered, total, status_counts, total_no_filter,
         _) = jobs_core.queue_v2(
             refresh=False,
             skip_finished=False,
             all_users=True,
             job_ids=None,
             user_match="test",
             workspace_match=None,
             name_match=None,
             pool_match=None,
             page=None,
             limit=10,
         )
        # When user_match returns no users, should return empty list and total 0
        assert total == 0
        assert len(filtered) == 0
        assert total_no_filter == 0

    def test_queue_no_match_without_counts(self, monkeypatch):
        self._patch_backend_and_utils(monkeypatch, [_make_job(1)])
        monkeypatch.setattr(jobs_core.global_user_state,
                            'get_user_by_name_match', lambda pattern: [])
        assert jobs_core.queue_v2(refresh=False,
                                  all_users=True,
                                  user_match='nobody',
                                  include_counts=False) == ([], None, None,
                                                            None, None)
        assert jobs_core.queue_v2(refresh=False,
                                  all_users=True,
                                  workspace_match='no-such-workspace',
                                  include_counts=False) == ([], None, None,
                                                            None, None)

    def test_queue_pagination(self, monkeypatch):
        jobs = [_make_job(i, workspace='ws') for i in range(1, 31)]
        self._patch_backend_and_utils(monkeypatch, jobs)

        # Page 2, limit 10
        (filtered, total, status_counts, total_no_filter,
         _) = jobs_core.queue_v2(
             refresh=False,
             skip_finished=False,
             all_users=True,
             job_ids=None,
             user_match=None,
             workspace_match='ws',
             name_match=None,
             pool_match=None,
             page=2,
             limit=10,
         )
        assert total == 30
        assert [j['job_id'] for j in filtered] == list(range(11, 21))
        assert total_no_filter == 30

    def test_queue_page_limit_value_errors(self, monkeypatch):
        jobs = [_make_job(1)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        # page without limit
        with pytest.raises(ValueError):
            jobs_core.queue_v2(refresh=False,
                               skip_finished=False,
                               all_users=True,
                               job_ids=None,
                               user_match=None,
                               workspace_match=None,
                               name_match=None,
                               pool_match=None,
                               page=1,
                               limit=None)
        # invalid page
        with pytest.raises(ValueError):
            jobs_core.queue_v2(refresh=False,
                               skip_finished=False,
                               all_users=True,
                               job_ids=None,
                               user_match=None,
                               workspace_match=None,
                               name_match=None,
                               pool_match=None,
                               page=0,
                               limit=10)
        # invalid limit
        with pytest.raises(ValueError):
            jobs_core.queue_v2(refresh=False,
                               skip_finished=False,
                               all_users=True,
                               job_ids=None,
                               user_match=None,
                               workspace_match=None,
                               name_match=None,
                               pool_match=None,
                               page=1,
                               limit=0)

    def test_queue_all_users_filtering(self, monkeypatch):
        # Create jobs with user_hash values
        class Status:

            def is_terminal(self):
                return False

            @property
            def value(self):
                return 'PENDING'

        jobs = [
            {
                'job_id': 1,
                'user_name': 'a',
                'workspace': 'w',
                'job_name': 'j',
                'pool': 'p',
                'user_hash': 'me',
                'status': Status()
            },
            {
                'job_id': 2,
                'user_name': 'b',
                'workspace': 'w',
                'job_name': 'j',
                'pool': 'p',
                'user_hash': 'other',
                'status': Status()
            },
            {
                'job_id': 3,
                'user_name': 'c',
                'workspace': 'w',
                'job_name': 'j',
                'pool': 'p',
                'user_hash': None,
                'status': Status()
            },
        ]
        self._patch_backend_and_utils(monkeypatch, jobs)
        # Only my hash and None should pass when all_users=False
        monkeypatch.setattr(jobs_core.common_utils, 'get_user_hash',
                            lambda: 'me')
        (filtered, total, status_counts, total_no_filter,
         _) = jobs_core.queue_v2(refresh=False,
                                 skip_finished=False,
                                 all_users=False,
                                 job_ids=None,
                                 user_match=None,
                                 workspace_match=None,
                                 name_match=None,
                                 pool_match=None,
                                 page=None,
                                 limit=None)
        assert total == 2
        assert sorted([j['job_id'] for j in filtered]) == [1, 3]
        assert total_no_filter == 3

    def test_queue_workspace_filtering(self, monkeypatch):
        jobs = [
            _make_job(1, workspace='w1'),
            _make_job(2, workspace='w2'),
        ]

        # Only include workspace w1
        def fake_get_workspaces_only_w1():
            return {'w1': {}}

        self._patch_backend_and_utils(monkeypatch, jobs)
        monkeypatch.setattr(jobs_core.workspaces_core, 'get_workspaces',
                            fake_get_workspaces_only_w1)
        monkeypatch.setattr(jobs_core.workspaces_core,
                            'get_accessible_workspace_names',
                            lambda action: {'w1'})
        (filtered, total, status_counts, total_no_filter,
         _) = jobs_core.queue_v2(refresh=False,
                                 skip_finished=False,
                                 all_users=True,
                                 job_ids=None,
                                 user_match=None,
                                 workspace_match=None,
                                 name_match=None,
                                 pool_match=None,
                                 page=None,
                                 limit=None)
        assert total == 1
        assert [j['job_id'] for j in filtered] == [1]
        assert total_no_filter == 2

    def test_queue_skip_finished_includes_all_tasks_of_active_jobs(
            self, monkeypatch):

        class Running:

            def is_terminal(self):
                return False

            @property
            def value(self):
                return 'RUNNING'

        class Finished:

            def is_terminal(self):
                return True

            @property
            def value(self):
                return 'FINISHED'

        jobs = [
            {
                'job_id': 1,
                'user_name': 'a',
                'workspace': 'w',
                'job_name': 'j',
                'pool': 'p',
                'status': Running()
            },
            {
                'job_id': 1,
                'user_name': 'a',
                'workspace': 'w',
                'job_name': 'j2',
                'pool': 'p',
                'status': Finished()
            },
            {
                'job_id': 2,
                'user_name': 'b',
                'workspace': 'w',
                'job_name': 'k',
                'pool': 'p',
                'status': Finished()
            },
        ]
        self._patch_backend_and_utils(monkeypatch, jobs)
        (filtered, total, status_counts, total_no_filter,
         _) = jobs_core.queue_v2(refresh=False,
                                 skip_finished=True,
                                 all_users=True,
                                 job_ids=None,
                                 user_match=None,
                                 workspace_match=None,
                                 name_match=None,
                                 pool_match=None,
                                 page=None,
                                 limit=None)
        # Job id 1 has a running task, so both its tasks are included. Job id 2 excluded.
        assert total == 2
        assert sorted([j['job_id'] for j in filtered]) == [1, 1]
        assert total_no_filter == 3

    def test_queue_filter_by_job_ids(self, monkeypatch):
        jobs = [_make_job(1), _make_job(2), _make_job(3)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        (filtered, total, status_counts, total_no_filter,
         _) = jobs_core.queue_v2(refresh=False,
                                 skip_finished=False,
                                 all_users=True,
                                 job_ids=[2, 3],
                                 user_match=None,
                                 workspace_match=None,
                                 name_match=None,
                                 pool_match=None,
                                 page=None,
                                 limit=None)
        assert total == 2
        assert sorted([j['job_id'] for j in filtered]) == [2, 3]
        assert total_no_filter == 3

    def test_queue_include_tree_reaches_the_controller(self, monkeypatch):
        jobs = [_make_job(1), _make_job(2)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        captured = {}
        fake = jobs_core.managed_job_utils.ManagedJobCodeGen.get_job_table

        def capturing(**kwargs):
            captured.update(kwargs)
            return fake(**kwargs)

        monkeypatch.setattr(jobs_core.managed_job_utils.ManagedJobCodeGen,
                            'get_job_table', capturing)
        jobs_core.queue_v2(refresh=False, all_users=True, job_ids=[1])
        assert captured['include_tree'] is False
        jobs_core.queue_v2(refresh=False,
                           all_users=True,
                           job_ids=[1],
                           include_tree=True)
        assert captured['include_tree'] is True
        assert captured['job_ids'] == [1]

    def test_queue_surfaces_a_controller_that_refuses_include_tree(
            self, monkeypatch):
        jobs = [_make_job(1)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        marker = jobs_core.managed_job_utils.INCLUDE_TREE_UNSUPPORTED_MARKER

        class RefusingBackend:

            def run_on_head(self,
                            handle,
                            code,
                            require_outputs,
                            stream_logs,
                            separate_stderr=False):
                return 1, '', f'RuntimeError: {marker}: too old for trees\n'

        monkeypatch.setattr(jobs_core.backend_utils, 'get_backend_from_handle',
                            lambda handle: RefusingBackend())
        monkeypatch.setattr(jobs_core.backends, 'CloudVmRayBackend',
                            RefusingBackend)
        with pytest.raises(exceptions.NotSupportedError,
                           match='too old for trees'):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               job_ids=[1],
                               include_tree=True)

    def test_queue_spares_a_runner_that_predates_include_tree(
            self, monkeypatch):
        # A plugin's runner built against the previous protocol must keep
        # serving ordinary queue requests; only a tree request is refused.
        jobs = [_make_job(1), _make_job(2)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        default = jobs_core._DefaultManagedJobRunner()  # pylint: disable=protected-access
        seen = {}

        class OldRunner:

            def fetch_managed_job_table(self, *, handle, backend, skip_finished,
                                        accessible_workspaces, job_ids,
                                        workspace_match, name_match, pool_match,
                                        infra_match, page, limit, user_hashes,
                                        statuses, fields, sort_by, sort_order,
                                        submitted_after, submitted_before):
                seen['job_ids'] = job_ids
                return default.fetch_managed_job_table(
                    handle=handle,
                    backend=backend,
                    skip_finished=skip_finished,
                    accessible_workspaces=accessible_workspaces,
                    job_ids=job_ids,
                    include_tree=False,
                    workspace_match=workspace_match,
                    name_match=name_match,
                    pool_match=pool_match,
                    infra_match=infra_match,
                    page=page,
                    limit=limit,
                    user_hashes=user_hashes,
                    statuses=statuses,
                    fields=fields,
                    sort_by=sort_by,
                    sort_order=sort_order,
                    submitted_after=submitted_after,
                    submitted_before=submitted_before)

        monkeypatch.setattr(jobs_core.managed_job_runner, 'current',
                            lambda: OldRunner())
        filtered, total, _, _, _ = jobs_core.queue_v2(refresh=False,
                                                      all_users=True,
                                                      job_ids=[2])
        assert seen['job_ids'] == [2]
        assert total == 1 and [j['job_id'] for j in filtered] == [2]
        with pytest.raises(exceptions.NotSupportedError):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               job_ids=[2],
                               include_tree=True)

    def test_queue_passes_include_tree_to_a_kwargs_runner(self, monkeypatch):
        jobs = [_make_job(1)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        default = jobs_core._DefaultManagedJobRunner()  # pylint: disable=protected-access
        seen = {}

        class ForwardingRunner:

            def fetch_managed_job_table(self, **kwargs):
                seen.update(kwargs)
                return default.fetch_managed_job_table(**kwargs)

        monkeypatch.setattr(jobs_core.managed_job_runner, 'current',
                            lambda: ForwardingRunner())
        jobs_core.queue_v2(refresh=False,
                           all_users=True,
                           job_ids=[1],
                           include_tree=True)
        assert seen['include_tree'] is True

    def test_queue_refuses_include_tree_without_ids_or_with_extras(
            self, monkeypatch):
        jobs = [_make_job(1)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        with pytest.raises(ValueError, match='requires job_ids'):
            jobs_core.queue_v2(refresh=False, all_users=True, include_tree=True)
        with pytest.raises(ValueError, match='pagination'):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               job_ids=[1],
                               include_tree=True,
                               page=1,
                               limit=5)
        with pytest.raises(ValueError, match='skip_finished, statuses'):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               job_ids=[1],
                               include_tree=True,
                               skip_finished=True,
                               statuses=['RUNNING'])
        # Visibility is not a filter: all_users=False is allowed.
        jobs_core.queue_v2(refresh=False, job_ids=[1], include_tree=True)

    def test_queue_cursor_reaches_the_controller(self, monkeypatch):
        jobs = [_make_job(1), _make_job(2)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        captured = {}
        fake = jobs_core.managed_job_utils.ManagedJobCodeGen.get_job_table

        def capturing(**kwargs):
            captured.update(kwargs)
            return fake(**kwargs)

        monkeypatch.setattr(jobs_core.managed_job_utils.ManagedJobCodeGen,
                            'get_job_table', capturing)
        jobs_core.queue_v2(refresh=False, all_users=True, limit=5)
        assert captured['after_job_id'] is None
        jobs_core.queue_v2(refresh=False,
                           all_users=True,
                           limit=5,
                           after_job_id=2)
        assert captured['after_job_id'] == 2
        assert captured['page'] == 1 and captured['limit'] == 5

    def test_queue_include_counts_reaches_the_controller(self, monkeypatch):
        self._patch_backend_and_utils(monkeypatch, [_make_job(1)])
        captured = {}
        fake = jobs_core.managed_job_utils.ManagedJobCodeGen.get_job_table

        def capturing(**kwargs):
            captured.update(kwargs)
            return fake(**kwargs)

        monkeypatch.setattr(jobs_core.managed_job_utils.ManagedJobCodeGen,
                            'get_job_table', capturing)
        jobs_core.queue_v2(refresh=False, all_users=True)
        assert captured['include_counts'] is True
        jobs_core.queue_v2(refresh=False, all_users=True, include_counts=False)
        assert captured['include_counts'] is False

    def test_queue_drops_the_counts_a_grpc_controller_did_not_compute(
            self, monkeypatch):
        self._patch_backend_and_utils(monkeypatch, [_make_job(1)])

        class GrpcHandle:
            is_grpc_enabled_with_flag = True

            def get_grpc_channel(self):
                return None

        monkeypatch.setattr(jobs_core, '_maybe_restart_controller',
                            lambda *args, **kwargs: GrpcHandle())
        response = jobs_core.managed_jobsv1_pb2.GetJobTableResponse(
            total=0, total_no_filter=0)
        monkeypatch.setattr(jobs_core.backend_utils,
                            'invoke_skylet_with_retries', lambda fn: response)
        assert jobs_core.queue_v2(refresh=False,
                                  all_users=True,
                                  include_counts=False) == ([], None, None,
                                                            None, None)
        assert jobs_core.queue_v2(refresh=False,
                                  all_users=True) == ([], 0, {}, 0, [])

    def test_queue_refuses_a_cursor_it_cannot_apply(self, monkeypatch):
        self._patch_backend_and_utils(monkeypatch, [_make_job(1)])
        with pytest.raises(ValueError, match='requires limit'):
            jobs_core.queue_v2(refresh=False, all_users=True, after_job_id=2)
        with pytest.raises(ValueError, match='cannot be combined with page'):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               page=2,
                               limit=5,
                               after_job_id=2)
        with pytest.raises(ValueError, match='requires sorting by job id'):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               limit=5,
                               sort_by='name',
                               after_job_id=2)

    def test_queue_surfaces_a_controller_that_refuses_the_cursor(
            self, monkeypatch):
        self._patch_backend_and_utils(monkeypatch, [_make_job(1)])
        marker = jobs_core.managed_job_utils.QUEUE_CURSOR_UNSUPPORTED_MARKER

        class RefusingBackend:

            def run_on_head(self,
                            handle,
                            code,
                            require_outputs,
                            stream_logs,
                            separate_stderr=False):
                return 1, '', f'RuntimeError: {marker}: too old to page\n'

        monkeypatch.setattr(jobs_core.backend_utils, 'get_backend_from_handle',
                            lambda handle: RefusingBackend())
        monkeypatch.setattr(jobs_core.backends, 'CloudVmRayBackend',
                            RefusingBackend)
        with pytest.raises(exceptions.QueueCursorNotSupportedError,
                           match='too old to page'):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               limit=5,
                               after_job_id=2)

    def test_queue_refuses_a_cursor_the_grpc_controller_ignored(
            self, monkeypatch):
        self._patch_backend_and_utils(monkeypatch, [_make_job(1)])

        class GrpcHandle:
            is_grpc_enabled_with_flag = True

            def get_grpc_channel(self):
                return None

        monkeypatch.setattr(jobs_core, '_maybe_restart_controller',
                            lambda *args, **kwargs: GrpcHandle())
        response = jobs_core.managed_jobsv1_pb2.GetJobTableResponse(
            total=0, total_no_filter=0)
        monkeypatch.setattr(jobs_core.backend_utils,
                            'invoke_skylet_with_retries', lambda fn: response)
        with pytest.raises(exceptions.QueueCursorNotSupportedError):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               limit=5,
                               after_job_id=2)
        response.after_job_id_applied = True
        jobs, total, _, _, _ = jobs_core.queue_v2(refresh=False,
                                                  all_users=True,
                                                  limit=5,
                                                  after_job_id=2)
        assert jobs == [] and total == 0

    def test_queue_spares_a_runner_that_predates_the_cursor(self, monkeypatch):
        # Only a request with a cursor is refused.
        jobs = [_make_job(1), _make_job(2)]
        self._patch_backend_and_utils(monkeypatch, jobs)
        default = jobs_core._DefaultManagedJobRunner()  # pylint: disable=protected-access
        seen = {}

        class OldRunner:

            def fetch_managed_job_table(self, *, handle, backend, skip_finished,
                                        accessible_workspaces, job_ids,
                                        include_tree, workspace_match,
                                        name_match, pool_match, infra_match,
                                        page, limit, user_hashes, statuses,
                                        fields, sort_by, sort_order,
                                        submitted_after, submitted_before):
                seen['limit'] = limit
                return default.fetch_managed_job_table(
                    handle=handle,
                    backend=backend,
                    skip_finished=skip_finished,
                    accessible_workspaces=accessible_workspaces,
                    job_ids=job_ids,
                    include_tree=include_tree,
                    workspace_match=workspace_match,
                    name_match=name_match,
                    pool_match=pool_match,
                    infra_match=infra_match,
                    page=page,
                    limit=limit,
                    user_hashes=user_hashes,
                    statuses=statuses,
                    fields=fields,
                    sort_by=sort_by,
                    sort_order=sort_order,
                    submitted_after=submitted_after,
                    submitted_before=submitted_before)

        monkeypatch.setattr(jobs_core.managed_job_runner, 'current',
                            lambda: OldRunner())
        _, total, _, _, _ = jobs_core.queue_v2(refresh=False,
                                               all_users=True,
                                               limit=5)
        assert seen['limit'] == 5 and total == 2
        # It computes the counts whatever was asked.
        _, total, _, _, _ = jobs_core.queue_v2(refresh=False,
                                               all_users=True,
                                               include_counts=False)
        assert total == 2
        with pytest.raises(exceptions.QueueCursorNotSupportedError):
            jobs_core.queue_v2(refresh=False,
                               all_users=True,
                               limit=5,
                               after_job_id=2)


class TestGetManagedJobQueueIncludeTree:
    """`get_managed_job_queue` turns `include_tree` into resolved tree roots
    once, and refuses the combinations whose meaning is undecided."""

    def _patch(self, monkeypatch, roots):
        seen = {}

        def fake_roots(job_ids):
            seen['resolved'] = seen.get('resolved', 0) + 1
            seen['job_ids'] = list(job_ids)
            return roots

        def fake_infra(**kw):
            seen['infra'] = kw
            return []

        def fake_status(**kw):
            seen['status'] = kw
            return {}

        def fake_jobs(**kw):
            seen['jobs'] = kw
            return [], 0 if kw.get('count_total', True) else None

        st = jobs_utils.managed_job_state
        monkeypatch.setattr(st, 'get_tree_root_ids', fake_roots)
        monkeypatch.setattr(st, 'get_infra_options_with_filters', fake_infra)
        monkeypatch.setattr(st, 'get_status_count_with_filters', fake_status)
        monkeypatch.setattr(st, 'get_managed_jobs_with_filters', fake_jobs)
        monkeypatch.setattr(st, 'get_managed_jobs_total', lambda: 0)
        return seen

    def test_resolves_roots_once_and_passes_them_to_all_three(
            self, monkeypatch):
        seen = self._patch(monkeypatch, roots=[3])
        jobs_utils.get_managed_job_queue(job_ids=[5, 4], include_tree=True)
        assert seen['resolved'] == 1
        assert seen['job_ids'] == [5, 4]
        for key in ('infra', 'status', 'jobs'):
            assert seen[key]['tree_root_ids'] == [3], key
            assert seen[key]['job_ids'] is None, key

    def test_without_include_tree_passes_ids_through(self, monkeypatch):
        seen = self._patch(monkeypatch, roots=[3])
        jobs_utils.get_managed_job_queue(job_ids=[5])
        assert 'resolved' not in seen
        for key in ('infra', 'status', 'jobs'):
            assert seen[key]['job_ids'] == [5], key
            assert seen[key]['tree_root_ids'] is None, key

    def test_refuses_include_tree_without_ids_or_with_extras(self, monkeypatch):
        self._patch(monkeypatch, roots=[3])
        with pytest.raises(ValueError, match='requires job_ids'):
            jobs_utils.get_managed_job_queue(include_tree=True)
        with pytest.raises(ValueError, match='pagination'):
            jobs_utils.get_managed_job_queue(job_ids=[5],
                                             include_tree=True,
                                             page=1,
                                             limit=1)
        with pytest.raises(ValueError, match='name_match, statuses'):
            jobs_utils.get_managed_job_queue(job_ids=[5],
                                             include_tree=True,
                                             name_match='x',
                                             statuses=['PENDING'])
        with pytest.raises(ValueError, match='skip_finished'):
            jobs_utils.get_managed_job_queue(job_ids=[5],
                                             include_tree=True,
                                             skip_finished=True)


class TestGetManagedJobQueueCursor:

    def test_passes_the_cursor_on_the_first_page(self, monkeypatch):
        seen = TestGetManagedJobQueueIncludeTree()._patch(monkeypatch, roots=[])
        jobs_utils.get_managed_job_queue(limit=5, after_job_id=9)
        assert seen['jobs']['after_job_id'] == 9
        assert seen['jobs']['page'] == 1 and seen['jobs']['limit'] == 5

    def test_refuses_a_cursor_without_limit(self, monkeypatch):
        TestGetManagedJobQueueIncludeTree()._patch(monkeypatch, roots=[])
        with pytest.raises(ValueError, match='requires limit'):
            jobs_utils.get_managed_job_queue(after_job_id=9)


class TestGetManagedJobQueueCounts:

    def test_skips_every_count_without_include_counts(self, monkeypatch):
        seen = TestGetManagedJobQueueIncludeTree()._patch(monkeypatch, roots=[])

        def no_total():
            raise AssertionError('counted every job')

        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_total', no_total)
        result = jobs_utils.get_managed_job_queue(limit=5, include_counts=False)
        assert 'infra' not in seen and 'status' not in seen
        assert seen['jobs']['count_total'] is False
        assert [
            result[k] for k in ('total', 'total_no_filter', 'status_counts',
                                'infra_options')
        ] == [None, None, None, None]

    def test_counts_by_default(self, monkeypatch):
        seen = TestGetManagedJobQueueIncludeTree()._patch(monkeypatch, roots=[])
        result = jobs_utils.get_managed_job_queue(limit=5)
        assert 'infra' in seen and 'status' in seen
        assert seen['jobs']['count_total'] is True
        assert result['total'] == 0 and result['status_counts'] == {}


def test_queue_v2_body_carries_include_counts():
    # An old client that never sends the field gets the counts.
    body = payloads.JobsQueueV2Body(refresh=False)
    assert body.to_kwargs()['include_counts'] is True
    body = payloads.JobsQueueV2Body(refresh=False, include_counts=False)
    assert body.to_kwargs()['include_counts'] is False


def test_queue_v2_body_carries_include_tree():
    # The HTTP handler hands the body to queue_v2_api as kwargs, so the field
    # has to round-trip; an old client that never sends it gets False.
    body = payloads.JobsQueueV2Body(refresh=False, job_ids=[1])
    assert body.to_kwargs()['include_tree'] is False
    body = payloads.JobsQueueV2Body(refresh=False,
                                    job_ids=[1],
                                    include_tree=True)
    assert body.to_kwargs()['include_tree'] is True


class TestDumpManagedJobQueue:

    def _make_test_job(self, job_id: int, **kwargs) -> Dict[str, Any]:
        """Create a test job with default values."""
        defaults = {
            'job_id': job_id,
            'task_name': f'task_{job_id}',
            'job_name': f'job_{job_id}',
            'workspace': 'default',
            'pool': 'default',
            'status': managed_job_state.ManagedJobStatus.PENDING,
            'schedule_state': managed_job_state.ManagedJobScheduleState.WAITING,
            'priority': 1,
            'user_hash': 'user1',
            'last_recovered_at': time.time(),
            'job_duration': 0,
            'end_at': None,
            'failure_reason': None,
            'created_at': None,
        }
        defaults.update(kwargs)
        return defaults

    def _patch_dependencies(self, monkeypatch: pytest.MonkeyPatch,
                            jobs: List[Dict[str, Any]]):
        """Patch dependencies for dump_managed_job_queue."""

        def fake_get_managed_jobs_total():
            return len(jobs)

        def _apply_pre_filters(base_jobs: List[Dict[str, Any]],
                               accessible_workspaces, job_ids, user_hashes,
                               skip_finished):
            result = list(base_jobs)
            if accessible_workspaces is not None:
                accessible = set(accessible_workspaces)
                result = [j for j in result if j.get('workspace') in accessible]
            if job_ids is not None:
                job_id_set = set(job_ids)
                result = [j for j in result if j.get('job_id') in job_id_set]
            if user_hashes is not None:
                user_hash_set = set(user_hashes)
                result = [
                    j for j in result if j.get('user_hash') in user_hash_set
                ]
            if skip_finished:
                result = [j for j in result if not j['status'].is_terminal()]
            return result

        def fake_get_managed_jobs_with_filters(fields,
                                               job_ids,
                                               accessible_workspaces,
                                               workspace_match,
                                               name_match,
                                               pool_match,
                                               user_hashes,
                                               statuses,
                                               skip_finished,
                                               infra_match,
                                               page,
                                               limit,
                                               tree_root_ids=None,
                                               after_job_id=None,
                                               sort_by=None,
                                               sort_order=None,
                                               submitted_after=None,
                                               submitted_before=None,
                                               status_expr=None,
                                               count_total=True):
            # Apply pre-filters aligned with utils.get_managed_job_queue
            prefiltered = _apply_pre_filters(jobs, accessible_workspaces,
                                             job_ids, user_hashes,
                                             skip_finished)

            # Apply name/workspace/pool/statuses + pagination via shared helper
            filtered, total, _ = jobs_utils.filter_jobs(prefiltered,
                                                        workspace_match,
                                                        name_match,
                                                        pool_match,
                                                        page,
                                                        limit,
                                                        statuses=statuses)
            return filtered, total

        def fake_get_status_count_with_filters(fields,
                                               job_ids,
                                               accessible_workspaces,
                                               workspace_match,
                                               name_match,
                                               pool_match,
                                               user_hashes,
                                               skip_finished,
                                               tree_root_ids=None,
                                               infra_match=None,
                                               submitted_after=None,
                                               submitted_before=None,
                                               status_expr=None):
            # Compute status counts after applying non-paginated filters
            prefiltered = _apply_pre_filters(jobs, accessible_workspaces,
                                             job_ids, user_hashes,
                                             skip_finished)
            _, _, status_counts = jobs_utils.filter_jobs(prefiltered,
                                                         workspace_match,
                                                         name_match,
                                                         pool_match,
                                                         page=None,
                                                         limit=None)
            return status_counts

        def fake_get_managed_jobs_highest_priority(
                max_launching_jobs_per_user=None):
            del max_launching_jobs_per_user
            if not jobs:
                return skylet_constants.MIN_PRIORITY
            return max(
                j.get('priority', skylet_constants.MIN_PRIORITY) for j in jobs)

        def fake_get_pool_from_job_id(job_id):
            return None

        def fake_get_pool_submit_info(job_id):
            return f'cluster-{job_id}', {}

        def fake_generate_managed_job_cluster_name(task_name, job_id):
            return f'cluster-{job_id}'

        def fake_get_handle_from_cluster_name(cluster_name):
            return None

        # Patch the dependencies
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_total',
                            fake_get_managed_jobs_total)
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_with_filters',
                            fake_get_managed_jobs_with_filters)
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_status_count_with_filters',
                            fake_get_status_count_with_filters)
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_managed_jobs_highest_priority',
                            fake_get_managed_jobs_highest_priority)
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_pool_from_job_id', fake_get_pool_from_job_id)
        monkeypatch.setattr(jobs_utils.managed_job_state,
                            'get_pool_submit_info', fake_get_pool_submit_info)
        monkeypatch.setattr(jobs_utils, 'generate_managed_job_cluster_name',
                            fake_generate_managed_job_cluster_name)
        monkeypatch.setattr(jobs_utils.global_user_state,
                            'get_handle_from_cluster_name',
                            fake_get_handle_from_cluster_name)

    def test_dump_managed_job_queue_basic(self, monkeypatch):
        """Test basic functionality without filters."""
        jobs = [
            self._make_test_job(1),
            self._make_test_job(2),
            self._make_test_job(3),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue()
        decoded = jobs_utils.message_utils.decode_payload(result)

        assert decoded['total'] == 3
        assert len(decoded['jobs']) == 3
        assert [j['job_id'] for j in decoded['jobs']] == [1, 2, 3]

    def test_dump_managed_job_queue_with_filters(self, monkeypatch):
        """Test filtering by workspace, name, and pool."""
        jobs = [
            self._make_test_job(1,
                                workspace='ws1',
                                job_name='job_a',
                                pool='pool1'),
            self._make_test_job(2,
                                workspace='ws2',
                                job_name='job_b',
                                pool='pool1'),
            self._make_test_job(3,
                                workspace='ws1',
                                job_name='job_c',
                                pool='pool2'),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue(workspace_match='ws1',
                                                   name_match='job_a',
                                                   pool_match='pool1')
        decoded = jobs_utils.message_utils.decode_payload(result)

        assert decoded['total'] == 1
        assert len(decoded['jobs']) == 1
        assert decoded['jobs'][0]['job_id'] == 1

    def test_dump_managed_job_queue_with_pagination(self, monkeypatch):
        """Test pagination functionality."""
        jobs = [self._make_test_job(i) for i in range(1, 11)]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue(page=2, limit=3)
        decoded = jobs_utils.message_utils.decode_payload(result)

        assert decoded['total'] == 10
        assert len(decoded['jobs']) == 3
        assert [j['job_id'] for j in decoded['jobs']] == [4, 5, 6]

    def test_dump_managed_job_queue_with_user_hashes(self, monkeypatch):
        """Test filtering by user hashes."""
        jobs = [
            self._make_test_job(1, user_hash='user1'),
            self._make_test_job(2, user_hash='user2'),
            self._make_test_job(3, user_hash='user1'),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue(user_hashes=['user1'])
        decoded = jobs_utils.message_utils.decode_payload(result)

        assert decoded['total'] == 2
        assert len(decoded['jobs']) == 2
        assert [j['job_id'] for j in decoded['jobs']] == [1, 3]

    def test_dump_managed_job_queue_with_accessible_workspaces(
            self, monkeypatch):
        """Test filtering by accessible workspaces."""
        jobs = [
            self._make_test_job(1, workspace='ws1'),
            self._make_test_job(2, workspace='ws2'),
            self._make_test_job(3, workspace='ws1'),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue(
            accessible_workspaces=['ws1'])
        decoded = jobs_utils.message_utils.decode_payload(result)

        assert decoded['total'] == 2
        assert len(decoded['jobs']) == 2
        assert [j['job_id'] for j in decoded['jobs']] == [1, 3]

    def test_dump_managed_job_queue_with_job_ids(self, monkeypatch):
        """Test filtering by specific job IDs."""
        jobs = [self._make_test_job(i) for i in range(1, 6)]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue(job_ids=[2, 4])
        decoded = jobs_utils.message_utils.decode_payload(result)

        assert decoded['total'] == 2
        assert len(decoded['jobs']) == 2
        assert [j['job_id'] for j in decoded['jobs']] == [2, 4]

    def test_dump_managed_job_queue_skip_finished(self, monkeypatch):
        """Test skip_finished functionality."""
        jobs = [
            self._make_test_job(
                1, status=managed_job_state.ManagedJobStatus.RUNNING),
            self._make_test_job(
                2, status=managed_job_state.ManagedJobStatus.SUCCEEDED),
            self._make_test_job(
                3, status=managed_job_state.ManagedJobStatus.FAILED),
            self._make_test_job(
                4, status=managed_job_state.ManagedJobStatus.PENDING),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue(skip_finished=True)
        decoded = jobs_utils.message_utils.decode_payload(result)

        # Should only include non-terminal statuses (RUNNING, PENDING)
        assert decoded['total'] == 2
        assert len(decoded['jobs']) == 2
        job_ids = [j['job_id'] for j in decoded['jobs']]
        assert 1 in job_ids
        assert 4 in job_ids

    def test_dump_managed_job_queue_priority_blocking(self, monkeypatch):
        """Test priority blocking logic."""
        jobs = [
            self._make_test_job(1,
                                priority=10,
                                schedule_state=managed_job_state.
                                ManagedJobScheduleState.LAUNCHING),
            self._make_test_job(2,
                                priority=5,
                                schedule_state=managed_job_state.
                                ManagedJobScheduleState.WAITING),
            self._make_test_job(3,
                                priority=1,
                                schedule_state=managed_job_state.
                                ManagedJobScheduleState.WAITING),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue()
        decoded = jobs_utils.message_utils.decode_payload(result)

        # Job 3 should have details about waiting for higher priority jobs
        job3 = next(j for j in decoded['jobs'] if j['job_id'] == 3)
        assert 'Waiting for higher priority jobs to launch' in job3['details']

    def test_dump_managed_job_queue_job_duration_calculation(self, monkeypatch):
        """Test job duration calculation."""
        current_time = time.time()
        jobs = [
            self._make_test_job(1,
                                last_recovered_at=current_time,
                                job_duration=60,
                                end_at=current_time + 120),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue()
        decoded = jobs_utils.message_utils.decode_payload(result)

        job = decoded['jobs'][0]
        # job_duration should be calculated as end_at - (last_recovered_at - job_duration)
        expected_duration = (current_time + 120) - (current_time - 60)
        assert abs(job['job_duration'] -
                   expected_duration) < 1  # Allow small time differences

    def test_dump_managed_job_queue_recovering_job(self, monkeypatch):
        """Test job duration calculation for recovering jobs."""
        jobs = [
            self._make_test_job(
                1,
                status=managed_job_state.ManagedJobStatus.RECOVERING,
                job_duration=30),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue()
        decoded = jobs_utils.message_utils.decode_payload(result)

        job = decoded['jobs'][0]
        # For recovering jobs, job_duration should be exactly the stored value
        assert job['job_duration'] == 30

    def test_dump_managed_job_queue_empty_result(self, monkeypatch):
        """Test when no jobs match the filters."""
        jobs = [self._make_test_job(1, workspace='ws1')]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue(workspace_match='ws2')
        decoded = jobs_utils.message_utils.decode_payload(result)

        assert decoded['total'] == 0
        assert len(decoded['jobs']) == 0

    def test_dump_managed_job_queue_with_failure_reason(self, monkeypatch):
        """Test job details with failure reason."""
        jobs = [
            self._make_test_job(1, failure_reason='Test failure'),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue()
        decoded = jobs_utils.message_utils.decode_payload(result)

        job = decoded['jobs'][0]
        # When job has both state_details and failure_reason, they are combined
        assert 'Test failure' in job['details']
        assert 'Waiting for other jobs to launch' in job['details']

    def test_dump_managed_job_queue_failure_reason_only(self, monkeypatch):
        """Test job details with only failure reason (no state details)."""
        jobs = [
            self._make_test_job(
                1,
                failure_reason='Test failure',
                schedule_state=managed_job_state.ManagedJobScheduleState.ALIVE),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue()
        decoded = jobs_utils.message_utils.decode_payload(result)

        job = decoded['jobs'][0]
        # When only failure_reason exists (no state_details), it should be prefixed with 'Failure: '
        assert job['details'] == 'Failure: Test failure'

    def test_dump_managed_job_queue_alive_backoff_state(self, monkeypatch):
        """Test ALIVE_BACKOFF schedule state details."""
        jobs = [
            self._make_test_job(1,
                                schedule_state=managed_job_state.
                                ManagedJobScheduleState.ALIVE_BACKOFF),
        ]
        self._patch_dependencies(monkeypatch, jobs)

        result = jobs_utils.dump_managed_job_queue()
        decoded = jobs_utils.message_utils.decode_payload(result)

        job = decoded['jobs'][0]
        assert 'In backoff, waiting for resources' in job['details']


def test_workspace_filter_matches_names_not_ids(monkeypatch):
    """The typed filter is matched against names (and exact ids); the
    controller gets ids."""
    from sky import backends

    # 'team-a' was renamed 'archive'; its id is still 'team-a'.
    workspaces = {
        'default': {},
        'team-a': {
            'name': 'archive'
        },
        'ws-0123456789ab': {
            'name': 'research-team'
        },
    }
    captured: Dict[str, Any] = {}

    class FakeRunner:

        def fetch_managed_job_table(self, **kwargs):
            captured.update(kwargs)
            return [], 0, {}, 0, []

    handle = mock.Mock(is_grpc_enabled_with_flag=False)
    monkeypatch.setattr(jobs_core, '_maybe_restart_controller',
                        lambda *args, **kwargs: handle)
    monkeypatch.setattr(jobs_core.backend_utils, 'get_backend_from_handle',
                        lambda _: mock.Mock(spec=backends.CloudVmRayBackend))
    monkeypatch.setattr(jobs_core.workspaces_core,
                        'get_accessible_workspace_names',
                        lambda action: set(workspaces))
    monkeypatch.setattr(jobs_core.workspaces_core, '_load_workspaces',
                        lambda: workspaces)
    monkeypatch.setattr(jobs_core.managed_job_runner, 'current',
                        lambda: FakeRunner())

    def narrowed(match):
        captured.clear()
        result = _unwrap(jobs_core.queue_v2)(refresh=False,
                                             all_users=True,
                                             workspace_match=match)
        if not captured:
            assert result == ([], 0, {}, 0, [])
            return None
        assert captured['workspace_match'] is None
        return sorted(captured['accessible_workspaces'])

    # A name matches by substring; an id never does, only exactly.
    assert narrowed('team') == ['ws-0123456789ab']
    assert narrowed('team-a') == ['team-a']
    # No match never reaches the controller: old ones read an empty list as
    # no filter and would return every job.
    assert narrowed('zz-no-such') is None


class TestQueueV2RejectsUnboundedFullListing:
    """/jobs/queue/v2 refuses every column of every user's jobs at once."""

    @staticmethod
    def _call(**body_kwargs):
        request = mock.MagicMock()
        body = payloads.JobsQueueV2Body(**body_kwargs)
        with mock.patch.object(jobs_server.executor,
                               'schedule_request_async',
                               new=mock.AsyncMock()) as schedule, \
                mock.patch.object(jobs_server,
                                  '_is_consolidation_mode',
                                  new=mock.AsyncMock(return_value=True)):
            asyncio.run(jobs_server.queue_v2(request, jobs_queue_body_v2=body))
        return schedule

    @pytest.mark.parametrize('skip_finished', [False, True])
    # An empty field list returns every column too.
    @pytest.mark.parametrize('fields', [None, []])
    def test_rejects_all_users_no_fields_no_ids_no_limit(
            self, skip_finished, fields):
        with pytest.raises(fastapi.HTTPException) as e:
            self._call(all_users=True,
                       fields=fields,
                       skip_finished=skip_finished)
        assert e.value.status_code == 400

    # Naming a file field reads that file for every job, as no field list does.
    @pytest.mark.parametrize('field', [
        'user_yaml', 'original_user_yaml_content', 'dag_yaml_content',
        'env_file_content', 'config_file_content'
    ])
    def test_rejects_all_users_file_content_field_no_ids_no_limit(self, field):
        with pytest.raises(fastapi.HTTPException) as e:
            self._call(all_users=True, fields=['job_id', 'status', field])
        assert e.value.status_code == 400
        assert 'user_yaml' in e.value.detail

    @pytest.mark.parametrize(
        'body_kwargs',
        [
            # A field list, as current clients send for listings.
            dict(all_users=True, fields=['job_id', 'status']),
            # The YAML of named jobs, of a bounded page, and of the caller's
            # own jobs.
            dict(all_users=True, fields=['job_id', 'user_yaml'], job_ids=[7]),
            dict(all_users=True, fields=['job_id', 'user_yaml'], limit=50),
            dict(all_users=False, fields=['job_id', 'user_yaml']),
            # The active jobs, as old dashboards list them.
            dict(all_users=True,
                 fields=['job_id', 'user_yaml'],
                 skip_finished=True),
            # Every field of named jobs, as `sky jobs describe` asks.
            dict(all_users=True, fields=None, job_ids=[7]),
            # Every field of a bounded page.
            dict(all_users=True, fields=None, limit=50),
            # Every field of the caller's own jobs.
            dict(all_users=False, fields=None),
        ])
    def test_schedules_other_shapes(self, body_kwargs):
        schedule = self._call(**body_kwargs)
        schedule.assert_awaited_once()
