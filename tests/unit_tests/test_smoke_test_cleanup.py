"""Tests for how smoke tests clean up their clusters when a run is stopped.

Covers `smoke_tests_utils.run_one_test` (teardown on interrupt, signal,
crash, skip), the end-of-session sweep, the safety autodown, and the
confirmation asked before a local run of the whole smoke suite.

Keep 'smoke_tests' out of this file's path: tests/conftest.py treats a session
as a smoke-test session when any collected item's path contains it.
"""
import io
import os
import signal
import subprocess
import sys
import time
import types

import psutil
import pytest
from smoke_tests import smoke_tests_utils


@pytest.fixture(autouse=True)
def isolated_cleanup_state(monkeypatch):
    """Gives each test fresh registry and signal-handler state.

    `run_one_test` installs SIGTERM/SIGHUP handlers process-wide; put the
    defaults back so they neither leak into other tests nor depend on them.
    """
    saved = {
        sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)
    }
    for sig in saved:
        signal.signal(sig, signal.SIG_DFL)
    monkeypatch.setattr(smoke_tests_utils, '_unsettled_session_clusters', {})
    monkeypatch.setattr(smoke_tests_utils, '_termination_handlers_installed',
                        False)
    # No real `sky down` at interpreter exit from names made up here.
    monkeypatch.setattr(smoke_tests_utils, '_atexit_registered', True)
    monkeypatch.setattr(pytest, 'terminate_on_failure', True, raising=False)
    monkeypatch.setattr(pytest, 'safety_autodown', False, raising=False)
    monkeypatch.setenv('LOG_TO_STDOUT', '1')
    # The failure path shells out to the API server for logs; skip that.
    monkeypatch.setattr(smoke_tests_utils, '_report_failure_details',
                        lambda *args, **kwargs: None)
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def _make_test(tmp_path, commands, name='cleanup'):
    marker = tmp_path / 'torn-down'
    test = smoke_tests_utils.Test(name,
                                  commands,
                                  teardown=f'touch {marker}',
                                  timeout=60)
    return test, marker


def _register_cluster() -> str:
    """Registers a cluster name for the current test, as a smoke test does."""
    return smoke_tests_utils.get_cluster_name()


def test_keyboard_interrupt_runs_teardown_and_reraises(tmp_path):
    name = _register_cluster()

    def interrupt():
        raise KeyboardInterrupt

    test, marker = _make_test(tmp_path, [interrupt])
    with pytest.raises(KeyboardInterrupt):
        smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert marker.exists()
    assert name not in smoke_tests_utils.unsettled_session_clusters()


@pytest.mark.parametrize('sig', [signal.SIGTERM, signal.SIGHUP])
def test_signal_during_command_runs_teardown(tmp_path, sig):
    """SIGTERM/SIGHUP to pytest alone: teardown runs, the command is killed.

    By default either signal kills Python outright and skips the teardown.
    The command signals its parent (this process), then would sleep for far
    longer than the test takes, so a quick return shows it was terminated.
    """
    _register_cluster()
    test, marker = _make_test(tmp_path,
                              [f'kill -{sig.name[3:]} $PPID; exec sleep 300'])
    start = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert marker.exists()
    assert time.monotonic() - start < 60
    assert smoke_tests_utils.unsettled_session_clusters() == []


def test_signal_handlers_leave_custom_handlers_alone():

    def custom(signum, frame):
        del signum, frame

    signal.signal(signal.SIGTERM, custom)
    smoke_tests_utils.install_termination_signal_handlers()
    assert signal.getsignal(signal.SIGTERM) is custom
    assert signal.getsignal(signal.SIGHUP) is not signal.SIG_DFL


def test_skip_mid_test_runs_teardown(tmp_path):

    def skip():
        pytest.skip('needs something')

    test, marker = _make_test(tmp_path, [skip])
    with pytest.raises(pytest.skip.Exception):
        smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert marker.exists()


@pytest.mark.parametrize('terminate_on_failure', [True, False])
def test_crash_follows_terminate_on_failure(tmp_path, monkeypatch,
                                            terminate_on_failure):
    """An unexpected exception is a failure, not an interrupt."""
    monkeypatch.setattr(pytest, 'terminate_on_failure', terminate_on_failure)
    monkeypatch.setattr(pytest, 'safety_autodown', True)

    def crash(command):
        raise RuntimeError(f'cannot run {command}')

    monkeypatch.setattr(smoke_tests_utils, 'add_safety_autodown', crash)
    test, marker = _make_test(tmp_path, ['true'])
    with pytest.raises(RuntimeError):
        smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert marker.exists() == terminate_on_failure


@pytest.mark.parametrize('terminate_on_failure', [True, False])
def test_failed_command_settles_clusters(tmp_path, monkeypatch,
                                         terminate_on_failure):
    """A failed test's cluster is torn down or kept on purpose; never swept."""
    monkeypatch.setattr(pytest, 'terminate_on_failure', terminate_on_failure)
    name = _register_cluster()
    test, marker = _make_test(tmp_path, ['false'])
    with pytest.raises(Exception, match='test failed'):
        smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert marker.exists() == terminate_on_failure
    assert name not in smoke_tests_utils.unsettled_session_clusters()


def test_failed_teardown_leaves_clusters_for_the_sweep():
    name = _register_cluster()
    test = smoke_tests_utils.Test('cleanup', ['true'], teardown='exit 3')
    with pytest.raises(subprocess.CalledProcessError):
        smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert name in smoke_tests_utils.unsettled_session_clusters()


def test_interrupt_during_normal_teardown_does_not_run_it_twice(
        tmp_path, monkeypatch):
    calls = []

    def interrupted_teardown(teardown, stdout, env, timeout=None):
        del stdout, env, timeout
        calls.append(teardown)
        raise KeyboardInterrupt

    monkeypatch.setattr(smoke_tests_utils, 'run_teardown', interrupted_teardown)
    name = _register_cluster()
    test, _ = _make_test(tmp_path, ['true'])
    with pytest.raises(KeyboardInterrupt):
        smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert len(calls) == 1
    # Not confirmed torn down, so the session sweep still covers it.
    assert name in smoke_tests_utils.unsettled_session_clusters()


def test_teardown_survives_an_interrupt_of_pytest(tmp_path):
    """A second Ctrl-C stops the wait, not the `sky down` in flight.

    The teardown runs in its own session, outside the terminal's foreground
    process group, so it finishes after pytest gives up waiting.
    """
    marker = tmp_path / 'pgid'
    teardown = f'kill -INT $PPID; ps -o pgid= -p $$ > {marker}.tmp; ' \
               f'mv {marker}.tmp {marker}'
    with pytest.raises(KeyboardInterrupt):
        smoke_tests_utils.run_teardown(teardown,
                                       stdout=subprocess.DEVNULL,
                                       env=dict(os.environ))
    deadline = time.monotonic() + 30
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists(), 'teardown did not finish after the interrupt'
    assert int(marker.read_text().strip()) != os.getpgrp()


def test_session_sweep_downs_only_unsettled_generated_names(monkeypatch):
    commands = []

    def fake_teardown(teardown, stdout, env, timeout=None):
        del stdout, env, timeout
        commands.append(teardown)
        return 0

    monkeypatch.setattr(smoke_tests_utils, 'run_teardown', fake_teardown)
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/a.py::test_a (call)')
    settled = 't-settled-abcd'
    smoke_tests_utils.register_session_cluster(settled)
    smoke_tests_utils.settle_current_test_clusters()
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/b.py::test_b (call)')
    leaked = 't-leaked-abcd'
    smoke_tests_utils.register_session_cluster(leaked)

    assert smoke_tests_utils.down_unsettled_session_clusters() == [leaked]
    assert commands == [f"sky down -y {leaked} '{leaked}-*'"]
    # The registry is drained: a second sweep (e.g. atexit) does nothing.
    assert smoke_tests_utils.down_unsettled_session_clusters() == []
    assert len(commands) == 1


def test_session_sweep_with_nothing_left_runs_nothing(monkeypatch):
    monkeypatch.setattr(smoke_tests_utils, 'run_teardown',
                        lambda *a, **k: pytest.fail('should not run'))
    assert smoke_tests_utils.down_unsettled_session_clusters() == []


def test_settle_only_touches_the_current_test(monkeypatch):
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/a.py::test_a (call)')
    smoke_tests_utils.register_session_cluster('t-a-abcd')
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/b.py::test_b (setup)')
    smoke_tests_utils.register_session_cluster('t-b-abcd')
    # Same test, later phase.
    monkeypatch.setenv('PYTEST_CURRENT_TEST', 'tests/b.py::test_b (call)')
    smoke_tests_utils.settle_current_test_clusters()
    assert smoke_tests_utils.unsettled_session_clusters() == ['t-a-abcd']


@pytest.mark.parametrize('command,expected', [
    ('sky launch -y -c t-x --infra aws',
     'sky launch --idle-minutes-to-autostop 120 --down -y -c t-x --infra aws'),
    ('s=$(SKYPILOT_DEBUG=0 sky launch -y -c t-x a.yaml) && echo "$s"',
     's=$(SKYPILOT_DEBUG=0 sky launch --idle-minutes-to-autostop 120 --down '
     '-y -c t-x a.yaml) && echo "$s"'),
    ('sky jobs launch -n j a.yaml', 'sky jobs launch -n j a.yaml'),
    ('sky exec t-x echo', 'sky exec t-x echo'),
    ('mysky launch -c t-x', 'mysky launch -c t-x'),
])
def test_add_safety_autodown(command, expected):
    assert smoke_tests_utils.add_safety_autodown(command) == expected


def test_safety_autodown_applied_to_launch_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(pytest, 'safety_autodown', True)
    out = tmp_path / 'argv'
    # A fake `sky` on PATH records the arguments it was called with.
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake_sky = bin_dir / 'sky'
    fake_sky.write_text(f'#!/bin/bash\necho "$@" > {out}\n')
    fake_sky.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}:{os.environ["PATH"]}')
    test = smoke_tests_utils.Test('cleanup', ['sky launch -c t-x'])
    smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert out.read_text().split() == [
        'launch', '--idle-minutes-to-autostop', '120', '--down', '-c', 't-x'
    ]


@pytest.mark.parametrize('commands,expected', [
    (['sky launch -c t-x', 'sky exec t-x "grep -i foo log"'], False),
    (['sky launch -c t-x -i 5'], True),
    (['sky launch -c t-x --idle-minutes-to-autostop=0'], True),
    (['sky launch -c t-x', 'sky autostop -y t-x'], True),
    (['sky launch -c t-x --down echo'], True),
    (['sky status | grep AUTOSTOP'], True),
])
def test_may_depend_on_autostop(commands, expected):
    test = smoke_tests_utils.Test('t', commands)
    assert smoke_tests_utils.may_depend_on_autostop(test) == expected


def test_may_depend_on_autostop_reads_referenced_yaml(tmp_path_factory):
    # Not `tmp_path`: its name contains this test's name, which says autostop.
    tmp_path = tmp_path_factory.mktemp('yamls')
    with_autostop = tmp_path / 'task.yaml'
    with_autostop.write_text('resources:\n  autostop: 10\n')
    plain = tmp_path / 'plain.yaml'
    plain.write_text('run: echo hi\n')
    assert smoke_tests_utils.may_depend_on_autostop(
        smoke_tests_utils.Test('t', [f'sky launch -c t-x {with_autostop}']))
    assert not smoke_tests_utils.may_depend_on_autostop(
        smoke_tests_utils.Test('t', [f'sky launch -c t-x {plain}']))


# --- Confirmation before a local run of the whole smoke suite ---

_TESTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_DIR = os.path.dirname(_TESTS_DIR)


@pytest.mark.parametrize('args,keyword,expected', [
    (['tests/test_smoke.py'], '', True),
    (['tests'], '', True),
    (['.'], '', True),
    (['tests/smoke_tests'], '', True),
    (['tests/test_smoke.py'], 'minimal', False),
    (['tests/test_smoke.py::test_minimal'], '', False),
    (['tests/smoke_tests/test_basic.py'], '', False),
    (['tests/unit_tests'], '', False),
    (['tests/unit_tests', 'tests/test_smoke.py'], '', True),
])
def test_runs_whole_smoke_suite(args, keyword, expected):
    assert smoke_tests_utils.runs_whole_smoke_suite(args, _REPO_DIR,
                                                    keyword) == expected


def _fake_config(args, run_all=False, worker=False):
    options = {smoke_tests_utils.FULL_SMOKE_RUN_FLAG: run_all}
    config = types.SimpleNamespace(
        args=args,
        invocation_params=types.SimpleNamespace(dir=_REPO_DIR),
        option=types.SimpleNamespace(collectonly=False,
                                     help=False,
                                     keyword='',
                                     numprocesses=16),
        getoption=lambda name: options[name],
        pluginmanager=types.SimpleNamespace(getplugin=lambda name: None),
    )
    if worker:
        config.workerinput = {}
    return config


@pytest.fixture
def not_in_ci(monkeypatch):
    monkeypatch.setattr(smoke_tests_utils, 'is_in_buildkite_env', lambda: False)


@pytest.mark.usefixtures('not_in_ci')
def test_full_suite_without_a_terminal_exits(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False, raising=False)
    with pytest.raises(pytest.exit.Exception):
        smoke_tests_utils.confirm_full_smoke_suite_run(
            _fake_config(['tests/test_smoke.py']))
    err = capsys.readouterr().err
    assert 'whole SkyPilot smoke suite' in err
    assert 'pytest tests/test_smoke.py::test_minimal' in err
    assert '/smoke-test' in err
    assert smoke_tests_utils.FULL_SMOKE_RUN_FLAG in err


@pytest.mark.parametrize('answer,runs', [('yes', True), ('', False),
                                         ('y', False)])
@pytest.mark.usefixtures('not_in_ci')
def test_full_suite_asks_on_a_terminal(monkeypatch, answer, runs):
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True, raising=False)
    monkeypatch.setattr('builtins.input', lambda prompt: answer)
    config = _fake_config(['tests/test_smoke.py'])
    if runs:
        smoke_tests_utils.confirm_full_smoke_suite_run(config)
    else:
        with pytest.raises(pytest.exit.Exception):
            smoke_tests_utils.confirm_full_smoke_suite_run(config)


@pytest.mark.parametrize('config_kwargs', [
    dict(args=['tests/test_smoke.py'], run_all=True),
    dict(args=['tests/test_smoke.py'], worker=True),
    dict(args=['tests/test_smoke.py::test_minimal']),
])
@pytest.mark.usefixtures('not_in_ci')
def test_full_suite_check_does_not_ask(monkeypatch, config_kwargs):
    monkeypatch.setattr('builtins.input',
                        lambda prompt: pytest.fail('should not ask'))
    smoke_tests_utils.confirm_full_smoke_suite_run(
        _fake_config(**config_kwargs))


def test_full_suite_check_skipped_in_ci(monkeypatch):
    monkeypatch.setattr(smoke_tests_utils, 'is_in_buildkite_env', lambda: True)
    monkeypatch.setattr('builtins.input',
                        lambda prompt: pytest.fail('should not ask'))
    smoke_tests_utils.confirm_full_smoke_suite_run(
        _fake_config(['tests/test_smoke.py']))


def test_abort_kills_commands_forked_by_the_shell(tmp_path):
    """Terminating `bash -c` alone would leave its child running.

    The command forks a long `sleep` (standing in for `sky launch`), records
    its pid, then signals pytest. The abort path must take the child down too.
    """
    pid_file = tmp_path / 'child-pid'
    test, marker = _make_test(
        tmp_path, [f'sleep 300 & echo $! > {pid_file}; kill -TERM $PPID; wait'])
    with pytest.raises(KeyboardInterrupt):
        smoke_tests_utils.run_one_test(test, check_sky_status=False)
    assert marker.exists()
    child = int(pid_file.read_text().strip())
    try:
        status = psutil.Process(child).status()
    except psutil.NoSuchProcess:
        status = None
    if status not in (None, psutil.STATUS_ZOMBIE):
        os.kill(child, signal.SIGKILL)  # Don't leak it past a failure.
    assert status in (None, psutil.STATUS_ZOMBIE)


def test_keep_unsettled_forgets_without_tearing_down(monkeypatch):
    monkeypatch.setattr(smoke_tests_utils, 'run_teardown',
                        lambda *a, **k: pytest.fail('should not run'))
    smoke_tests_utils.register_session_cluster('t-kept-abcd')
    assert smoke_tests_utils.keep_unsettled_session_clusters() == [
        't-kept-abcd'
    ]
    assert smoke_tests_utils.unsettled_session_clusters() == []
    # Nothing left for the atexit backstop either.
    assert smoke_tests_utils.down_unsettled_session_clusters() == []


def test_session_sweep_does_not_need_a_real_stderr(monkeypatch):
    """pytest may replace stderr with an object that has no file descriptor."""
    streams = []

    def fake_teardown(teardown, stdout, env, timeout=None):
        del teardown, env, timeout
        streams.append(stdout.fileno())
        return 0

    monkeypatch.setattr(smoke_tests_utils, 'run_teardown', fake_teardown)
    monkeypatch.setattr(sys, 'stderr', io.StringIO())
    smoke_tests_utils.register_session_cluster('t-leaked-abcd')
    smoke_tests_utils.down_unsettled_session_clusters()
    assert len(streams) == 1


@pytest.mark.parametrize('identity,expected', [
    (None, False),
    ('LOCAL_CREDENTIALS', False),
    ('NONE', True),
    ('none', True),
    ({
        'ctx-a': 'my-sa',
        'ctx-b': 'NONE'
    }, True),
    ({
        'ctx-a': 'my-sa'
    }, False),
])
def test_kubernetes_remote_identity_is_none(monkeypatch, identity, expected):
    monkeypatch.setattr(smoke_tests_utils.skypilot_config, 'get_nested',
                        lambda keys, default: identity)
    assert smoke_tests_utils.kubernetes_remote_identity_is_none() == expected


@pytest.mark.usefixtures('not_in_ci')
@pytest.mark.parametrize('narrowing', [
    dict(markexpr='serve'),
    dict(lf=True),
    dict(deselect=['tests/test_smoke.py::test_minimal']),
])
def test_full_suite_check_respects_other_narrowing(monkeypatch, narrowing):
    monkeypatch.setattr('builtins.input',
                        lambda prompt: pytest.fail('should not ask'))
    config = _fake_config(['tests/test_smoke.py'])
    for key, value in narrowing.items():
        setattr(config.option, key, value)
    smoke_tests_utils.confirm_full_smoke_suite_run(config)


@pytest.mark.parametrize('workers,expected', [(16, '16 at a time'),
                                              (0, 'one after another'),
                                              (None, 'in parallel'),
                                              ('auto', 'in parallel')])
def test_full_suite_warning_pace(workers, expected):
    assert expected in smoke_tests_utils.full_smoke_suite_warning(10, workers)
