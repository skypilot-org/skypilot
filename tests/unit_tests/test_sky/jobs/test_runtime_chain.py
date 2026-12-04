"""Unit tests for sky.jobs.runtime: chain registry + dispatch.

Covers ``register``, ``replace``, ``_is_runtime_candidate``, and the
module-level dispatch's short-circuit on legacy handles.
"""
# pylint: disable=protected-access,missing-class-docstring
import types
from unittest import mock

import pytest

from sky.jobs import runtime as runtime_chain


@pytest.fixture(autouse=True)
def _reset_runtimes(monkeypatch):
    """Isolate ``_runtimes`` per test so registrations don't leak."""
    monkeypatch.setattr(runtime_chain, '_runtimes', [])
    runtime_chain._warn_conflict.cache_clear()
    runtime_chain._warn_ownership.cache_clear()
    yield


def _make_handle(has_ray=False, metadata_present=True):
    """Build a fake handle with the attributes the chain inspects."""
    handle = types.SimpleNamespace()
    if metadata_present:
        handle.provision_runtime_metadata = types.SimpleNamespace(
            has_ray=has_ray)
    return handle


def _make_runtime(name, owns_return=False, hook_return=None):
    """Build a mock ``ManagedJobRuntime`` with named owns/get_job_status."""
    rt = mock.MagicMock(name=name)
    rt.owns = mock.MagicMock(return_value=owns_return)
    rt.get_job_status = mock.MagicMock(return_value=hook_return)
    rt.get_job_submitted_at = mock.MagicMock(return_value=None)
    rt.get_job_ended_at = mock.MagicMock(return_value=None)
    rt.get_exit_codes = mock.MagicMock(return_value=None)
    rt.download_logs = mock.MagicMock(return_value=None)
    rt.tail_logs = mock.MagicMock(return_value=None)
    rt.job_group_envs = mock.MagicMock(return_value=None)
    rt.k8s_dns_addresses_for_task = mock.MagicMock(return_value=None)
    rt.k8s_dns_addresses_for_handle = mock.MagicMock(return_value=None)
    return rt


class TestRegister:
    """register() appends in registration order."""

    def test_register_empty(self):
        assert not runtime_chain.is_registered()
        rt = _make_runtime('first')
        runtime_chain.register(rt)
        assert runtime_chain.is_registered()
        assert runtime_chain._runtimes == [rt]

    def test_register_preserves_order(self):
        rt_a = _make_runtime('a')
        rt_b = _make_runtime('b')
        rt_c = _make_runtime('c')
        runtime_chain.register(rt_a)
        runtime_chain.register(rt_b)
        runtime_chain.register(rt_c)
        assert runtime_chain._runtimes == [rt_a, rt_b, rt_c]


class _RuntimeA:
    """Concrete class for replace() tests (isinstance check)."""


class _RuntimeB:
    pass


class TestReplace:
    """replace() swaps in place; appends if absent."""

    def test_replace_swaps_in_place(self):
        old = _RuntimeA()
        new = _RuntimeA()
        other = _make_runtime('other')
        runtime_chain.register(old)
        runtime_chain.register(other)

        runtime_chain.replace(_RuntimeA, new)

        assert runtime_chain._runtimes == [new, other]
        # Index 0 must be the *new* instance, not the old.
        assert runtime_chain._runtimes[0] is new
        assert runtime_chain._runtimes[0] is not old

    def test_replace_appends_when_old_class_absent(self):
        runtime_b = _RuntimeB()
        runtime_chain.register(runtime_b)
        replacement = _RuntimeA()

        runtime_chain.replace(_RuntimeA, replacement)

        # _RuntimeA wasn't present, so we appended.
        assert runtime_chain._runtimes == [runtime_b, replacement]

    def test_replace_only_swaps_first_match(self):
        # Two instances of the same class — replace() targets the first.
        first = _RuntimeA()
        second = _RuntimeA()
        runtime_chain.register(first)
        runtime_chain.register(second)
        new = _RuntimeA()

        runtime_chain.replace(_RuntimeA, new)

        assert runtime_chain._runtimes == [new, second]


class TestIsRuntimeCandidate:
    """_is_runtime_candidate's default-to-legacy posture."""

    def test_none_handle_is_not_candidate(self):
        assert runtime_chain._is_runtime_candidate(None) is False

    def test_has_ray_true_is_not_candidate(self):
        handle = _make_handle(has_ray=True)
        assert runtime_chain._is_runtime_candidate(handle) is False

    def test_has_ray_false_is_candidate(self):
        handle = _make_handle(has_ray=False)
        assert runtime_chain._is_runtime_candidate(handle) is True

    def test_missing_metadata_is_not_candidate(self):
        """Handles (no ``provision_runtime_metadata``) default to
        legacy — ``getattr(..., 'has_ray', True)``."""
        handle = _make_handle(metadata_present=False)
        assert runtime_chain._is_runtime_candidate(handle) is False

    def test_metadata_without_has_ray_is_not_candidate(self):
        """Even if metadata exists, missing ``has_ray`` attr → legacy."""
        handle = types.SimpleNamespace()
        # ``provision_runtime_metadata`` present but lacks ``has_ray``.
        handle.provision_runtime_metadata = types.SimpleNamespace()
        assert runtime_chain._is_runtime_candidate(handle) is False


class TestDispatchShortCircuit:
    """Module-level dispatch must skip ``owns`` for legacy handles."""

    def test_legacy_handle_does_not_call_owns_or_hooks(self):
        rt_a = _make_runtime('a',
                             owns_return=True,
                             hook_return=('would-fire', None))
        rt_b = _make_runtime('b',
                             owns_return=True,
                             hook_return=('would-fire', None))
        runtime_chain.register(rt_a)
        runtime_chain.register(rt_b)

        legacy_handle = _make_handle(has_ray=True)
        result = runtime_chain.get_job_status(legacy_handle, 'cluster')

        assert result is None
        rt_a.owns.assert_not_called()
        rt_b.owns.assert_not_called()
        rt_a.get_job_status.assert_not_called()
        rt_b.get_job_status.assert_not_called()

    def test_none_handle_short_circuits(self):
        rt = _make_runtime('only',
                           owns_return=True,
                           hook_return=('would-fire', None))
        runtime_chain.register(rt)

        assert runtime_chain.get_job_status(None, 'cluster') is None
        rt.owns.assert_not_called()
        rt.get_job_status.assert_not_called()


class TestDispatchClaiming:
    """Ray-free handle dispatch resolves in registration order; first non-None
    wins; non-claimants' hooks are not invoked."""

    def test_no_claimant_returns_none(self):
        rt = _make_runtime('only', owns_return=False)
        runtime_chain.register(rt)
        handle = _make_handle(has_ray=False)

        assert runtime_chain.get_job_status(handle, 'cluster') is None
        # owns() *was* called (the chain has to ask) but the hook wasn't.
        rt.owns.assert_called_once_with(handle)
        rt.get_job_status.assert_not_called()

    def test_first_claimant_wins(self):
        rt_a = _make_runtime('a',
                             owns_return=True,
                             hook_return=('A-fired', None))
        rt_b = _make_runtime('b',
                             owns_return=True,
                             hook_return=('B-fired', None))
        runtime_chain.register(rt_a)
        runtime_chain.register(rt_b)
        handle = _make_handle(has_ray=False)

        result = runtime_chain.get_job_status(handle, 'cluster')

        assert result == ('A-fired', None)
        # Per docstring, later runtimes' owns *may* be called — but their
        # hooks must NOT be once an earlier runtime has returned non-None.
        rt_a.get_job_status.assert_called_once()
        rt_b.get_job_status.assert_not_called()

    def test_second_claims_when_first_does_not(self):
        rt_a = _make_runtime('a',
                             owns_return=False,
                             hook_return=('A-fired', None))
        rt_b = _make_runtime('b',
                             owns_return=True,
                             hook_return=('B-fired', None))
        runtime_chain.register(rt_a)
        runtime_chain.register(rt_b)
        handle = _make_handle(has_ray=False)

        result = runtime_chain.get_job_status(handle, 'cluster')

        assert result == ('B-fired', None)
        # First runtime did not claim → its hook is not called.
        rt_a.get_job_status.assert_not_called()
        rt_b.get_job_status.assert_called_once()

    def test_claimant_returning_none_falls_through(self):
        """A claimant whose hook returns None lets the next claimant try."""
        rt_a = _make_runtime('a', owns_return=True, hook_return=None)
        rt_b = _make_runtime('b',
                             owns_return=True,
                             hook_return=('B-fired', None))
        runtime_chain.register(rt_a)
        runtime_chain.register(rt_b)
        handle = _make_handle(has_ray=False)

        result = runtime_chain.get_job_status(handle, 'cluster')

        assert result == ('B-fired', None)
        rt_a.get_job_status.assert_called_once()
        rt_b.get_job_status.assert_called_once()

    def test_job_id_on_cluster_reaches_the_claimant(self):
        rt = _make_runtime('only', owns_return=True, hook_return=('A', None))
        runtime_chain.register(rt)
        handle = _make_handle(has_ray=False)

        runtime_chain.get_job_status(handle, 'cluster', job_id=3)

        rt.get_job_status.assert_called_once_with(handle,
                                                  'cluster',
                                                  returncode=None,
                                                  job_id=3)

    def test_legacy_status_hook_only_answers_unqualified_requests(self):
        rt = _make_runtime('legacy', owns_return=True)
        rt.get_job_status = lambda handle, cluster_name, returncode=None: (
            'latest', None)
        runtime_chain.register(rt)
        handle = _make_handle(has_ray=False)
        assert runtime_chain.get_job_status(handle,
                                            'cluster') == ('latest', None)
        assert runtime_chain.get_job_status(handle, 'cluster', job_id=3) is None


def _make_owns_less_runtime(name, hook_return=None):
    """Build a pre-chain runtime: no ``owns()`` attribute at all."""
    rt = mock.MagicMock(name=name,
                        spec=[
                            'get_job_status',
                            'get_job_submitted_at',
                            'get_job_ended_at',
                            'get_exit_codes',
                            'download_logs',
                            'tail_logs',
                            'job_group_envs',
                            'k8s_dns_addresses_for_task',
                            'k8s_dns_addresses_for_handle',
                        ])
    rt.get_job_status = mock.MagicMock(return_value=hook_return)
    return rt


class TestFallbackClaimants:
    """owns()-less runtimes are fallback claimants: dispatched after
    every explicit claimant, and excluded from the conflict warning."""

    def test_explicit_claimant_ordered_before_fallback(self):
        fallback = _make_owns_less_runtime('fallback')
        explicit = _make_runtime('explicit', owns_return=True)
        # Fallback registers FIRST; explicit must still dispatch first.
        runtime_chain.register(fallback)
        runtime_chain.register(explicit)
        handle = _make_handle(has_ray=False)

        assert runtime_chain._claimants(handle) == [explicit, fallback]

    def test_dispatch_prefers_explicit_claimant(self):
        fallback = _make_owns_less_runtime('fallback',
                                           hook_return=('fallback-fired', None))
        explicit = _make_runtime('explicit',
                                 owns_return=True,
                                 hook_return=('explicit-fired', None))
        runtime_chain.register(fallback)
        runtime_chain.register(explicit)
        handle = _make_handle(has_ray=False)

        assert runtime_chain.get_job_status(handle,
                                            'cluster') == ('explicit-fired',
                                                           None)
        fallback.get_job_status.assert_not_called()

    def test_no_warning_for_explicit_plus_fallback(self):
        """The expected plugin configuration — one explicit claimant
        plus an owns()-less plugin runtime — must not warn on every
        dispatch."""
        runtime_chain.register(_make_runtime('explicit', owns_return=True))
        runtime_chain.register(_make_owns_less_runtime('fallback'))
        handle = _make_handle(has_ray=False)

        warning_mock = mock.MagicMock()
        with mock.patch.object(runtime_chain.logger, 'warning', warning_mock):
            claims = runtime_chain._claimants(handle)
        assert len(claims) == 2
        warning_mock.assert_not_called()

    def test_warning_for_two_explicit_claimants(self):
        runtime_chain.register(_make_runtime('a', owns_return=True))
        runtime_chain.register(_make_runtime('b', owns_return=True))
        handle = _make_handle(has_ray=False)

        warning_mock = mock.MagicMock()
        with mock.patch.object(runtime_chain.logger, 'warning', warning_mock):
            runtime_chain._claimants(handle)
        warning_mock.assert_called_once()


class TestIsRegistered:

    def test_empty(self):
        assert runtime_chain.is_registered() is False

    def test_after_register(self):
        runtime_chain.register(_make_runtime('rt'))
        assert runtime_chain.is_registered() is True


class TestObservesRecovery:
    """observes_recovery() is True only while a registered runtime implements
    get_recovery_status."""

    def test_empty(self):
        assert runtime_chain.observes_recovery() is False

    def test_runtime_without_the_hook(self):
        runtime_chain.register(types.SimpleNamespace(owns=lambda handle: True))
        assert runtime_chain.is_registered() is True
        assert runtime_chain.observes_recovery() is False

    def test_runtime_with_the_hook(self):
        runtime_chain.register(types.SimpleNamespace(owns=lambda handle: True))
        runtime_chain.register(_make_runtime('observer'))
        assert runtime_chain.observes_recovery() is True


def test_recovery_hooks_include_non_owners():
    runtime = _make_runtime('observer', owns_return=False)
    runtime_chain.register(runtime)
    handle = _make_handle(has_ray=True)
    runtime_chain.on_before_recovery(handle,
                                     'backend',
                                     7,
                                     2,
                                     exit_codes=[1],
                                     job_id_on_pool_cluster=9)
    runtime.on_before_recovery.assert_called_once_with(handle,
                                                       'backend',
                                                       7,
                                                       2,
                                                       exit_codes=[1],
                                                       job_id_on_pool_cluster=9)


@pytest.mark.parametrize('hook,args,kwargs', [
    ('get_job_submitted_at', ('cluster',), {}),
    ('get_job_ended_at', ('cluster',), {}),
    ('get_exit_codes', (), {}),
    ('download_logs', (1, 0), {}),
    ('tail_logs', (),
     dict(backend=None,
          job_id=1,
          task_id=0,
          job_id_on_cluster=None,
          follow=False,
          tail=None)),
    ('k8s_dns_addresses_for_handle', (), {}),
])
def test_handle_hooks_fall_through(hook, args, kwargs):
    first = _make_runtime('first', owns_return=True)
    second = _make_runtime('second', owns_return=True)
    result = object()
    getattr(second, hook).return_value = result
    runtime_chain.register(first)
    runtime_chain.register(second)
    handle = _make_handle()
    assert getattr(runtime_chain, hook)(handle, *args, **kwargs) is result
    getattr(second, hook).assert_called_once()


def test_recovery_hook_failure_does_not_skip_later_runtime():
    first = _make_runtime('first')
    second = _make_runtime('second')
    first.on_before_recovery.side_effect = RuntimeError('capture unavailable')
    runtime_chain.register(first)
    runtime_chain.register(second)
    runtime_chain.on_before_recovery(_make_handle(), None, 1, 0)
    second.on_before_recovery.assert_called_once()


def test_ownership_failure_does_not_defer_to_default():
    owner = _make_runtime('owner')
    owner.owns.side_effect = RuntimeError('config unavailable')
    runtime_chain.register(owner)
    with pytest.raises(RuntimeError, match='ownership unavailable'):
        runtime_chain.get_job_status(_make_handle(), 'cluster')


def test_ownership_failure_includes_exception_type():
    owner = _make_runtime('owner')
    owner.owns.side_effect = AssertionError()
    runtime_chain.register(owner)
    with mock.patch.object(runtime_chain.logger, 'warning') as warning:
        with pytest.raises(RuntimeError, match='AssertionError:'):
            runtime_chain.get_job_status(_make_handle(), 'cluster')
    assert warning.call_args.args[1] == (('MagicMock', 'AssertionError: '),)


def test_conflict_warns_once():
    runtime_chain.register(_make_runtime('first', owns_return=True))
    runtime_chain.register(_make_runtime('second', owns_return=True))
    with mock.patch.object(runtime_chain.logger, 'warning') as warning:
        for _ in range(3):
            runtime_chain._claimants(_make_handle())
    warning.assert_called_once()


class _OldRuntime:
    """A runtime registered before the cost hook existed."""

    def owns(self, handle):
        del handle
        return True


class _CostRuntime:

    def __init__(self, owns_return, handle_cost):
        self._owns = owns_return
        self.cost_units = mock.MagicMock(return_value=handle_cost)

    def owns(self, handle):
        del handle
        return self._owns


class TestCostUnits:
    """cost_units dispatch."""

    def test_no_runtime_defers(self):
        assert runtime_chain.cost_units(_make_handle()) is None

    def test_runtime_without_the_hook_defers(self):
        runtime_chain.register(_OldRuntime())
        assert runtime_chain.cost_units(_make_handle()) is None

    def test_cost_units_asks_only_the_owner(self):
        other = _CostRuntime(False, 3)
        owner = _CostRuntime(True, 1)
        runtime_chain.register(other)
        runtime_chain.register(owner)
        handle = _make_handle()
        assert runtime_chain.cost_units(handle) == 1
        other.cost_units.assert_not_called()
        owner.cost_units.assert_called_once_with(handle)

    def test_owner_returning_none_falls_through(self):
        silent = _CostRuntime(True, None)
        second = _CostRuntime(True, 2)
        runtime_chain.register(silent)
        runtime_chain.register(second)
        assert runtime_chain.cost_units(_make_handle()) == 2

    def test_legacy_handle_is_not_asked(self):
        owner = _CostRuntime(True, 1)
        runtime_chain.register(owner)
        assert runtime_chain.cost_units(_make_handle(has_ray=True)) is None
        assert runtime_chain.cost_units(None) is None
        owner.cost_units.assert_not_called()
