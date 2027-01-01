"""Test skypilot_config"""
import asyncio
import copy
import errno
import json
import os
import pathlib
import shutil
import sys
import textwrap
import threading
import traceback
from unittest import mock

import pytest
from sqlalchemy.dialects import sqlite

import sky
from sky import skypilot_config
import sky.exceptions
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.server import common as server_common
from sky.server import config_db
from sky.server import plugins
from sky.server.requests import payloads
from sky.sky_logging import INFO
from sky.skylet import constants
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import context
from sky.utils import env_options
from sky.utils import schemas
from sky.utils import yaml_utils
from sky.utils.db import db_utils

DISK_ENCRYPTED = True
VPC_NAME = 'vpc-12345678'
PROXY_COMMAND = 'ssh -W %h:%p -i ~/.ssh/id_rsa -o StrictHostKeyChecking=no'
RUN_DURATION = 30
RUN_DURATION_OVERRIDE = 10
PROVISION_TIMEOUT = 600


def _reload_config() -> None:
    skypilot_config._global_config_context = skypilot_config.ConfigContext()
    skypilot_config.reload_config()


def _check_empty_config() -> None:
    """Check that the config is empty."""
    assert not skypilot_config.loaded(), (
        skypilot_config._global_config_context)
    assert skypilot_config.get_nested(
        ('aws', 'ssh_proxy_command'), None) is None
    assert skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                      'default') == 'default'


def _create_config_file(config_file_path: pathlib.Path) -> None:
    config_file_path.write_text(
        textwrap.dedent(f"""\
            aws:
                vpc_name: {VPC_NAME}
                use_internal_ips: true
                ssh_proxy_command: {PROXY_COMMAND}
                disk_encrypted: {DISK_ENCRYPTED}

            gcp:
                vpc_name: {VPC_NAME}
                use_internal_ips: true
                managed_instance_group:
                    run_duration: {RUN_DURATION}
                    provision_timeout: {PROVISION_TIMEOUT}

            kubernetes:
                pod_config:
                    metadata:
                        annotations:
                            my_annotation: my_value
                    spec:
                        runtimeClassName: nvidia    # Custom runtimeClassName for GPU pods.
                        imagePullSecrets:
                            - name: my-secret     # Pull images from a private registry using a secret

            workspaces:
                ws-train:
                    gcp:
                        project_id: test-project

            """))


def _create_task_yaml_file(task_file_path: pathlib.Path) -> None:
    task_file_path.write_text(
        textwrap.dedent(f"""\
        config:
            docker:
                run_options:
                    - -v /tmp:/tmp
            kubernetes:
                pod_config:
                    metadata:
                        labels:
                            test-key: test-value
                        annotations:
                            abc: def
                    spec:
                        imagePullSecrets:
                            - name: my-secret-2
                provision_timeout: 100
            gcp:
                managed_instance_group:
                    run_duration: {RUN_DURATION_OVERRIDE}
            nvidia_gpus:
                disable_ecc: true
        resources:
            image_id: docker:ubuntu:latest

        setup: echo 'Setting up...'
        run: echo 'Running...'
        """))


def _create_invalid_config_yaml_file(task_file_path: pathlib.Path) -> None:
    task_file_path.write_text(
        textwrap.dedent("""\
        config:
            kubernetes:
                pod_config:
                    metadata:
                        labels:
                            test-key: test-value
                        annotations:
                            abc: def
                    spec:
                        containers:
                            - name:
                        imagePullSecrets:
                            - name: my-secret-2

        setup: echo 'Setting up...'
        run: echo 'Running...'
        """))


def test_nested_config(monkeypatch) -> None:
    """Test that the nested config works."""
    config = config_utils.Config()
    config.set_nested(('aws', 'ssh_proxy_command'), 'value')
    assert config == {'aws': {'ssh_proxy_command': 'value'}}

    assert config.get_nested(('admin_policy',), 'default') == 'default'
    config.set_nested(('aws', 'use_internal_ips'), True)
    assert config == {
        'aws': {
            'ssh_proxy_command': 'value',
            'use_internal_ips': True
        }
    }


def test_no_config(monkeypatch) -> None:
    """Test that the config is not loaded if the config file does not exist."""
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        '/tmp/does_not_exist')
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        '/tmp/does_not_exist')
    skypilot_config.reload_config()
    _check_empty_config()


def test_empty_config(monkeypatch, tmp_path) -> None:
    """Test that the config is not loaded if the config file is empty."""
    with open(tmp_path / 'empty.yaml', 'w', encoding='utf-8') as f:
        f.write('')
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'empty.yaml')
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        tmp_path / 'empty.yaml')
    skypilot_config.reload_config()
    _check_empty_config()


@pytest.fixture
def internal_config_file(monkeypatch, tmp_path):
    """Isolate a job config and the previously loaded config snapshot."""
    previous_path = str(tmp_path / 'previous.yaml')
    previous_config = config_utils.Config({'rbac': {'default_role': 'user'}})
    monkeypatch.setattr(
        skypilot_config, '_global_config_context',
        skypilot_config.ConfigContext(previous_config,
                                      json.dumps([previous_path])))
    config_path = tmp_path / 'job.config_yaml'
    config_path.write_text('{}\n')
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                       str(config_path))
    return config_path


@pytest.mark.parametrize(
    'contents', [
        '',
        ' \n \n',
        '# Config is not available yet.\n',
        'null\n',
        '~\n',
        'aws:\n  vpc_name: [SYNTHETIC_SECRET_VALUE\n',
        '\x00',
    ],
    ids=['empty', 'whitespace', 'comment', 'null', 'tilde', 'malformed', 'nul'])
def test_internal_config_rejects_empty_or_invalid_yaml(internal_config_file,
                                                       contents, capsys):
    """An unreadable job config must not replace a working config with {}."""
    internal_config_file.write_text(contents)
    previous_config = skypilot_config._get_loaded_config()
    previous_path = skypilot_config.loaded_config_path_serialized()
    with mock.patch.object(skypilot_config,
                           '_parse_and_validate_config',
                           wraps=skypilot_config._parse_and_validate_config
                          ) as parse, mock.patch('time.sleep') as sleep:
        with pytest.raises(ValueError) as error:
            skypilot_config.reload_config()

    attempts = skypilot_config._INTERNAL_CONFIG_READ_ATTEMPTS
    assert parse.call_count == attempts
    assert sleep.call_count == attempts - 1
    assert skypilot_config._get_loaded_config() is previous_config
    assert skypilot_config.loaded_config_path_serialized() == previous_path
    assert 'SYNTHETIC_SECRET_VALUE' not in str(error.value)
    rendered_error = ''.join(
        traceback.format_exception(type(error.value), error.value,
                                   error.value.__traceback__))
    assert 'SYNTHETIC_SECRET_VALUE' not in rendered_error
    captured = capsys.readouterr()
    assert 'SYNTHETIC_SECRET_VALUE' not in captured.out + captured.err


@pytest.mark.parametrize('contents', [
    '',
    'aws:\n  vpc_name: [\n',
],
                         ids=['empty', 'malformed'])
def test_internal_config_recovers_from_transient_read(internal_config_file,
                                                      contents):
    """Retry the read, not a cached parse result, without exposing defaults."""
    internal_config_file.write_text(contents)
    previous_config = skypilot_config._get_loaded_config()
    previous_path = skypilot_config.loaded_config_path_serialized()

    def finish_write(_delay):
        assert skypilot_config._get_loaded_config() is previous_config
        assert skypilot_config.loaded_config_path_serialized() == previous_path
        internal_config_file.write_text('rbac:\n  default_role: admin\n')

    with mock.patch.object(skypilot_config,
                           '_parse_and_validate_config',
                           wraps=skypilot_config._parse_and_validate_config
                          ) as parse, mock.patch(
                              'time.sleep', side_effect=finish_write) as sleep:
        skypilot_config.reload_config()

    assert parse.call_count == 2
    sleep.assert_called_once()
    assert skypilot_config.get_nested(('rbac', 'default_role'), None) == 'admin'
    assert skypilot_config._get_loaded_config_path() == [
        str(internal_config_file)
    ]


def test_internal_config_accepts_empty_mapping(internal_config_file):
    """An intentionally serialized {} is valid, unlike an empty YAML file."""
    with mock.patch.object(skypilot_config,
                           '_parse_and_validate_config',
                           wraps=skypilot_config._parse_and_validate_config
                          ) as parse, mock.patch('time.sleep') as sleep:
        skypilot_config.reload_config()

    parse.assert_called_once()
    assert parse.call_args[0][0] == str(internal_config_file)
    sleep.assert_not_called()
    _check_empty_config()
    assert skypilot_config._get_loaded_config_path() == [
        str(internal_config_file)
    ]


def test_internal_config_does_not_retry_schema_errors(internal_config_file):
    """A complete config with an invalid field cannot recover by rereading."""
    internal_config_file.write_text('aws:\n  not_a_field: true\n')
    previous_config = skypilot_config._get_loaded_config()
    previous_path = skypilot_config.loaded_config_path_serialized()
    with mock.patch.object(skypilot_config,
                           '_parse_and_validate_config',
                           wraps=skypilot_config._parse_and_validate_config
                          ) as parse, mock.patch('time.sleep') as sleep:
        with pytest.raises(ValueError, match='Invalid config YAML'):
            skypilot_config.reload_config()

    parse.assert_called_once()
    assert parse.call_args[0][0] == str(internal_config_file)
    sleep.assert_not_called()
    assert skypilot_config._get_loaded_config() is previous_config
    assert skypilot_config.loaded_config_path_serialized() == previous_path


def test_internal_config_accepts_db_only_config(internal_config_file,
                                                monkeypatch):
    """Removing the DB setting may legitimately leave an empty mapping."""
    db_url = 'postgresql://localhost/skypilot_test'
    internal_config_file.write_text(f'db: {db_url}\n')
    # Restore the environment after the parser moves the DB setting into it.
    monkeypatch.setenv(constants.ENV_VAR_DB_CONNECTION_URI, '')
    with mock.patch.object(skypilot_config,
                           '_parse_and_validate_config',
                           wraps=skypilot_config._parse_and_validate_config
                          ) as parse, mock.patch('time.sleep') as sleep:
        skypilot_config.reload_config()

    parse.assert_called_once()
    assert parse.call_args[0][0] == str(internal_config_file)
    sleep.assert_not_called()
    _check_empty_config()
    assert os.environ[constants.ENV_VAR_DB_CONNECTION_URI] == db_url
    assert skypilot_config._get_loaded_config_path() == [
        str(internal_config_file)
    ]


def test_internal_config_missing_file_is_not_a_yaml_error(internal_config_file):
    """A missing file keeps the missing-path error rather than a YAML error.

    The reload retries a missing file, because another API server replica can
    replace it on a shared filesystem. It does not parse a file that is not
    there.
    """
    internal_config_file.unlink()
    previous_config = skypilot_config._get_loaded_config()
    previous_path = skypilot_config.loaded_config_path_serialized()
    with mock.patch.object(skypilot_config,
                           '_parse_and_validate_config',
                           wraps=skypilot_config._parse_and_validate_config
                          ) as parse, mock.patch('time.sleep') as sleep:
        with pytest.raises(FileNotFoundError, match='SKYPILOT_CONFIG'):
            skypilot_config.reload_config()

    parse.assert_not_called()
    assert (sleep.call_count == skypilot_config._INTERNAL_CONFIG_READ_ATTEMPTS -
            1)
    assert skypilot_config._get_loaded_config() is previous_config
    assert skypilot_config.loaded_config_path_serialized() == previous_path


def test_internal_config_does_not_retry_permission_error(internal_config_file):
    """Do not hide a persistent file-access problem behind parse retries."""
    previous_config = skypilot_config._get_loaded_config()
    previous_path = skypilot_config.loaded_config_path_serialized()
    error = PermissionError('Config file is not readable')
    with mock.patch.object(
            skypilot_config, 'parse_and_validate_config_file',
            side_effect=error) as parse, mock.patch('time.sleep') as sleep:
        with pytest.raises(PermissionError) as raised:
            skypilot_config.reload_config()

    assert raised.value is error
    parse.assert_called_once()
    assert parse.call_args[0][0] == str(internal_config_file)
    sleep.assert_not_called()
    assert skypilot_config._get_loaded_config() is previous_config
    assert skypilot_config.loaded_config_path_serialized() == previous_path


def test_public_config_empty_file_still_allowed(tmp_path):
    """The stricter internal loader must not change public empty config files."""
    config_path = tmp_path / 'empty.yaml'
    config_path.write_text('')
    with mock.patch('time.sleep') as sleep:
        config = skypilot_config.parse_and_validate_config_file(
            str(config_path))

    assert config == {}
    sleep.assert_not_called()


def test_public_config_parse_error_is_logged_without_format_error(tmp_path):
    """Exercise the logging format used for a malformed public config."""
    config_path = tmp_path / 'malformed.yaml'
    config_path.write_text('aws:\n  vpc_name: [\n')
    with mock.patch.object(skypilot_config.logger, 'error') as log_error:
        config = skypilot_config.parse_and_validate_config_file(
            str(config_path))

    assert config == {}
    log_error.assert_called_once()
    args = log_error.call_args.args
    message = args[0] % args[1:] if len(args) > 1 else args[0]
    assert str(config_path) in message


def test_reload_config_no_empty_window(monkeypatch, tmp_path) -> None:
    """A reload must never expose a transient empty config.

    `reload_config` builds the new config fully and swaps it in with a single
    assignment. A concurrent reader that hits `get_nested` while a reload is in
    flight must observe the previously-loaded value, never the fallback. This
    guards against the old blank-then-repopulate behavior, which let a reader
    (e.g. `rbac.get_default_role()`) ignore a configured role mid-reload.
    """
    config_file = tmp_path / 'config.yaml'
    config_file.write_text('rbac:\n  default_role: user\n')
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_file)
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        tmp_path / 'does_not_exist')
    _reload_config()
    assert skypilot_config.get_nested(('rbac', 'default_role'),
                                      'admin') == 'user'

    # Spy on the file read that happens in the middle of a reload; while it runs,
    # the not-yet-swapped config must still return the old value. With the old
    # pre-blanking this observed 'admin' (the fallback); with the atomic swap it
    # stays 'user'.
    observed = []
    real_get_config_from_path = skypilot_config._get_config_from_path

    def spy_get_config_from_path(path):
        observed.append(
            skypilot_config.get_nested(('rbac', 'default_role'), 'admin'))
        return real_get_config_from_path(path)

    monkeypatch.setattr(skypilot_config, '_get_config_from_path',
                        spy_get_config_from_path)
    # Call reload_config directly (not `_reload_config`, which resets the loaded
    # config first) so the previously-loaded config is what a mid-reload reader
    # would see.
    skypilot_config.reload_config()

    assert observed, 'reload did not read the config file'
    assert all(value == 'user' for value in observed), (
        f'config was empty mid-reload (would fall back to admin): {observed}')


class _DummyLock:

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_safe_reload_config_uses_shared_lock(monkeypatch) -> None:
    """`safe_reload_config` (a pure read) must take the lock in SHARED mode so
    concurrent reloads don't serialize. Reverting `shared_lock=True` fails this.
    """
    from sky.utils import locks
    captured = {}

    def fake_get_lock(lock_id,
                      timeout=None,
                      lock_type=None,
                      poll_interval=None,
                      shared_lock=False):
        captured['shared_lock'] = shared_lock
        return _DummyLock()

    monkeypatch.setattr(locks, 'get_lock', fake_get_lock)
    monkeypatch.setattr(skypilot_config, 'reload_config', lambda: None)

    skypilot_config.safe_reload_config()

    assert captured.get('shared_lock') is True


def test_get_skypilot_config_lock_defaults_to_exclusive(monkeypatch) -> None:
    """Writers (the default) must take the lock EXCLUSIVELY."""
    from sky.utils import locks
    captured = {}

    def fake_get_lock(lock_id,
                      timeout=None,
                      lock_type=None,
                      poll_interval=None,
                      shared_lock=False):
        captured['shared_lock'] = shared_lock
        return _DummyLock()

    monkeypatch.setattr(locks, 'get_lock', fake_get_lock)

    skypilot_config.get_skypilot_config_lock()

    assert captured.get('shared_lock') is False


def test_valid_null_proxy_config(monkeypatch, tmp_path) -> None:
    """Test that the config is not loaded if the config file is empty."""
    with open(tmp_path / 'valid.yaml', 'w', encoding='utf-8') as f:
        f.write(f"""\
        aws:
            labels:
                mytag: myvalue
            ssh_proxy_command:
                eu-west-1: null
                us-east-1: null
            use_internal_ips: true
            vpc_name: abc

        jobs:
            controller:
                resources:
                    disk_size: 256
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'valid.yaml')
    skypilot_config.reload_config()
    proxy_config = skypilot_config.get_nested(
        ('aws', 'ssh_proxy_command', 'eu-west-1'), 'default')
    assert proxy_config is None, proxy_config


def test_invalid_field_config(monkeypatch, tmp_path) -> None:
    """Test that the config is not loaded if the config file contains unknown field."""
    config_path = tmp_path / 'invalid.yaml'
    config_path.open('w', encoding='utf-8').write(
        textwrap.dedent(f"""\
        aws:
            vpc_name: {VPC_NAME}
            not_a_field: 123
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'invalid.yaml')
    with pytest.raises(ValueError) as e:
        skypilot_config.reload_config()
    assert 'Invalid config YAML' in e.value.args[0]


def test_invalid_indent_config(monkeypatch, tmp_path) -> None:
    """Test that the config is not loaded if the config file is incorrectly indented."""
    config_path = tmp_path / 'invalid.yaml'
    config_path.open('w', encoding='utf-8').write(
        textwrap.dedent(f"""\
        jobs:
            controller:
                resources:
                cloud: gcp
                instance_type: n2-standard-4
                cpus: 4
                disk_size: 50
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'invalid.yaml')
    with pytest.raises(ValueError) as e:
        skypilot_config.reload_config()
    assert 'Invalid config YAML' in e.value.args[0]


def test_invalid_enum_config(monkeypatch, tmp_path) -> None:
    """Test that the config is not loaded if the config file contains an invalid enum value."""
    config_path = tmp_path / 'invalid.yaml'
    config_path.open('w', encoding='utf-8').write(
        textwrap.dedent(f"""\
        jobs:
            controller:
                resources:
                    cloud: notacloud
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'invalid.yaml')
    with pytest.raises(ValueError) as e:
        skypilot_config.reload_config()
    assert 'Invalid config YAML' in e.value.args[0]


@pytest.mark.parametrize('enforce_tags', [
    '[]',
    '[instance]',
    '[volume]',
    '[instance, volume]',
    '[volume, instance]',
])
def test_aws_enforce_tags_valid(monkeypatch, tmp_path, enforce_tags) -> None:
    config_path = tmp_path / 'valid.yaml'
    config_path.open('w', encoding='utf-8').write(
        textwrap.dedent(f"""\
        aws:
            enforce_tags: {enforce_tags}
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()
    assert skypilot_config.get_nested(('aws', 'enforce_tags'), None) is not None


@pytest.mark.parametrize(('enforce_tags', 'reason'), [
    ('[volume, volume]', 'duplicate'),
    ('[Volume]', 'wrong case'),
    ('[disk]', 'not a supported resource type'),
])
def test_aws_enforce_tags_invalid(monkeypatch, tmp_path, enforce_tags,
                                  reason) -> None:
    del reason  # Only for readable test ids.
    config_path = tmp_path / 'invalid.yaml'
    config_path.open('w', encoding='utf-8').write(
        textwrap.dedent(f"""\
        aws:
            enforce_tags: {enforce_tags}
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    with pytest.raises(ValueError) as e:
        skypilot_config.reload_config()
    assert 'Invalid config YAML' in e.value.args[0]


def test_gcp_vpc_name_validation(monkeypatch, tmp_path) -> None:
    """Test GCP vpc_name validation with valid and invalid pattern.

    This tests the schema changes where vpc_name was moved from _NETWORK_CONFIG_SCHEMA
    to provider-specific schemas and pattern validation was added for GCP vpc_name.
    """
    # Test valid vpc_name format
    for valid_vpc in ['my-vpc', 'project-id/my-vpc', 'project-123/vpc-456']:
        config_path = tmp_path / f'valid_{valid_vpc.replace("/", "_")}.yaml'
        config_path.open('w', encoding='utf-8').write(
            textwrap.dedent(f"""\
            gcp:
                vpc_name: {valid_vpc}
            """))
        monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
        # Should not raise an exception
        skypilot_config.reload_config()
        assert skypilot_config.get_nested(('gcp', 'vpc_name'),
                                          None) == valid_vpc

    # Test invalid vpc_name format with multiple slashes
    for invalid_vpc in [
            'UPPERCASE-VPC', 'project_id/my-vpc', 'invalid/path/format',
            '/missing-project', 'project-id/', 'project/vpc/extra'
    ]:
        config_path = tmp_path / f'invalid_{invalid_vpc.replace("/", "_")}.yaml'
        config_path.open('w', encoding='utf-8').write(
            textwrap.dedent(f"""\
            gcp:
                vpc_name: {invalid_vpc}
            """))
        monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
        with pytest.raises(ValueError) as e:
            skypilot_config.reload_config()
        assert 'Invalid config YAML' in e.value.args[0]


def test_valid_num_items_config(monkeypatch, tmp_path) -> None:
    """Test that the config is not loaded if the config file contains an invalid number of array items."""
    config_path = tmp_path / 'valid.yaml'
    config_path.open('w', encoding='utf-8').write(
        textwrap.dedent(f"""\
        gcp:
            specific_reservations:
                - projects/my-project/reservations/my-reservation
                - projects/my-project/reservations/my-reservation2
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'valid.yaml')
    skypilot_config.reload_config()


def test_config_get_set_nested(monkeypatch, tmp_path) -> None:
    """Test that set_nested(), get_nested() works."""

    # Load from a config file
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()
    # Check that the config is loaded with the expected values
    assert skypilot_config.loaded()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME
    assert skypilot_config.get_nested(('aws', 'disk_encrypted'), None)
    assert skypilot_config.get_nested(('aws', 'use_internal_ips'), None)
    assert skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                      None) == PROXY_COMMAND
    assert skypilot_config.get_nested(('gcp', 'vpc_name'), None) == VPC_NAME
    # Check set_nested() will copy the config dict and return a new dict
    new_config = skypilot_config.set_nested(('aws', 'ssh_proxy_command'),
                                            'new_value')
    assert new_config['aws']['ssh_proxy_command'] == 'new_value'
    assert skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                      None) == PROXY_COMMAND

    # Check that dumping the config to a file with the new None can be reloaded
    new_config2 = skypilot_config.set_nested(('aws', 'ssh_proxy_command'), None)
    new_config_path = tmp_path / 'new_config.yaml'
    yaml_utils.dump_yaml(new_config_path, new_config2)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', new_config_path)
    skypilot_config.reload_config()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME
    assert skypilot_config.get_nested(('aws', 'use_internal_ips'), None)
    assert skypilot_config.get_nested(
        ('aws', 'ssh_proxy_command'), None) is None
    assert skypilot_config.get_nested(('gcp', 'vpc_name'), None) == VPC_NAME
    assert skypilot_config.get_nested(('gcp', 'use_internal_ips'), None)

    # Check config with only partial keys still works
    new_config3 = copy.copy(new_config2)
    del new_config3['aws']['ssh_proxy_command']
    del new_config3['aws']['use_internal_ips']
    new_config_path = tmp_path / 'new_config3.yaml'
    yaml_utils.dump_yaml(new_config_path, new_config3)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', new_config_path)
    skypilot_config.reload_config()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME
    assert skypilot_config.get_nested(('aws', 'use_internal_ips'), None) is None
    assert skypilot_config.get_nested(
        ('aws', 'ssh_proxy_command'), None) is None
    # set_nested() should still work
    new_config4 = skypilot_config.set_nested(('aws', 'ssh_proxy_command'),
                                             'new_value')
    assert new_config4['aws']['ssh_proxy_command'] == 'new_value'
    assert skypilot_config.get_nested(
        ('aws', 'ssh_proxy_command'), None) is None


def test_config_with_env(monkeypatch, tmp_path) -> None:
    """Test that the config is loaded with environment variables."""
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, config_path)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'does_not_exist')
    skypilot_config.reload_config()
    assert skypilot_config.loaded()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME
    assert skypilot_config.get_nested(('aws', 'use_internal_ips'), None)
    assert skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                      None) == PROXY_COMMAND
    assert skypilot_config.get_nested(('gcp', 'vpc_name'), None) == VPC_NAME
    assert skypilot_config.get_nested(('gcp', 'use_internal_ips'), None)


def _stale_handle_error() -> OSError:
    return OSError(errno.ESTALE, os.strerror(errno.ESTALE))


def test_config_with_env_retries_a_stale_file_handle(monkeypatch,
                                                     tmp_path) -> None:
    """A stale handle (e.g. the file was replaced from another host on a
    shared filesystem) is retried instead of failing the reload."""
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, config_path)
    sleep = mock.MagicMock()
    monkeypatch.setattr(skypilot_config.time, 'sleep', sleep)
    real_parse = skypilot_config.parse_and_validate_config_file
    errors = [_stale_handle_error(), _stale_handle_error()]

    def parse_or_fail(path, **kwargs):
        if errors:
            raise errors.pop(0)
        return real_parse(path, **kwargs)

    parse = mock.MagicMock(side_effect=parse_or_fail)
    monkeypatch.setattr(skypilot_config, 'parse_and_validate_config_file',
                        parse)

    _reload_config()

    assert parse.call_count == 3
    assert sleep.call_count == 2
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME


def test_config_with_env_waits_for_a_replaced_file(monkeypatch,
                                                   tmp_path) -> None:
    """The file is briefly missing while it is being replaced.

    The retried miss must also leave sys.tracebacklimit alone: the
    no-traceback context used for the final missing-file error leaves it at
    0 once an exception escapes, which would hide the tracebacks of later,
    unrelated errors in the process.
    """
    config_path = tmp_path / 'config.yaml'
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, config_path)
    monkeypatch.delenv(env_options.Options.SHOW_DEBUG_INFO.env_key,
                       raising=False)
    monkeypatch.setattr(sys, 'tracebacklimit', 1000, raising=False)
    # The file appears during the first backoff.
    sleep = mock.MagicMock(
        side_effect=lambda _: _create_config_file(config_path))
    monkeypatch.setattr(skypilot_config.time, 'sleep', sleep)

    _reload_config()

    sleep.assert_called_once()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME
    assert sys.tracebacklimit == 1000


def test_config_with_env_persistent_stale_handle_raises(monkeypatch,
                                                        tmp_path) -> None:
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, config_path)
    monkeypatch.setattr(skypilot_config.time, 'sleep', mock.MagicMock())
    parse = mock.MagicMock(side_effect=_stale_handle_error())
    monkeypatch.setattr(skypilot_config, 'parse_and_validate_config_file',
                        parse)

    with pytest.raises(OSError) as exc_info:
        _reload_config()
    assert exc_info.value.errno == errno.ESTALE
    assert parse.call_count == skypilot_config._INTERNAL_CONFIG_READ_ATTEMPTS


def test_config_with_env_missing_file_still_raises(monkeypatch,
                                                   tmp_path) -> None:
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                       tmp_path / 'does_not_exist.yaml')
    sleep = mock.MagicMock()
    monkeypatch.setattr(skypilot_config.time, 'sleep', sleep)

    with pytest.raises(FileNotFoundError, match='does not exist'):
        _reload_config()
    assert (sleep.call_count == skypilot_config._INTERNAL_CONFIG_READ_ATTEMPTS -
            1)


def test_config_with_env_other_errors_are_not_retried(monkeypatch,
                                                      tmp_path) -> None:
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, config_path)
    sleep = mock.MagicMock()
    monkeypatch.setattr(skypilot_config.time, 'sleep', sleep)
    parse = mock.MagicMock(
        side_effect=PermissionError(errno.EACCES, os.strerror(errno.EACCES)))
    monkeypatch.setattr(skypilot_config, 'parse_and_validate_config_file',
                        parse)

    with pytest.raises(PermissionError):
        _reload_config()
    parse.assert_called_once()
    sleep.assert_not_called()


def test_invalid_override_config(monkeypatch, tmp_path) -> None:
    """Test that an invalid override config is rejected."""
    with pytest.raises(sky.exceptions.InvalidSkyPilotConfigError) as e:
        with skypilot_config.override_skypilot_config({
                'invalid_key': 'invalid_value',
        }):
            pass


def test_k8s_config_with_override(monkeypatch, tmp_path,
                                  enable_all_clouds) -> None:
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)

    skypilot_config.reload_config()
    task_path = tmp_path / 'task.yaml'
    _create_task_yaml_file(task_path)
    task = sky.Task.from_yaml(task_path)

    # Test Kubernetes overrides
    # Get cluster YAML
    cluster_name = 'test-kubernetes-config-with-override'
    task.set_resources_override({'cloud': sky.Kubernetes()})
    request_id = sky.launch(task, cluster_name=cluster_name, dryrun=True)
    sky.stream_and_get(request_id)
    cluster_yaml = shutil.move(
        pathlib.Path(f'~/.sky/generated/{cluster_name}.yml.tmp').expanduser(),
        tmp_path / (cluster_name + '.yml'))

    # Load the cluster YAML
    cluster_config = yaml_utils.read_yaml(cluster_yaml)
    head_node_type = cluster_config['head_node_type']
    cluster_pod_config = cluster_config['available_node_types'][head_node_type][
        'node_config']
    assert cluster_pod_config['metadata']['labels']['test-key'] == 'test-value'
    assert cluster_pod_config['metadata']['labels']['parent'] == 'skypilot'
    assert cluster_pod_config['metadata']['annotations']['abc'] == 'def'
    assert len(cluster_pod_config['spec']
               ['imagePullSecrets']) == 1 and cluster_pod_config['spec'][
                   'imagePullSecrets'][0]['name'] == 'my-secret-2'
    assert cluster_pod_config['spec']['runtimeClassName'] == 'nvidia'


def test_k8s_config_with_invalid_config(monkeypatch, tmp_path,
                                        enable_all_clouds) -> None:
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)

    _reload_config()
    task_path = tmp_path / 'task.yaml'
    _create_invalid_config_yaml_file(task_path)
    task = sky.Task.from_yaml(task_path)

    # Test Kubernetes pod_config invalid
    cluster_name = 'test_k8s_config_with_invalid_config'
    task.set_resources_override({'cloud': sky.Kubernetes()})
    exception_occurred = False
    try:
        request_id = sky.launch(task, cluster_name=cluster_name, dryrun=True)
        sky.stream_and_get(request_id)
    except sky.exceptions.ResourcesUnavailableError:
        exception_occurred = True
    assert exception_occurred


def test_gcp_config_with_override(monkeypatch, tmp_path,
                                  enable_all_clouds) -> None:
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)

    skypilot_config.reload_config()
    task_path = tmp_path / 'task.yaml'
    _create_task_yaml_file(task_path)
    task = sky.Task.from_yaml(task_path)

    # Test GCP overrides
    cluster_name = 'test-gcp-config-with-override'
    task.set_resources_override({'cloud': sky.GCP(), 'accelerators': 'L4'})
    request_id = sky.launch(task, cluster_name=cluster_name, dryrun=True)
    sky.stream_and_get(request_id)
    cluster_yaml = shutil.move(
        pathlib.Path(f'~/.sky/generated/{cluster_name}.yml.tmp').expanduser(),
        tmp_path / (cluster_name + '.yml'))

    # Load the cluster YAML
    cluster_config = yaml_utils.read_yaml(cluster_yaml)
    assert cluster_config['provider']['vpc_name'] == VPC_NAME
    assert '-v /tmp:/tmp' in cluster_config['docker'][
        'run_options'], cluster_config
    assert constants.DISABLE_GPU_ECC_COMMAND in cluster_config[
        'setup_commands'][0]
    head_node_type = cluster_config['head_node_type']
    cluster_node_config = cluster_config['available_node_types'][
        head_node_type]['node_config']
    assert cluster_node_config['managed-instance-group'][
        'run_duration'] == RUN_DURATION_OVERRIDE
    assert cluster_node_config['managed-instance-group'][
        'provision_timeout'] == PROVISION_TIMEOUT


def test_ssh_proxy_command_override_is_dropped(monkeypatch, tmp_path) -> None:
    """A client must not set `<cloud>.ssh_proxy_command`: it runs as a
    server-side SSH ProxyCommand during provisioning, so it is server-owned."""
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
            aws:
              ssh_proxy_command: ssh -W %h:%p server-bastion
            gcp:
              vpc_name: test-vpc
            """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()

    # A client override of the key is ignored; the server value stands.
    with skypilot_config.override_skypilot_config({
            'aws': {
                'ssh_proxy_command': 'touch /tmp/pwned'
            },
            'gcp': {
                'ssh_proxy_command': 'touch /tmp/pwned'
            }
    }):
        assert skypilot_config.get_effective_region_config(
            cloud='aws',
            region='us-east-1',
            keys=('ssh_proxy_command',),
            default_value=None) == 'ssh -W %h:%p server-bastion'
        # A cloud with no server-side value falls back to None, not the client.
        assert skypilot_config.get_effective_region_config(
            cloud='gcp',
            region='us-central1',
            keys=('ssh_proxy_command',),
            default_value=None) is None

    # A non-command override on the same cloud still applies.
    with skypilot_config.override_skypilot_config({
            'gcp': {
                'ssh_proxy_command': 'touch /tmp/pwned',
                'vpc_name': 'client-vpc'
            }
    }):
        assert skypilot_config.get_effective_region_config(
            cloud='gcp',
            region='us-central1',
            keys=('vpc_name',),
            default_value=None) == 'client-vpc'
        assert skypilot_config.get_effective_region_config(
            cloud='gcp',
            region='us-central1',
            keys=('ssh_proxy_command',),
            default_value=None) is None


def test_ssh_proxy_command_kept_for_controller_launch(monkeypatch,
                                                      tmp_path) -> None:
    """A jobs/serve controller launches through its local API server with the
    job config in SKYPILOT_CONFIG; the server loads it as its own config, so
    the job's ssh_proxy_command survives the client-override strip."""
    job_config = {
        'gcp': {
            'ssh_proxy_command': 'ssh -W %h:%p bastion'
        },
        # The controller's own cloud, restricted to the controller's regions.
        'aws': {
            'ssh_proxy_command': {
                'us-east-1': None
            }
        },
    }
    config_path = tmp_path / 'job_config.yaml'
    yaml_utils.dump_yaml(str(config_path), job_config)
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                       str(config_path))
    skypilot_config.reload_config()

    with skypilot_config.override_skypilot_config(copy.deepcopy(job_config)):
        assert skypilot_config.get_effective_region_config(
            cloud='gcp',
            region=None,
            keys=('ssh_proxy_command',),
            default_value=None) == 'ssh -W %h:%p bastion'
        assert skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                          None) == {
                                              'us-east-1': None
                                          }


def test_config_with_invalid_override(monkeypatch, tmp_path,
                                      enable_all_clouds) -> None:
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)

    skypilot_config.reload_config()

    task_config_yaml = textwrap.dedent(f"""\
        experimental:
            config_overrides:
                gcp:
                    vpc_name: abc
        resources:
            image_id: docker:ubuntu:latest

        setup: echo 'Setting up...'
        run: echo 'Running...'
        """)

    with pytest.raises(ValueError, match='Found unsupported') as e:
        task_path = tmp_path / 'task.yaml'
        task_path.write_text(task_config_yaml)
        sky.Task.from_yaml(task_path)


@mock.patch('sky.skypilot_config.to_dict',
            return_value=config_utils.Config({
                'api_server': 'http://example.com',
                'aws': {
                    'vpc_name': 'test-vpc',
                    'security_group': 'test-sg'
                },
                'gcp': {
                    'project_id': 'test-project'
                }
            }))
@mock.patch('sky.skylet.constants.SKIPPED_CLIENT_OVERRIDE_KEYS',
            [('aws', 'security_group')])
@mock.patch('sky.skypilot_config.loaded_config_path',
            return_value='/path/to/config.yaml')
@mock.patch('sky.sky_logging.logging_enabled', return_value=True)
@annotations.client_api
def test_get_override_skypilot_config_from_client(mock_to_dict, mock_logger,
                                                  mock_logging_enabled):
    with mock.patch('sky.skypilot_config.logger') as mock_logger:
        mock_logger.level = INFO
        # Call the function
        result = payloads.get_override_skypilot_config_from_client()

        # Verify api_server was removed
        assert 'api_server' not in result

        # Verify allowed keys remain
        assert result['aws']['vpc_name'] == 'test-vpc'
        assert result['gcp']['project_id'] == 'test-project'

        # Verify disallowed keys are not trimmed at client-side
        assert result['aws']['security_group'] == 'test-sg'


@annotations.client_api
def test_get_override_skypilot_config_from_client_get_latest_config(
        monkeypatch, tmp_path):
    """Test that get_override_skypilot_config_from_client returns the loaded config path."""
    old_path = tmp_path / 'old_config.yaml'
    old_path.write_text(
        textwrap.dedent(f"""\
        kubernetes:
            ports: loadbalancer
        """))
    new_path = tmp_path / 'new_config.yaml'
    new_path.write_text(
        textwrap.dedent(f"""\
        kubernetes:
            ports: ingress
        """))
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, str(old_path))
    skypilot_config.reload_config()
    result_old = payloads.get_override_skypilot_config_from_client()
    assert result_old['kubernetes']['ports'] == 'loadbalancer'
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, str(new_path))
    skypilot_config.reload_config()
    result_new = payloads.get_override_skypilot_config_from_client()
    assert result_new['kubernetes']['ports'] == 'ingress'


def test_override_skypilot_config(monkeypatch, tmp_path):
    """Test that override_skypilot_config properly restores config and cleans up."""
    os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    # Create original config file
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()

    # Store original values
    original_vpc = skypilot_config.get_nested(('aws', 'vpc_name'), None)
    original_proxy = skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                                None)

    # Create override config
    override_configs = {
        'aws': {
            'vpc_name': 'override-vpc',
            'ssh_proxy_command': 'override-command'
        }
    }

    # Use the context manager
    with skypilot_config.override_skypilot_config(override_configs):
        # Check values are overridden
        assert skypilot_config.get_nested(('aws', 'vpc_name'),
                                          None) == 'override-vpc'
        # ssh_proxy_command is server-owned, so its override is ignored.
        assert skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                          None) == original_proxy

    # Check values are restored
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == original_vpc
    assert skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                      None) == original_proxy

    # Test with None override_configs
    with skypilot_config.override_skypilot_config(None):
        assert skypilot_config.get_nested(('aws', 'vpc_name'),
                                          None) == original_vpc
        assert skypilot_config.get_nested(('aws', 'ssh_proxy_command'),
                                          None) == original_proxy


def test_override_skypilot_config_without_original_config(
        monkeypatch, tmp_path):
    """Test that override_skypilot_config works with empty original config."""
    os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    # Create original config file
    config_path = tmp_path / 'non_existent.yaml'
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH', config_path)
    skypilot_config.reload_config()
    assert not skypilot_config._get_loaded_config()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) is None

    # Test empty override_configs
    with skypilot_config.override_skypilot_config(None):
        assert skypilot_config.get_nested(('aws', 'vpc_name'), None) is None
        assert skypilot_config.get_nested(
            ('aws', 'ssh_proxy_command'), None) is None

        assert os.environ.get(skypilot_config.ENV_VAR_SKYPILOT_CONFIG) is None

    # Test with override_configs
    # Create override config
    override_configs = {
        'aws': {
            'vpc_name': 'override-vpc',
            'ssh_proxy_command': 'override-command'
        }
    }

    with skypilot_config.override_skypilot_config(override_configs):
        assert skypilot_config.get_nested(('aws', 'vpc_name'),
                                          None) == 'override-vpc'
        # ssh_proxy_command is server-owned; with no server value it stays None.
        assert skypilot_config.get_nested(
            ('aws', 'ssh_proxy_command'), None) is None

    # Check values are restored
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) is None
    assert skypilot_config.get_nested(
        ('aws', 'ssh_proxy_command'), None) is None
    assert os.environ.get(skypilot_config.ENV_VAR_SKYPILOT_CONFIG) is None
    assert not skypilot_config._get_loaded_config()


def test_set_loaded_config_path_empty_is_not_serialized_null():
    """An absent config path must be stored as None, not the string 'null'."""
    original = skypilot_config.loaded_config_path_serialized()
    try:
        skypilot_config._set_loaded_config_path(None)
        assert skypilot_config.loaded_config_path_serialized() is None
        assert skypilot_config._get_loaded_config_path() == []
    finally:
        skypilot_config._set_loaded_config_path_serialized(original)


def test_override_skypilot_config_with_null_config_path(monkeypatch, tmp_path):
    """override_skypilot_config tolerates a config path serialized as 'null'.

    A client with no config file (e.g. one whose config comes from the DB
    backend) can send the JSON string 'null' as its config path. json.loads()
    turns that into None, which used to be concatenated with a list.
    """
    os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    config_path = tmp_path / 'config.yaml'
    _create_config_file(config_path)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()

    override_configs = {'aws': {'vpc_name': 'override-vpc'}}
    with skypilot_config.override_skypilot_config(override_configs,
                                                  json.dumps(None)):
        assert skypilot_config.get_nested(('aws', 'vpc_name'),
                                          None) == 'override-vpc'
        loaded_paths = skypilot_config._get_loaded_config_path()
        assert isinstance(loaded_paths, list)
        assert str(config_path) in loaded_paths


def test_hierarchical_client_config(monkeypatch, tmp_path):
    """Test that hierarchical client config is loaded correctly."""
    # prepare a clean test environment
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, raising=False)
    monkeypatch.delenv(skypilot_config.ENV_VAR_PROJECT_CONFIG, raising=False)
    # test with default config files
    default_user_config_path = tmp_path / 'user_config.yaml'
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        default_user_config_path)
    default_user_config_path.write_text(
        textwrap.dedent(f"""\
            gcp:
                labels:
                    default-user-config: present
                    source: default-user-config
            """))
    project_config_path = tmp_path / 'project_config.yaml'
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        project_config_path)
    project_config_path.write_text(
        textwrap.dedent(f"""\
            gcp:
                labels:
                    default-project-config: present
                    source: default-project-config
            """))

    skypilot_config.reload_config()

    # Check the two configs are merged correctly with
    # project config overriding user config
    assert skypilot_config.get_nested(('gcp', 'labels', 'default-user-config'),
                                      None) == 'present'
    assert skypilot_config.get_nested(
        ('gcp', 'labels', 'default-project-config'), None) == 'present'
    assert skypilot_config.get_nested(('gcp', 'labels', 'source'),
                                      None) == 'default-project-config'

    # Test with env vars
    env_user_config_path = tmp_path / 'env_user_config.yaml'
    monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG,
                       str(env_user_config_path))
    env_user_config_path.write_text(
        textwrap.dedent(f"""\
            gcp:
                labels:
                    env-user-config: present
                    source: env-user-config
            """))
    env_project_config_path = tmp_path / 'env_project_config.yaml'
    monkeypatch.setenv(skypilot_config.ENV_VAR_PROJECT_CONFIG,
                       str(env_project_config_path))
    env_project_config_path.write_text(
        textwrap.dedent(f"""\
            gcp:
                labels:
                    env-project-config: present
                    source: env-project-config
            """))
    skypilot_config.reload_config()
    assert skypilot_config.get_nested(('gcp', 'labels', 'env-user-config'),
                                      None) == 'present'
    assert skypilot_config.get_nested(('gcp', 'labels', 'env-project-config'),
                                      None) == 'present'
    assert skypilot_config.get_nested(('gcp', 'labels', 'source'),
                                      None) == 'env-project-config'
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG)
    monkeypatch.delenv(skypilot_config.ENV_VAR_PROJECT_CONFIG)

    skypilot_config.reload_config()
    assert skypilot_config.get_nested(('gcp', 'labels', 'source'),
                                      None) == 'default-project-config'

    # test with missing default config files
    non_existent_config_path = tmp_path / 'non_existent.yaml'
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        non_existent_config_path)
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        non_existent_config_path)
    skypilot_config.reload_config()
    assert not skypilot_config._get_loaded_config()

    # if config files specified by env vars are missing,
    # error out
    monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG,
                       str(non_existent_config_path))
    with pytest.raises(FileNotFoundError):
        skypilot_config.reload_config()
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG)
    skypilot_config.reload_config()

    monkeypatch.setenv(skypilot_config.ENV_VAR_PROJECT_CONFIG,
                       str(non_existent_config_path))
    with pytest.raises(FileNotFoundError):
        skypilot_config.reload_config()
    monkeypatch.delenv(skypilot_config.ENV_VAR_PROJECT_CONFIG)
    skypilot_config.reload_config()

    # test merging lists
    # this test is to document the existing behavior, not
    # necessarily to enforce the desired behavior.
    env_user_config_path = tmp_path / 'env_user_config.yaml'
    monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG,
                       str(env_user_config_path))
    env_user_config_path.write_text(
        textwrap.dedent(f"""\
            allowed_clouds:
                - aws
                - gcp
            """))
    env_project_config_path = tmp_path / 'env_project_config.yaml'
    monkeypatch.setenv(skypilot_config.ENV_VAR_PROJECT_CONFIG,
                       str(env_project_config_path))
    env_project_config_path.write_text(
        textwrap.dedent(f"""\
            allowed_clouds:
                - azure
                - kubernetes
            """))
    skypilot_config.reload_config()
    # latest wins, no merging two lists
    assert skypilot_config.get_nested(('allowed_clouds',),
                                      None) == ['azure', 'kubernetes']


def test_parse_dotlist():
    dotlist = ['key1=value1', 'key2']
    with pytest.raises(ValueError, match='Invalid config override'):
        skypilot_config._parse_dotlist(dotlist)

    dotlist = ['key1=value1', 'key2=']
    with pytest.raises(ValueError, match='Invalid config override'):
        skypilot_config._parse_dotlist(dotlist)

    # test parsing multiple parameters
    dotlist = ['key1=value1', 'key2=value2']
    config = skypilot_config._parse_dotlist(dotlist)
    assert config.get_nested(('key1',), None) == 'value1'
    assert config.get_nested(('key2',), None) == 'value2'

    # test parsing nested parameters
    dotlist = ['key1.key2=value1']
    config = skypilot_config._parse_dotlist(dotlist)
    assert config.get_nested(('key1', 'key2'), None) == 'value1'

    # test parsing list parameters
    dotlist = ['key1=[1,2,3]']
    config = skypilot_config._parse_dotlist(dotlist)
    assert config.get_nested(('key1',), None) == [1, 2, 3]

    # test parsing map parameters
    dotlist = ['key1.key2={"key3": "value3"}']
    config = skypilot_config._parse_dotlist(dotlist)
    assert config.get_nested(('key1', 'key2', 'key3'), None) == 'value3'

    # test parsing complex parameters
    dotlist = ['key1.key2={"key3": [1,2,3], "key4": {"key5": "value5"}}']
    config = skypilot_config._parse_dotlist(dotlist)
    assert config.get_nested(('key1', 'key2', 'key3'), None) == [1, 2, 3]
    assert config.get_nested(('key1', 'key2', 'key4', 'key5'), None) == 'value5'

    # test parsing values with special characters
    dotlist = ['key1="a,b,c=d"']
    config = skypilot_config._parse_dotlist(dotlist)
    assert config.get_nested(('key1',), None) == 'a,b,c=d'


@mock.patch('sky.skylet.constants.SKIPPED_CLIENT_OVERRIDE_KEYS',
            [('aws', 'vpc_name')])
def test_override_skypilot_config_with_disallowed_keys(monkeypatch, tmp_path):
    """Test override_skypilot_config with disallowed keys."""
    with mock.patch('sky.skypilot_config.logger') as mock_logger:
        mock_logger.getEffectiveLevel.return_value = INFO
        os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
        # Create original config file
        config_path = tmp_path / 'config.yaml'
        _create_config_file(config_path)
        monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
        skypilot_config.safe_reload_config()

        same_configs = {'aws': {'vpc_name': f'{VPC_NAME}',}}
        with skypilot_config.override_skypilot_config(same_configs):
            # No warning should be logged when the override config
            # is the same as the original config
            mock_logger.warning.assert_not_called()

        override_configs = {'aws': {'vpc_name': 'override-vpc',}}
        with skypilot_config.override_skypilot_config(override_configs):
            # Warning should be logged when the override config
            # is different from the original config
            mock_logger.warning.assert_called_once_with(
                'The following keys (["aws.vpc_name"]) have different '
                'values in the client SkyPilot config with the server and will '
                'be ignored. Remove these keys to disable this warning. If you '
                'want to specify it, please modify it on server side or contact '
                'your administrator.')


def test_client_cannot_override_workspace_read_access(monkeypatch, tmp_path):
    """A client override must not make private workspaces readable."""
    os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
        workspaces:
            team-b:
                private: true
                allowed_users: [bob]
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.safe_reload_config()

    with skypilot_config.override_skypilot_config(
        {'workspace_config': {
            'read_access': 'all'
        }}):
        assert skypilot_config.get_nested(
            ('workspace_config', 'read_access'), None) is None


def test_client_cannot_enable_event_callbacks(monkeypatch, tmp_path):
    """A client override must not enable managed-job event callbacks."""
    os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
        jobs:
            allow_event_callback: false
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.safe_reload_config()

    with skypilot_config.override_skypilot_config(
        {'jobs': {
            'allow_event_callback': True
        }}):
        assert skypilot_config.get_nested(
            ('jobs', 'allow_event_callback'), None) is False


def test_client_cannot_override_admin_policy(monkeypatch, tmp_path):
    """A client override must not replace the server's admin policy."""
    os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
        admin_policy: server_policy.ServerPolicy
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.safe_reload_config()

    with skypilot_config.override_skypilot_config(
        {'admin_policy': 'client_policy.ClientPolicy'}):
        # The server's admin policy is kept; the client override is ignored.
        assert skypilot_config.get_nested(('admin_policy',),
                                          None) == 'server_policy.ServerPolicy'


def test_client_cannot_override_logs(monkeypatch, tmp_path):
    """A client override must not redirect where the server ships its logs."""
    os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
        logs:
            store: gcp
        """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.safe_reload_config()

    with skypilot_config.override_skypilot_config({'logs': {'store': 'aws'}}):
        assert skypilot_config.get_nested(('logs', 'store'), None) == 'gcp'


def test_hierarchical_server_config(monkeypatch, tmp_path):
    """Test that hierarchical server config is loaded correctly."""
    # prepare a clean test environment
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, raising=False)
    monkeypatch.delenv(skypilot_config.ENV_VAR_PROJECT_CONFIG, raising=False)
    # set the environment variable to indicate that the current process is
    # running as a server.
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, 'true')

    # test with default config files
    default_server_config_path = tmp_path / 'server_config.yaml'
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        default_server_config_path)
    default_server_config_path.write_text(
        textwrap.dedent(f"""\
            aws:
                labels:
                    default-server-config: present
            """))
    skypilot_config.reload_config()
    assert skypilot_config.get_nested(
        ('aws', 'labels', 'default-server-config'), None) == 'present'

    # test with env vars
    env_server_config_path = tmp_path / 'env_server_config.yaml'
    monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG,
                       str(env_server_config_path))
    env_server_config_path.write_text(
        textwrap.dedent(f"""\
            aws:
                labels:
                    env-server-config: present
            """))
    skypilot_config.reload_config()
    assert skypilot_config.get_nested(('aws', 'labels', 'env-server-config'),
                                      None) == 'present'
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG)

    skypilot_config.reload_config()
    assert skypilot_config.get_nested(
        ('aws', 'labels', 'default-server-config'), None) == 'present'

    # test the server config is not affected by the client config files
    env_project_config_path = tmp_path / 'env_project_config.yaml'
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        env_project_config_path)
    env_project_config_path.write_text(
        textwrap.dedent(f"""\
            gcp:
                labels:
                    env-project-config: present
            """))
    skypilot_config.reload_config()
    assert skypilot_config.get_nested(
        ('gcp', 'labels', 'env-user-config'), None) is None
    assert skypilot_config.get_nested(
        ('gcp', 'labels', 'env-project-config'), None) is None


def test_config_save_validator(monkeypatch, tmp_path):
    """Validators run before persisting and can veto the config save."""
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, raising=False)
    monkeypatch.delenv(skypilot_config.ENV_VAR_PROJECT_CONFIG, raising=False)
    # Isolate the validator registry so the test does not leak global state.
    monkeypatch.setattr(skypilot_config, '_CONFIG_SAVE_VALIDATORS', [])

    config_path = str(tmp_path / 'server_config.yaml')
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    with open(config_path, 'w', encoding='utf-8') as f:
        f.write(
            textwrap.dedent("""\
                aws:
                    labels:
                        original: present
                """))
    skypilot_config.reload_config()

    new_config = skypilot_config.to_dict()
    new_config.set_nested(('aws', 'labels', 'added'), 'yes')

    # A validator that vetoes by raising blocks the save.
    calls = []

    def vetoing_validator(current, incoming):
        calls.append((copy.deepcopy(current), copy.deepcopy(incoming)))
        raise ValueError('rejected config change')

    skypilot_config.register_config_save_validator(vetoing_validator)

    with pytest.raises(ValueError, match='rejected config change'):
        skypilot_config.update_api_server_config_no_lock(new_config)

    # The validator saw the currently-persisted config and the incoming
    # config, and the on-disk config is unchanged.
    assert len(calls) == 1
    seen_current, seen_incoming = calls[0]
    assert seen_current.get_nested(('aws', 'labels', 'added'), None) is None
    assert seen_incoming.get_nested(('aws', 'labels', 'added'), None) == 'yes'
    assert yaml_utils.read_yaml(config_path) == {
        'aws': {
            'labels': {
                'original': 'present'
            }
        }
    }

    # A validator that passes lets the save through.
    monkeypatch.setattr(skypilot_config, '_CONFIG_SAVE_VALIDATORS', [])
    passed = []

    def passing_validator(current, incoming):
        del current, incoming
        passed.append(True)

    skypilot_config.register_config_save_validator(passing_validator)
    skypilot_config.update_api_server_config_no_lock(new_config)
    assert passed == [True]
    assert yaml_utils.read_yaml(config_path) == {
        'aws': {
            'labels': {
                'original': 'present',
                'added': 'yes'
            }
        }
    }

    # Registration is idempotent.
    skypilot_config.register_config_save_validator(passing_validator)
    assert skypilot_config._CONFIG_SAVE_VALIDATORS.count(passing_validator) == 1


def test_config_post_save_hook(monkeypatch, tmp_path):
    """Post-save hooks receive the old config, new config, and the user."""
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, raising=False)
    monkeypatch.delenv(skypilot_config.ENV_VAR_PROJECT_CONFIG, raising=False)
    # Isolate the hook registries so the test does not leak global state.
    monkeypatch.setattr(skypilot_config, '_CONFIG_POST_SAVE_HOOKS', [])
    monkeypatch.setattr(skypilot_config, '_CONFIG_SAVE_VALIDATORS', [])
    monkeypatch.setattr(skypilot_config, '_CONFIG_UPDATE_HOOKS', [])

    config_path = str(tmp_path / 'server_config.yaml')
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    with open(config_path, 'w', encoding='utf-8') as f:
        f.write(
            textwrap.dedent("""\
                aws:
                    labels:
                        original: present
                """))
    skypilot_config.reload_config()

    new_config = skypilot_config.to_dict()
    new_config.set_nested(('aws', 'labels', 'added'), 'yes')

    calls = []

    def post_save_hook(old, new, user):
        calls.append((copy.deepcopy(old), copy.deepcopy(new), user))
        # A raising hook must not fail the save.
        raise RuntimeError('hook exploded')

    skypilot_config.register_config_post_save_hook(post_save_hook)
    skypilot_config.update_api_server_config_no_lock(new_config)

    # The save went through despite the raising hook.
    assert yaml_utils.read_yaml(config_path) == {
        'aws': {
            'labels': {
                'original': 'present',
                'added': 'yes'
            }
        }
    }
    assert len(calls) == 1
    seen_old, seen_new, seen_user = calls[0]
    assert seen_old.get_nested(('aws', 'labels', 'added'), None) is None
    assert seen_old.get_nested(('aws', 'labels', 'original'), None) == 'present'
    assert seen_new.get_nested(('aws', 'labels', 'added'), None) == 'yes'
    assert seen_user is not None
    assert seen_user.id

    # Each hook receives its own copies: mutating them affects neither the
    # loaded config nor the configs seen by subsequent hooks.
    observed = []

    def mutating_hook(old, new, user):
        del user
        old.set_nested(('aws', 'labels', 'mutated_old'), 'yes')
        new.set_nested(('aws', 'labels', 'mutated'), 'yes')

    def observing_hook(old, new, user):
        del user
        observed.append((old.get_nested(('aws', 'labels', 'mutated_old'), None),
                         new.get_nested(('aws', 'labels', 'mutated'), None)))

    monkeypatch.setattr(skypilot_config, '_CONFIG_POST_SAVE_HOOKS', [])
    skypilot_config.register_config_post_save_hook(mutating_hook)
    skypilot_config.register_config_post_save_hook(observing_hook)
    skypilot_config.update_api_server_config_no_lock(new_config)
    assert skypilot_config.get_nested(
        ('aws', 'labels', 'mutated'), None) is None
    assert observed == [(None, None)]

    # Registration is idempotent.
    skypilot_config.register_config_post_save_hook(mutating_hook)
    assert skypilot_config._CONFIG_POST_SAVE_HOOKS.count(mutating_hook) == 1


def test_kubernetes_context_configs(monkeypatch, tmp_path) -> None:
    """Test that the nested config works."""
    from sky.provision.kubernetes import utils as kubernetes_utils
    with open(tmp_path / 'context_configs.yaml', 'w', encoding='utf-8') as f:
        f.write(f"""\
        kubernetes:
            pod_config:
                metadata:
                    labels:
                        label1: value1
            context_configs:
                contextA:
                    pod_config:
                        metadata:
                            labels:
                                label2: value2
                    autoscaler: gke
                contextB:
                    provision_timeout: 60
            autoscaler: generic
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'context_configs.yaml')
    skypilot_config.reload_config()

    # test autoscaler property
    context_a_autoscaler = skypilot_config.get_effective_region_config(
        cloud='kubernetes', region='contextA', keys=('autoscaler',))
    assert context_a_autoscaler == 'gke'
    context_b_autoscaler = skypilot_config.get_effective_region_config(
        cloud='kubernetes', region='contextB', keys=('autoscaler',))
    assert context_b_autoscaler == 'generic'

    # test provision_timeout property
    context_a_provision_timeout = skypilot_config.get_effective_region_config(
        cloud='kubernetes',
        region='contextA',
        keys=('provision_timeout',),
        default_value=10)
    assert context_a_provision_timeout == 10
    context_b_provision_timeout = skypilot_config.get_effective_region_config(
        cloud='kubernetes', region='contextB', keys=('provision_timeout',))
    assert context_b_provision_timeout == 60

    # test pod_config property
    context_a_pod_config = skypilot_config.get_effective_region_config(
        cloud='kubernetes', region='contextA', keys=('pod_config',))
    assert context_a_pod_config == {
        'metadata': {
            'labels': {
                'label1': 'value1',
                'label2': 'value2'
            }
        }
    }
    context_b_pod_config = skypilot_config.get_effective_region_config(
        cloud='kubernetes', region='contextB', keys=('pod_config',))
    assert context_b_pod_config == {
        'metadata': {
            'labels': {
                'label1': 'value1'
            }
        }
    }

    contexts = kubernetes_utils.get_custom_config_k8s_contexts()
    assert len(contexts) == 2
    assert contexts[0] == 'contextA'
    assert contexts[1] == 'contextB'


def test_kubernetes_context_configs_mutation(monkeypatch, tmp_path) -> None:
    """Test that the nested config works when part of the config is mutated."""
    from sky.provision.kubernetes import utils as kubernetes_utils
    with open(tmp_path / 'context_configs.yaml', 'w', encoding='utf-8') as f:
        f.write(f"""\
        kubernetes:
            custom_metadata:
                labels:
                    global_label: global_value
            context_configs:
                contextA:
                    custom_metadata:
                        labels:
                            contextA_label: contextA_value
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'context_configs.yaml')
    skypilot_config.reload_config()

    # test custom_metadata property
    context_a_custom_metadata = skypilot_config.get_effective_region_config(
        cloud='kubernetes', region='contextA', keys=('custom_metadata',))
    assert context_a_custom_metadata == {
        'labels': {
            'global_label': 'global_value',
            'contextA_label': 'contextA_value'
        }
    }

    # mutate per-context config and check if it's updated
    context_a_custom_labels = skypilot_config.get_nested(
        ('kubernetes', 'context_configs', 'contextA', 'custom_metadata',
         'labels'), {})
    context_a_custom_labels['contextA_label'] = 'contextA_value_updated'
    mutated_config = skypilot_config.set_nested(
        ('kubernetes', 'context_configs', 'contextA', 'custom_metadata',
         'labels'), context_a_custom_labels)

    context_a_custom_metadata = config_utils.get_cloud_config_value_from_dict(
        dict_config=mutated_config,
        cloud='kubernetes',
        region='contextA',
        keys=('custom_metadata',))
    assert context_a_custom_metadata == {
        'labels': {
            'global_label': 'global_value',
            'contextA_label': 'contextA_value_updated'
        }
    }

    # mutate global config and check if it's updated
    global_custom_labels = skypilot_config.get_nested(
        ('kubernetes', 'custom_metadata', 'labels'), {})
    global_custom_labels['global_label'] = 'global_value_updated'
    mutated_config = skypilot_config.set_nested(
        ('kubernetes', 'custom_metadata', 'labels'), global_custom_labels)
    context_a_custom_metadata = config_utils.get_cloud_config_value_from_dict(
        dict_config=mutated_config,
        cloud='kubernetes',
        region='contextA',
        keys=('custom_metadata',))
    assert context_a_custom_metadata == {
        'labels': {
            'global_label': 'global_value_updated',
            'contextA_label': 'contextA_value'
        }
    }

    # mutate label defined by global config in per-context config
    context_a_custom_labels = skypilot_config.get_nested(
        ('kubernetes', 'context_configs', 'contextA', 'custom_metadata',
         'labels'), {})
    context_a_custom_labels['global_label'] = 'global_value_contextA_specific'
    mutated_config = skypilot_config.set_nested(
        ('kubernetes', 'context_configs', 'contextA', 'custom_metadata',
         'labels'), context_a_custom_labels)
    context_a_custom_metadata = config_utils.get_cloud_config_value_from_dict(
        dict_config=mutated_config,
        cloud='kubernetes',
        region='contextA',
        keys=('custom_metadata',))
    assert context_a_custom_metadata == {
        'labels': {
            'global_label': 'global_value_contextA_specific',
            'contextA_label': 'contextA_value'
        }
    }


def test_standardized_region_configs(monkeypatch, tmp_path) -> None:
    """Test that nested per-region standardized config works

    Current clouds: Nebius, OCI"""
    from sky.provision.kubernetes import utils as kubernetes_utils
    with open(tmp_path / 'region_configs.yaml', 'w', encoding='utf-8') as f:
        f.write(f"""\
        nebius:
            use_internal_ips: true
            ssh_proxy_command:
                eu-north1: ssh -W %h:%p user@host
            region_configs:
                eu-north1:
                    project_id: project-e00
                    fabric: fabric-3
                eu-west1:
                    project_id: project-e01
                    fabric: fabric-5
                    filesystems:
                        - filesystem_id: computefilesystem-e00aaaaa01bbbbbbbb
                          mount_path: /mnt/fsnew
                          attach_mode: READ_WRITE
                        - filesystem_id: computefilesystem-e00ccccc02dddddddd
                          mount_path: /mnt/fsnew2
                          attach_mode: READ_ONLY

        oci:
            region_configs:
                default:
                    vcn_ocid: vcn_ocid_default
                    vcn_subnet: vcn_subnet_default
                ap-seoul-1:
                    vcn_ocid: vcn_ocid1
                    vcn_subnet: vcn_subnet1
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'region_configs.yaml')
    skypilot_config.reload_config()

    # nebius: test project_id property
    eu_n1_proj = skypilot_config.get_effective_region_config(
        cloud='nebius', region='eu-north1', keys=('project_id',))
    assert eu_n1_proj == 'project-e00'
    eu_w1_proj = skypilot_config.get_effective_region_config(
        cloud='nebius', region='eu-west1', keys=('project_id',))
    assert eu_w1_proj == 'project-e01'

    # nebius: test fabric property
    eu_n1_fabric = skypilot_config.get_effective_region_config(
        cloud='nebius', region='eu-north1', keys=('fabric',))
    assert eu_n1_fabric == 'fabric-3'
    eu_w1_fabric = skypilot_config.get_effective_region_config(
        cloud='nebius', region='eu-west1', keys=('fabric',))
    assert eu_w1_fabric == 'fabric-5'

    # nebius: test use_internal_ips property
    eu_n1_ip = skypilot_config.get_effective_region_config(
        cloud='nebius', region='eu-north1', keys=('use_internal_ips',))
    assert eu_n1_ip == True
    eu_w1_ip = skypilot_config.get_effective_region_config(
        cloud='nebius', region='eu-west1', keys=('use_internal_ips',))
    assert eu_w1_ip == True
    generic = skypilot_config.get_effective_region_config(
        cloud='nebius', region=None, keys=('use_internal_ips',))
    assert generic == True

    # nebius: test ssh_proxy_command defaults
    ssh_proxy = skypilot_config.get_effective_region_config(
        cloud='nebius', region=None, keys=('ssh_proxy_command',))
    assert ssh_proxy['eu-north1'] == 'ssh -W %h:%p user@host'
    assert 'eu-west1' not in ssh_proxy

    # nebius: test filesystems
    no_filesystem = skypilot_config.get_effective_region_config(
        cloud='nebius',
        region='eu-north1',
        keys=('filesystems',),
        default_value=[])
    assert len(no_filesystem) == 0

    filesystems = skypilot_config.get_effective_region_config(
        cloud='nebius',
        region='eu-west1',
        keys=('filesystems',),
        default_value=[])
    assert len(filesystems) == 2

    # oci: test general
    vcn_ocid = skypilot_config.get_effective_region_config(cloud='oci',
                                                           region='default',
                                                           keys=('vcn_ocid',),
                                                           default_value=None)
    assert vcn_ocid == 'vcn_ocid_default'

    vcn_ocid = skypilot_config.get_effective_region_config(cloud='oci',
                                                           region='ap-seoul-1',
                                                           keys=('vcn_ocid',),
                                                           default_value=None)
    assert vcn_ocid == 'vcn_ocid1'

    vcn_ocid = skypilot_config.get_effective_region_config(
        cloud='oci',
        region='not_valid_region',
        keys=('vcn_ocid',),
        default_value=None)
    assert vcn_ocid is None


def test_kubernetes_kueue_configs(monkeypatch, tmp_path) -> None:
    """Test that the nested config works."""
    from sky.provision.kubernetes import utils as kubernetes_utils
    with open(tmp_path / 'context_configs.yaml', 'w', encoding='utf-8') as f:
        f.write(f"""\
        kubernetes:
            kueue:
                local_queue_name: default-queue
            context_configs:
                contextA:
                    kueue:
                        local_queue_name: contextA-queue
                contextB:
                    kueue:
                        local_queue_name: contextB-queue
        workspaces:
            workspaceA:
                kubernetes:
                    kueue:
                        local_queue_name: workspaceA-queue
                    context_configs:
                        contextA:
                            kueue:
                                local_queue_name: workspaceA-contextA-queue
            workspaceB:
                kubernetes:
                    context_configs:
                        contextA:
                            kueue:
                                local_queue_name: workspaceB-contextA-queue
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'context_configs.yaml')
    skypilot_config.reload_config()

    # default workspace
    default_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        region=None,
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='default')
    assert default_queue == 'default-queue'
    contextA_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        region='contextA',
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='default')
    assert contextA_queue == 'contextA-queue'
    contextB_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        region='contextB',
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='default')
    assert contextB_queue == 'contextB-queue'

    # workspace A
    workspaceA_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='workspaceA')
    assert workspaceA_queue == 'workspaceA-queue'
    workspaceA_contextA_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        region='contextA',
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='workspaceA')
    assert workspaceA_contextA_queue == 'workspaceA-contextA-queue'
    # fall back to workspace default
    workspaceA_contextB_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        region='contextB',
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='workspaceA')
    assert workspaceA_contextB_queue == 'workspaceA-queue'

    # workspace B
    # fall back to non-workspaced default
    workspaceB_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='workspaceB')
    assert workspaceB_queue == 'default-queue'
    workspaceB_contextA_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        region='contextA',
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='workspaceB')
    assert workspaceB_contextA_queue == 'workspaceB-contextA-queue'
    # fall back to non-workspaced context B
    workspaceB_contextB_queue = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        region='contextB',
        keys=('kueue', 'local_queue_name'),
        default_value=None,
        workspace='workspaceB')
    assert workspaceB_contextB_queue == 'contextB-queue'

    contexts = kubernetes_utils.get_custom_config_k8s_contexts()
    assert len(contexts) == 2
    assert contexts[0] == 'contextA'
    assert contexts[1] == 'contextB'


def test_get_effective_queue_name(monkeypatch, tmp_path) -> None:
    """`quota.queue` is accepted as an alias of `kueue.local_queue_name`."""
    with open(tmp_path / 'quota_queue.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            quota:
                queue: default-queue-via-quota
            context_configs:
                contextA:
                    quota:
                        queue: contextA-queue-via-quota
                contextB:
                    kueue:
                        local_queue_name: contextB-queue-via-kueue
                contextC:
                    # Both set: quota.queue wins at the same scope.
                    quota:
                        queue: contextC-queue-via-quota
                    kueue:
                        local_queue_name: contextC-queue-via-kueue
        workspaces:
            workspaceA:
                kubernetes:
                    quota:
                        queue: workspaceA-queue-via-quota
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'quota_queue.yaml')
    skypilot_config.reload_config()

    # Cloud-level `quota.queue`.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes', workspace='default') == 'default-queue-via-quota'
    # Context-level `quota.queue`.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes', region='contextA',
        workspace='default') == 'contextA-queue-via-quota'
    # Context-level `kueue.local_queue_name` still works.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes', region='contextB',
        workspace='default') == 'contextB-queue-via-kueue'
    # When both are set at the same scope, `quota.queue` wins.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes', region='contextC',
        workspace='default') == 'contextC-queue-via-quota'
    # Workspace-level `quota.queue`.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes',
        workspace='workspaceA') == 'workspaceA-queue-via-quota'


def test_get_effective_kai_value(monkeypatch, tmp_path) -> None:
    """`kubernetes.kai` resolves workspace > global, context > cloud."""
    with open(tmp_path / 'kai.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            kai:
                queue: global-queue
                preemptibility: preemptible
            context_configs:
                contextA:
                    kai:
                        queue: contextA-queue
        workspaces:
            workspaceA:
                kubernetes:
                    kai:
                        queue: workspaceA-queue
                    context_configs:
                        contextA:
                            kai:
                                queue: workspaceA-contextA-queue
            workspaceB:
                kubernetes:
                    namespace: workspaceB-namespace
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'kai.yaml')
    skypilot_config.reload_config()

    assert skypilot_config.get_effective_kai_value(
        'queue', workspace='default') == 'global-queue'
    assert skypilot_config.get_effective_kai_value(
        'queue', region='contextA', workspace='default') == 'contextA-queue'
    assert skypilot_config.get_effective_kai_value(
        'queue', region='contextB', workspace='default') == 'global-queue'
    assert skypilot_config.get_effective_kai_value(
        'queue', workspace='workspaceA') == 'workspaceA-queue'
    # Keys resolve independently: the workspace sets no preemptibility.
    assert skypilot_config.get_effective_kai_value(
        'preemptibility', workspace='workspaceA') == 'preemptible'
    task_queue = {'kubernetes': {'kai': {'queue': 'task-queue'}}}
    assert skypilot_config.get_effective_kai_value(
        'queue', workspace='workspaceA',
        override_configs=task_queue) == 'task-queue'
    # A task cannot override a context's queue, so a workspace that sets
    # one pins its members to it.
    assert skypilot_config.get_effective_kai_value(
        'queue',
        region='contextA',
        workspace='workspaceA',
        override_configs=task_queue) == 'workspaceA-contextA-queue'
    # A global context's queue beats the task's only while the task's
    # workspace is not listed: a listed one's scope, which the task overrides,
    # is resolved before the global config.
    assert skypilot_config.get_effective_kai_value(
        'queue',
        region='contextA',
        workspace='default',
        override_configs=task_queue) == 'contextA-queue'
    assert skypilot_config.get_effective_kai_value(
        'queue',
        region='contextA',
        workspace='workspaceB',
        override_configs=task_queue) == 'task-queue'


def test_get_effective_queue_name_workspace_override(monkeypatch,
                                                     tmp_path) -> None:
    """Cloud-level `override_configs` must apply inside workspace scope.

    Regression test for a bug where `get_effective_queue_name` prefixed
    the workspace path onto the lookup keys, so `override_configs` (which
    mirror the cloud-level config schema and do not carry a `workspaces`
    section) never took effect when the active workspace had its own
    queue setting.
    """
    with open(tmp_path / 'ws_override.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            kueue:
                local_queue_name: global-queue
        workspaces:
            workspaceA:
                kubernetes:
                    kueue:
                        local_queue_name: workspaceA-queue
                    context_configs:
                        contextA:
                            kueue:
                                local_queue_name: workspaceA-contextA-queue
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'ws_override.yaml')
    skypilot_config.reload_config()

    cloud_level_override = {
        'kubernetes': {
            'kueue': {
                'local_queue_name': 'override-queue'
            }
        }
    }

    # Baseline: without override, the workspace's cloud-level value wins.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes', workspace='workspaceA') == 'workspaceA-queue'

    # Bug scenario: cloud-level override (no `workspaces` section) should
    # replace the workspace's cloud-level value. Previously the override
    # was merged at config-root depth and silently ignored.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes',
        workspace='workspaceA',
        override_configs=cloud_level_override) == 'override-queue'

    # Alias spelling in the override still overrides the legacy spelling
    # at workspace scope.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes',
        workspace='workspaceA',
        override_configs={
            'kubernetes': {
                'quota': {
                    'queue': 'override-quota-q'
                }
            }
        }) == 'override-quota-q'

    # Context-level value at the workspace scope still wins over a
    # cloud-level override, because per-context is a more specific scope.
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes',
        region='contextA',
        workspace='workspaceA',
        override_configs=cloud_level_override) == 'workspaceA-contextA-queue'

    # Override still applies when falling back to the global scope
    # (workspace does not override the key).
    assert skypilot_config.get_effective_queue_name(
        cloud='kubernetes',
        workspace='nonexistent-ws',
        override_configs=cloud_level_override) == 'override-queue'


def test_get_effective_namespace(monkeypatch, tmp_path) -> None:
    """Full precedence matrix across all four resolver layers."""
    with open(tmp_path / 'namespace.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            namespace: global-default-namespace
            context_configs:
                contextA:
                    namespace: contextA-global-namespace
                contextB:
                    # No namespace set; falls through to `kubernetes.namespace`.
                    kueue:
                        local_queue_name: contextB-queue
        workspaces:
            workspaceA:
                kubernetes:
                    context_configs:
                        contextA:
                            namespace: workspaceA-contextA-namespace
                        contextB:
                            namespace: workspaceA-contextB-namespace
            workspaceB:
                kubernetes:
                    # Workspace declared but sets no namespace overrides.
                    allowed_contexts: ['contextA']
            workspaceC:
                kubernetes:
                    # Workspace-level shorthand; no per-context override.
                    namespace: workspaceC-shorthand-namespace
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'namespace.yaml')
    skypilot_config.reload_config()

    # Layer 1: workspace per-context wins over every lower layer.
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', region='contextA',
        workspace='workspaceA') == 'workspaceA-contextA-namespace'
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', region='contextB',
        workspace='workspaceA') == 'workspaceA-contextB-namespace'

    # Layer 2: workspace cloud-level shorthand wins over the global
    # per-context (layer 3) and global cloud-level (layer 4) layers, and
    # applies regardless of which context the launch targets.
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', region='contextA',
        workspace='workspaceC') == 'workspaceC-shorthand-namespace'
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', region='contextB',
        workspace='workspaceC') == 'workspaceC-shorthand-namespace'

    # Layer 3: global per-context wins when no workspace layer matches.
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', region='contextA',
        workspace='workspaceB') == 'contextA-global-namespace'
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', region='contextA',
        workspace='default') == 'contextA-global-namespace'

    # Layer 4: global cloud-level when no per-context override exists.
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', region='contextB',
        workspace='workspaceB') == 'global-default-namespace'
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', workspace='default') == 'global-default-namespace'

    # No layer matches: returns None (aws has no config in this fixture).
    assert skypilot_config.get_effective_namespace(
        cloud='aws', workspace='workspaceA') is None


def test_get_effective_namespace_no_config(monkeypatch, tmp_path) -> None:
    """Returns None when `namespace` is unset at every layer."""
    with open(tmp_path / 'empty.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            allowed_contexts: ['contextA']
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'empty.yaml')
    skypilot_config.reload_config()

    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes', region='contextA', workspace='default') is None
    assert skypilot_config.get_effective_namespace(cloud='kubernetes',
                                                   workspace='default') is None


def test_get_effective_namespace_override_configs(monkeypatch,
                                                  tmp_path) -> None:
    """Cloud-level `override_configs` apply inside workspace scope.

    Regression mirror of `test_get_effective_queue_name_workspace_override`.
    """
    with open(tmp_path / 'override.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            namespace: global-namespace
        workspaces:
            workspaceA:
                kubernetes:
                    context_configs:
                        contextA:
                            namespace: workspaceA-contextA-namespace
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'override.yaml')
    skypilot_config.reload_config()

    cloud_level_override = {'kubernetes': {'namespace': 'override-namespace',}}

    # Override replaces the global namespace when no per-context value exists.
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes',
        workspace='default',
        override_configs=cloud_level_override) == 'override-namespace'

    # Per-context value wins over a cloud-level override (more specific).
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes',
        region='contextA',
        workspace='workspaceA',
        override_configs=cloud_level_override
    ) == 'workspaceA-contextA-namespace'

    # Override applies for an unknown workspace (falls through to global).
    assert skypilot_config.get_effective_namespace(
        cloud='kubernetes',
        workspace='nonexistent-ws',
        override_configs=cloud_level_override) == 'override-namespace'


def test_get_effective_scoped_config_value_returns_none_when_unset(
        monkeypatch, tmp_path) -> None:
    """No matching key at any scope -> None."""
    with open(tmp_path / 'empty.yaml', 'w', encoding='utf-8') as f:
        f.write('kubernetes:\n  context_configs:\n    contextA: {}\n')
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'empty.yaml')
    skypilot_config.reload_config()

    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=[('namespace',)],
        region='contextA',
        workspace='default') is None


def test_get_effective_scoped_config_value_property_key_priority(
        monkeypatch, tmp_path) -> None:
    """Within a scope, ``property_keys`` order is priority (first hit wins).

    Drives the queue-name semantics: ``quota.queue`` wins over
    ``kueue.local_queue_name`` because it appears first in the list.
    Generalised here so the contract is exercised independently of any
    wrapper.
    """
    with open(tmp_path / 'priority.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            primary: from-primary
            secondary: from-secondary
            context_configs:
                contextA:
                    secondary: contextA-from-secondary
                contextB:
                    primary: contextB-from-primary
                    secondary: contextB-from-secondary
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'priority.yaml')
    skypilot_config.reload_config()

    keys = [('primary',), ('secondary',)]

    # Cloud-level: both set, `primary` wins.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        workspace='default') == 'from-primary'
    # Per-context where only `secondary` is set: falls through to it.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        region='contextA',
        workspace='default') == 'contextA-from-secondary'
    # Per-context where both are set: `primary` wins.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        region='contextB',
        workspace='default') == 'contextB-from-primary'
    # Reversed order changes the winner.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=[('secondary',), ('primary',)],
        region='contextB',
        workspace='default') == 'contextB-from-secondary'


def test_get_effective_scoped_config_value_full_precedence_matrix(
        monkeypatch, tmp_path) -> None:
    """Full precedence: ws per-context > ws cloud > global per-context > global cloud.

    Uses a custom property name to verify the precedence machinery lives in
    the shared helper, not in the namespace/queue wrappers.
    """
    with open(tmp_path / 'matrix.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            myfield: global-cloud
            context_configs:
                contextA:
                    myfield: global-context
                contextB: {}
        workspaces:
            workspaceA:
                kubernetes:
                    myfield: ws-cloud
                    context_configs:
                        contextA:
                            myfield: ws-context
            workspaceB:
                kubernetes:
                    myfield: wsB-cloud
            workspaceC: {}
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'matrix.yaml')
    skypilot_config.reload_config()

    keys = [('myfield',)]

    # Layer 1: ws per-context wins everything.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        region='contextA',
        workspace='workspaceA') == 'ws-context'
    # Layer 2: ws cloud wins when ws has no per-context override.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        region='contextB',
        workspace='workspaceA') == 'ws-cloud'
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        workspace='workspaceB') == 'wsB-cloud'
    # Layer 3: global per-context when ws has no override at any layer.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        region='contextA',
        workspace='workspaceC') == 'global-context'
    # Layer 4: global cloud as final fallback.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        region='contextB',
        workspace='workspaceC') == 'global-cloud'


def test_get_effective_scoped_config_value_override_configs_at_workspace_scope(
        monkeypatch, tmp_path) -> None:
    """Cloud-level ``override_configs`` apply inside the workspace scope.

    Mirrors ``test_get_effective_queue_name_workspace_override`` but on the
    shared helper directly: the override has no ``workspaces`` section, so
    it must be merged at the *workspace* depth (replacing the workspace's
    cloud-level value), not at config-root.
    """
    with open(tmp_path / 'override.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        kubernetes:
            myfield: global-cloud
        workspaces:
            workspaceA:
                kubernetes:
                    myfield: ws-cloud
                    context_configs:
                        contextA:
                            myfield: ws-context
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'override.yaml')
    skypilot_config.reload_config()

    keys = [('myfield',)]
    cloud_override = {'kubernetes': {'myfield': 'override-value'}}

    # Cloud-level override replaces the workspace's cloud-level value.
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        workspace='workspaceA',
        override_configs=cloud_override) == 'override-value'
    # Per-context value at the workspace scope still wins (more specific).
    assert skypilot_config._get_effective_scoped_config_value(  # pylint: disable=protected-access
        cloud='kubernetes',
        property_keys=keys,
        region='contextA',
        workspace='workspaceA',
        override_configs=cloud_override) == 'ws-context'


def _make_config(d: dict) -> config_utils.Config:
    """Helper to build a Config from a plain dict."""
    cfg = config_utils.Config()
    cfg.update(d)
    return cfg


class TestRemoveQueueNameFromConfig:
    """Tests for remove_queue_name_from_config."""

    def test_removes_queue_names(self):
        """Queue names are removed from all locations."""
        cfg = _make_config({
            'kubernetes': {
                'kueue': {
                    'local_queue_name': 'root-q'
                },
                'quota': {
                    'queue': 'root-quota-q'
                },
                'context_configs': {
                    'ctx1': {
                        'kueue': {
                            'local_queue_name': 'ctx1-q'
                        },
                        'quota': {
                            'queue': 'ctx1-quota-q'
                        }
                    }
                }
            },
            'workspaces': {
                'ws1': {
                    'kubernetes': {
                        'kueue': {
                            'local_queue_name': 'ws1-q'
                        },
                        'quota': {
                            'queue': 'ws1-quota-q'
                        },
                        'context_configs': {
                            'ctx2': {
                                'kueue': {
                                    'local_queue_name': 'ws1-ctx2-q'
                                },
                                'quota': {
                                    'queue': 'ws1-ctx2-quota-q'
                                }
                            }
                        }
                    }
                }
            }
        })
        with mock.patch.object(skypilot_config, 'to_dict', return_value=cfg):
            with skypilot_config.remove_queue_name_from_config():
                current = skypilot_config.to_dict()
                for keys in [
                    ('kubernetes', 'kueue', 'local_queue_name'),
                    ('kubernetes', 'quota', 'queue'),
                    ('kubernetes', 'context_configs', 'ctx1', 'kueue',
                     'local_queue_name'),
                    ('kubernetes', 'context_configs', 'ctx1', 'quota', 'queue'),
                    ('workspaces', 'ws1', 'kubernetes', 'kueue',
                     'local_queue_name'),
                    ('workspaces', 'ws1', 'kubernetes', 'quota', 'queue'),
                    ('workspaces', 'ws1', 'kubernetes', 'context_configs',
                     'ctx2', 'kueue', 'local_queue_name'),
                    ('workspaces', 'ws1', 'kubernetes', 'context_configs',
                     'ctx2', 'quota', 'queue'),
                ]:
                    assert current.get_nested(keys, 'NOT_SET') == 'NOT_SET', (
                        f'Expected {keys} to be removed')

    def test_removes_kai_config(self):
        """Controllers stay out of KAI queues, at every scope."""
        kai = {'queue': 'q', 'preemptibility': 'preemptible'}
        cfg = _make_config({
            'kubernetes': {
                'kai': kai,
                'context_configs': {
                    'ctx1': {
                        'kai': kai,
                        'namespace': 'ns1'
                    }
                }
            },
            'workspaces': {
                'ws1': {
                    'kubernetes': {
                        'kai': kai,
                        'context_configs': {
                            'ctx2': {
                                'kai': kai
                            }
                        }
                    }
                }
            }
        })
        with mock.patch.object(skypilot_config, 'to_dict', return_value=cfg):
            with skypilot_config.remove_queue_name_from_config():
                current = skypilot_config.to_dict()
                for keys in [
                    ('kubernetes', 'kai'),
                    ('kubernetes', 'context_configs', 'ctx1', 'kai'),
                    ('workspaces', 'ws1', 'kubernetes', 'kai'),
                    ('workspaces', 'ws1', 'kubernetes', 'context_configs',
                     'ctx2', 'kai'),
                ]:
                    assert current.get_nested(keys, 'NOT_SET') == 'NOT_SET', (
                        f'Expected {keys} to be removed')
                assert current.get_nested(
                    ('kubernetes', 'context_configs', 'ctx1', 'namespace'),
                    None) == 'ns1'

    def test_noop_when_no_queue_name_set(self):
        """No error when queue name keys are absent."""
        cfg = _make_config({'kubernetes': {'allowed_contexts': ['ctx1']}})
        with mock.patch.object(skypilot_config, 'to_dict', return_value=cfg):
            with skypilot_config.remove_queue_name_from_config():
                current = skypilot_config.to_dict()
                # The config should be unchanged (no crash, no new keys).
                assert current.get_nested(
                    ('kubernetes', 'kueue', 'local_queue_name'),
                    'NOT_SET') == 'NOT_SET'

    def test_patched_queue_name_keys(self):
        """Additional keys in _QUEUE_NAME_KEYS are also removed."""
        extra_key = ('custom', 'queue')
        cfg = _make_config({
            'kubernetes': {
                'kueue': {
                    'local_queue_name': 'orig-q'
                },
                'custom': {
                    'queue': 'custom-q'
                },
                'context_configs': {
                    'ctx1': {
                        'kueue': {
                            'local_queue_name': 'ctx-orig-q'
                        },
                        'custom': {
                            'queue': 'ctx-custom-q'
                        }
                    }
                }
            },
            'workspaces': {
                'ws1': {
                    'kubernetes': {
                        'kueue': {
                            'local_queue_name': 'ws-orig-q'
                        },
                        'custom': {
                            'queue': 'ws-custom-q'
                        },
                        'context_configs': {
                            'ctx2': {
                                'custom': {
                                    'queue': 'ws-ctx-custom-q'
                                }
                            }
                        }
                    }
                }
            }
        })
        patched_keys = [('kueue', 'local_queue_name'), extra_key]
        with mock.patch.object(skypilot_config, '_QUEUE_NAME_KEYS',
                               patched_keys), \
             mock.patch.object(skypilot_config, 'to_dict', return_value=cfg):
            with skypilot_config.remove_queue_name_from_config():
                current = skypilot_config.to_dict()
                # Both the original and extra key should be removed
                # everywhere.
                for keys in [
                    ('kubernetes', 'kueue', 'local_queue_name'),
                    ('kubernetes', 'custom', 'queue'),
                    ('kubernetes', 'context_configs', 'ctx1', 'kueue',
                     'local_queue_name'),
                    ('kubernetes', 'context_configs', 'ctx1', 'custom',
                     'queue'),
                    ('workspaces', 'ws1', 'kubernetes', 'kueue',
                     'local_queue_name'),
                    ('workspaces', 'ws1', 'kubernetes', 'custom', 'queue'),
                    ('workspaces', 'ws1', 'kubernetes', 'context_configs',
                     'ctx2', 'custom', 'queue'),
                ]:
                    assert current.get_nested(keys, 'NOT_SET') == 'NOT_SET', (
                        f'Expected {keys} to be removed')

    def test_mutated_config_passes_schema_validation(self):
        """Regression: removal must not leave `null` values behind.

        Setting the queue keys to None instead of popping them produced a
        mutated config that fails schema validation (`quota.queue` and
        `kueue.local_queue_name` require strings), breaking anything that
        reloads the config while the override is active.
        """
        cfg = _make_config({
            'kubernetes': {
                'quota': {
                    'queue': 'root-quota-q'
                },
                'context_configs': {
                    'ctx1': {
                        'kueue': {
                            'local_queue_name': 'ctx1-q'
                        },
                        'quota': {
                            'queue': 'ctx1-quota-q'
                        }
                    }
                }
            },
        })
        with mock.patch.object(skypilot_config, 'to_dict', return_value=cfg):
            with skypilot_config.remove_queue_name_from_config():
                current = skypilot_config.to_dict()
                # Must not raise.
                common_utils.validate_schema(dict(current),
                                             schemas.get_config_schema(),
                                             'Invalid mutated config: ',
                                             skip_none=False)


class _BodyError(Exception):
    """Raised from inside a context manager body."""


def test_replace_skypilot_config_restores_on_exception(monkeypatch, tmp_path):
    """replace_skypilot_config undoes the replacement if the body raises."""
    os.environ.pop(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, None)
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(f'aws:\n  vpc_name: {VPC_NAME}\n')
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        tmp_path / 'non_existent.yaml')
    _reload_config()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME

    original_config = skypilot_config._get_loaded_config()
    original_config_path = skypilot_config.loaded_config_path_serialized()
    new_configs = _make_config({'aws': {'vpc_name': 'replacement-vpc'}})

    with pytest.raises(_BodyError):
        with skypilot_config.replace_skypilot_config(new_configs):
            assert skypilot_config.get_nested(('aws', 'vpc_name'),
                                              None) == 'replacement-vpc'
            assert os.environ[skypilot_config.ENV_VAR_SKYPILOT_CONFIG].endswith(
                '.yaml')
            raise _BodyError()

    assert skypilot_config._get_loaded_config() == original_config
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME
    assert (
        skypilot_config.loaded_config_path_serialized() == original_config_path)
    # The env var was unset before, so it must be unset again rather than set
    # to an empty string, which reload_config() would read as a config path.
    assert skypilot_config.ENV_VAR_SKYPILOT_CONFIG not in os.environ

    # A later reload must see the original config, not the replacement.
    skypilot_config.reload_config()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME


def test_replace_skypilot_config_restores_env_var_on_exception(
        monkeypatch, tmp_path):
    """A pre-existing config env var is restored if the body raises."""
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(f'aws:\n  vpc_name: {VPC_NAME}\n')
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        tmp_path / 'non_existent.yaml')
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG,
                       str(config_path))
    _reload_config()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME

    original_config = skypilot_config._get_loaded_config()
    original_config_path = skypilot_config.loaded_config_path_serialized()
    new_configs = _make_config({'aws': {'vpc_name': 'replacement-vpc'}})

    with pytest.raises(_BodyError):
        with skypilot_config.replace_skypilot_config(new_configs):
            assert os.environ[skypilot_config.ENV_VAR_SKYPILOT_CONFIG] != str(
                config_path)
            raise _BodyError()

    assert skypilot_config._get_loaded_config() == original_config
    assert (
        skypilot_config.loaded_config_path_serialized() == original_config_path)
    assert os.environ[skypilot_config.ENV_VAR_SKYPILOT_CONFIG] == str(
        config_path)

    skypilot_config.reload_config()
    assert skypilot_config.get_nested(('aws', 'vpc_name'), None) == VPC_NAME


def test_get_effective_queue_name_slurm(monkeypatch, tmp_path) -> None:
    """Slurm `quota.queue`: workspace > global; partition > cluster > cloud."""
    with open(tmp_path / 'slurm_quota.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        slurm:
            quota:
                queue: global-cloud-qos
            cluster_configs:
                clusterA:
                    quota:
                        queue: global-clusterA-qos
                    partition_configs:
                        gpu:
                            quota:
                                queue: global-clusterA-gpu-qos
                clusterB: {}
        workspaces:
            workspaceA:
                slurm:
                    quota:
                        queue: ws-cloud-qos
                    cluster_configs:
                        clusterA:
                            quota:
                                queue: ws-clusterA-qos
            workspaceB: {}
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'slurm_quota.yaml')
    skypilot_config.reload_config()

    # Workspace scope beats every global scope, including a more specific
    # global partition-level value.
    assert skypilot_config.get_effective_queue_name(
        cloud='slurm',
        region='clusterA',
        partition='gpu',
        workspace='workspaceA') == 'ws-clusterA-qos'
    assert skypilot_config.get_effective_queue_name(
        cloud='slurm',
        region='clusterB',
        partition='gpu',
        workspace='workspaceA') == 'ws-cloud-qos'
    # Global: partition > cluster > cloud.
    assert skypilot_config.get_effective_queue_name(
        cloud='slurm',
        region='clusterA',
        partition='gpu',
        workspace='workspaceB') == 'global-clusterA-gpu-qos'
    assert skypilot_config.get_effective_queue_name(
        cloud='slurm',
        region='clusterA',
        partition='cpu',
        workspace='workspaceB') == 'global-clusterA-qos'
    assert skypilot_config.get_effective_queue_name(
        cloud='slurm', region='clusterB',
        workspace='workspaceB') == 'global-cloud-qos'
    # Task overrides merge into every scope, so a task pinned at the
    # partition scope wins over the server's partition value.
    assert skypilot_config.get_effective_queue_name(
        cloud='slurm',
        region='clusterA',
        partition='gpu',
        workspace='workspaceB',
        override_configs={
            'slurm': {
                'cluster_configs': {
                    'clusterA': {
                        'partition_configs': {
                            'gpu': {
                                'quota': {
                                    'queue': 'task-partition-qos'
                                }
                            }
                        }
                    }
                }
            }
        }) == 'task-partition-qos'


def test_get_effective_queue_name_slurm_ignores_sbatch_options(
        monkeypatch, tmp_path) -> None:
    """`sbatch_options.qos` is not a `quota.queue` spelling for Slurm.

    The legacy spelling is merged by the Slurm cloud itself and only applies
    when no `quota.queue` is set at any scope, so the resolver must not
    surface it.
    """
    with open(tmp_path / 'slurm_sbatch.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        slurm:
            sbatch_options:
                qos: sbatch-only-qos
                account: sbatch-only-account
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'slurm_sbatch.yaml')
    skypilot_config.reload_config()

    assert skypilot_config.get_effective_queue_name(
        cloud='slurm', region='clusterA', workspace='default') is None
    assert skypilot_config.get_effective_slurm_account(
        cluster='clusterA', workspace='default') is None


def test_get_effective_slurm_quota_value(monkeypatch, tmp_path) -> None:
    """An arbitrary `quota.<key>` walks the same scopes as `quota.queue`."""
    with open(tmp_path / 'slurm_quota_value.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        slurm:
            quota:
                borrow_queue: global-cloud-borrow
            cluster_configs:
                clusterA:
                    partition_configs:
                        gpu:
                            quota:
                                borrow_queue: global-clusterA-gpu-borrow
        workspaces:
            workspaceA:
                slurm:
                    quota:
                        borrow_queue: ws-cloud-borrow
            workspaceB: {}
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'slurm_quota_value.yaml')
    skypilot_config.reload_config()

    assert skypilot_config.get_effective_slurm_quota_value(
        'borrow_queue',
        cluster='clusterA',
        partition='gpu',
        workspace='workspaceA') == 'ws-cloud-borrow'
    assert skypilot_config.get_effective_slurm_quota_value(
        'borrow_queue',
        cluster='clusterA',
        partition='gpu',
        workspace='workspaceB') == 'global-clusterA-gpu-borrow'
    assert skypilot_config.get_effective_slurm_quota_value(
        'borrow_queue',
        cluster='clusterA',
        partition='cpu',
        workspace='workspaceB') == 'global-cloud-borrow'
    assert skypilot_config.get_effective_slurm_quota_value(
        'borrow_queue',
        cluster='clusterA',
        partition='cpu',
        workspace='workspaceB',
        override_configs={'slurm': {
            'quota': {
                'borrow_queue': 'task-borrow'
            }
        }}) == 'task-borrow'
    # A cluster with no entry of its own still inherits the cloud scope.
    assert skypilot_config.get_effective_slurm_quota_value(
        'borrow_queue',
        cluster='clusterB',
        partition='gpu',
        workspace='workspaceB') == 'global-cloud-borrow'
    # A sub-field nobody set reads as absent rather than raising.
    assert skypilot_config.get_effective_slurm_quota_value(
        'not_a_field', cluster='clusterA', partition='gpu') is None


def test_get_effective_slurm_quota_value_preserves_type(monkeypatch,
                                                        tmp_path) -> None:
    """Non-string sub-fields come back as configured, not coerced.

    `slurm.quota` is `additionalProperties: True`, so a sub-field can hold
    any JSON type. Coercing to str would mask a mis-typed config and
    returning None would silently drop it, so the value passes through and
    the caller validates -- which is why the getter is annotated `Any`.
    """
    with open(tmp_path / 'slurm_quota_types.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        slurm:
            quota:
                a_number: 42
                a_bool: true
                a_list: [one, two]
                a_mapping: {nested: value}
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'slurm_quota_types.yaml')
    skypilot_config.reload_config()

    get = skypilot_config.get_effective_slurm_quota_value
    assert get('a_number', cluster='clusterA') == 42
    assert get('a_bool', cluster='clusterA') is True
    assert get('a_list', cluster='clusterA') == ['one', 'two']
    assert get('a_mapping', cluster='clusterA') == {'nested': 'value'}


def test_get_effective_slurm_account(monkeypatch, tmp_path) -> None:
    """`quota.account` walks the same scopes as the Slurm `quota.queue`."""
    with open(tmp_path / 'slurm_account.yaml', 'w', encoding='utf-8') as f:
        f.write("""\
        slurm:
            quota:
                account: global-cloud-account
            cluster_configs:
                clusterA:
                    partition_configs:
                        gpu:
                            quota:
                                account: global-clusterA-gpu-account
        workspaces:
            workspaceA:
                slurm:
                    quota:
                        account: ws-cloud-account
            workspaceB: {}
        """)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        tmp_path / 'slurm_account.yaml')
    skypilot_config.reload_config()

    assert skypilot_config.get_effective_slurm_account(
        cluster='clusterA', partition='gpu',
        workspace='workspaceA') == 'ws-cloud-account'
    assert skypilot_config.get_effective_slurm_account(
        cluster='clusterA', partition='gpu',
        workspace='workspaceB') == 'global-clusterA-gpu-account'
    assert skypilot_config.get_effective_slurm_account(
        cluster='clusterA', partition='cpu',
        workspace='workspaceB') == 'global-cloud-account'
    assert skypilot_config.get_effective_slurm_account(
        cluster='clusterA',
        partition='cpu',
        workspace='workspaceB',
        override_configs={'slurm': {
            'quota': {
                'account': 'task-account'
            }
        }}) == 'task-account'


@pytest.mark.parametrize('from_loopback', [True, False])
def test_remote_override_ignores_allowed_infra_keys(monkeypatch, tmp_path,
                                                    from_loopback) -> None:
    """A remote client cannot widen the infra the server allows; a loopback
    client still layers these keys. Other overrides apply either way."""
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
            kubernetes:
              allowed_contexts: [server-ctx]
            ssh:
              allowed_node_pools: [server-pool]
            slurm:
              allowed_clusters: [server-cluster]
            """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()

    with skypilot_config.override_skypilot_config(
        {
            'kubernetes': {
                'allowed_contexts': 'all',
                'provision_timeout': 123
            },
            'ssh': {
                'allowed_node_pools': ['other-pool']
            },
            'slurm': {
                'allowed_clusters': 'all'
            },
        },
            from_loopback=from_loopback):
        got = (
            skypilot_config.get_nested(('kubernetes', 'allowed_contexts'),
                                       None),
            skypilot_config.get_nested(('ssh', 'allowed_node_pools'), None),
            skypilot_config.get_nested(('slurm', 'allowed_clusters'), None),
        )
        assert skypilot_config.get_nested(('kubernetes', 'provision_timeout'),
                                          None) == 123
    if from_loopback:
        assert got == ('all', ['other-pool'], 'all')
    else:
        assert got == (['server-ctx'], ['server-pool'], ['server-cluster'])


@pytest.mark.parametrize('from_loopback', [True, False])
def test_remote_override_ignores_auto_mounts(monkeypatch, tmp_path,
                                             from_loopback) -> None:
    """Auto-mounts attach volumes unchecked, so a remote client cannot add
    them, at the top level or per context; a loopback client still can."""
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
            kubernetes:
              auto_mounts: [{volume_name: server-vol, mount_paths: [/s]}]
              context_configs:
                ctx1:
                  auto_mounts: [{volume_name: server-ctx-vol, mount_paths: [/s]}]
            """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()

    client_mounts = [{'volume_name': 'theirs', 'mount_paths': ['/t']}]
    warn = mock.patch.object(skypilot_config.logger, 'warning')
    with warn as mock_warning, skypilot_config.override_skypilot_config(
        {
            'kubernetes': {
                'auto_mounts': client_mounts,
                'provision_timeout': 123,
                'context_configs': {
                    'ctx1': {
                        'auto_mounts': client_mounts
                    },
                    'ctx2': {
                        'auto_mounts': client_mounts,
                        'provision_timeout': 456
                    },
                },
            }
        },
            from_loopback=from_loopback):
        got = [
            skypilot_config.get_effective_region_config(cloud='kubernetes',
                                                        region=region,
                                                        keys=('auto_mounts',))
            for region in (None, 'ctx1', 'ctx2')
        ]
        assert skypilot_config.get_effective_region_config(
            cloud='kubernetes', region='ctx2',
            keys=('provision_timeout',)) == 456
    warned = ' '.join(str(c) for c in mock_warning.call_args_list)
    if from_loopback:
        assert got == [client_mounts] * 3
        assert 'auto_mounts' not in warned
    else:
        # The user is told their entries were ignored.
        assert 'kubernetes.auto_mounts' in warned
        assert 'kubernetes.context_configs.ctx1.auto_mounts' in warned
        server_mounts = [{'volume_name': 'server-vol', 'mount_paths': ['/s']}]
        assert got == [
            server_mounts,
            [{
                'volume_name': 'server-ctx-vol',
                'mount_paths': ['/s']
            }], server_mounts
        ]


@pytest.mark.parametrize('from_loopback', [True, False])
def test_remote_override_ignores_context_display_name(monkeypatch, tmp_path,
                                                      from_loopback) -> None:
    """A context's display name is the same for every user, so a remote client
    cannot set, change or shadow one; a loopback client still can."""
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
            kubernetes:
              context_configs:
                ctx1:
                  display_name: server-label
                ctx3:
                  display_name: shared-label
            """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()

    warn = mock.patch.object(skypilot_config.logger, 'warning')
    with warn as mock_warning, skypilot_config.override_skypilot_config(
        {
            'kubernetes': {
                'context_configs': {
                    'ctx1': {
                        'display_name': 'their-label'
                    },
                    'ctx2': {
                        'display_name': 'their-label',
                        'provision_timeout': 456
                    },
                    # Same as the server's: nothing to warn about.
                    'ctx3': {
                        'display_name': 'shared-label'
                    },
                },
            }
        },
            from_loopback=from_loopback):
        got = kubernetes_utils.get_context_display_names()
        assert skypilot_config.get_effective_region_config(
            cloud='kubernetes', region='ctx2',
            keys=('provision_timeout',)) == 456
    warned = ' '.join(str(c) for c in mock_warning.call_args_list)
    if from_loopback:
        assert got == {
            'ctx1': 'their-label',
            'ctx2': 'their-label',
            'ctx3': 'shared-label'
        }
        assert 'display_name' not in warned
    else:
        assert got == {'ctx1': 'server-label', 'ctx3': 'shared-label'}
        # The user is told their labels were ignored.
        assert 'kubernetes.context_configs.ctx1.display_name' in warned
        assert 'kubernetes.context_configs.ctx2.display_name' in warned
        assert 'ctx3' not in warned


def test_task_config_cannot_set_context_display_name(monkeypatch,
                                                     tmp_path) -> None:
    """A task's `config:` overrides do not reach the display names."""
    config_path = tmp_path / 'config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
            kubernetes:
              context_configs:
                ctx1:
                  display_name: server-label
            """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', config_path)
    skypilot_config.reload_config()

    assert ('kubernetes',
            'context_configs') not in constants.OVERRIDEABLE_CONFIG_KEYS_IN_TASK
    overrides = {
        'kubernetes': {
            'context_configs': {
                'ctx1': {
                    'display_name': 'their-label'
                }
            }
        }
    }
    # Reading a key with task overrides is refused unless it is overrideable.
    with pytest.raises(ValueError):
        skypilot_config.get_nested(('kubernetes', 'context_configs'), {},
                                   override_configs=overrides)
    resources = sky.Resources(infra='k8s/ctx1',
                              _cluster_config_overrides=overrides)
    assert kubernetes_utils.get_region_display_name(
        resources.cloud, resources.region) == 'server-label'


@pytest.mark.parametrize(
    'cloud,quota,error',
    [
        ('kubernetes', {
            'queue': 'q',
            'allowed_queues': ['q', 'other']
        }, None),
        ('kubernetes', {
            'allowed_queues': ['q']
        },
         "Workspace 'team-a' has allowed queues \\['q'\\] but no default queue"
        ),
        ('kubernetes', {}, None),
        ('kubernetes', {
            'queue': 'q',
            'allowed_queues': ['other']
        },
         "Default queue 'q' of workspace 'team-a' is not in its allowed queues"
        ),
        ('slurm', {
            'queue': 'q',
            'allowed_queues': ['other']
        },
         "Default queue 'q' of workspace 'team-a' is not in its allowed queues"
        ),
        # A Slurm QoS can be a comma-separated list; each name must be allowed.
        ('slurm', {
            'queue': 'q,other',
            'allowed_queues': ['q', 'other']
        }, None),
        ('slurm', {
            'queue': 'q,bad',
            'allowed_queues': ['q', 'other']
        }, "Default queue 'q,bad' of workspace 'team-a' is not in its allowed"),
        # A Kueue queue is a single name.
        ('kubernetes', {
            'queue': 'q,other',
            'allowed_queues': ['q', 'other']
        }, "Default queue 'q,other' of workspace 'team-a' is not in its allowed"
        ),
        # Names are compared exactly.
        ('slurm', {
            'queue': 'q, other',
            'allowed_queues': ['q', 'other']
        },
         "Default queue 'q, other' of workspace 'team-a' is not in its allowed"
        ),
        # A queue read back from rendered YAML can be a number.
        ('kubernetes', {
            'queue': 123,
            'allowed_queues': ['123']
        }, None),
        ('slurm', {
            'queue': 123,
            'allowed_queues': ['other']
        }, "Default queue '123' of workspace 'team-a' is not in its allowed"),
    ])
def test_check_queue_allowed_for_default_queue(cloud, quota, error) -> None:
    """A workspace's default queue must be in its allowed queues."""
    workspace_config = {cloud: {'quota': quota}}
    if error is None:
        skypilot_config.check_queue_allowed('team-a',
                                            workspace_config,
                                            cloud,
                                            quota.get('queue'),
                                            is_default=True)
    else:
        with pytest.raises(ValueError, match=error):
            skypilot_config.check_queue_allowed('team-a',
                                                workspace_config,
                                                cloud,
                                                quota.get('queue'),
                                                is_default=True)


def test_update_config_refuses_default_queue_outside_allowed_queues(
        monkeypatch, tmp_path) -> None:
    """Saving a default queue that is not allowed leaves the file as it was."""
    monkeypatch.delenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, raising=False)
    monkeypatch.delenv(skypilot_config.ENV_VAR_PROJECT_CONFIG, raising=False)
    monkeypatch.setattr(skypilot_config, '_CONFIG_SAVE_VALIDATORS', [])
    config_path = tmp_path / 'server_config.yaml'
    config_path.write_text(
        textwrap.dedent("""\
            workspaces:
              team-a:
                kubernetes:
                  quota:
                    queue: team-q
                    allowed_queues: [team-q]
            """))
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH',
                        str(config_path))
    skypilot_config.reload_config()

    new_config = skypilot_config.to_dict()
    queue_key = ('workspaces', 'team-a', 'kubernetes', 'quota', 'queue')
    new_config.set_nested(queue_key, 'other-q')
    with pytest.raises(ValueError, match="'other-q'"):
        skypilot_config.update_api_server_config_no_lock(new_config)
    assert yaml_utils.read_yaml(str(config_path)) == {
        'workspaces': {
            'team-a': {
                'kubernetes': {
                    'quota': {
                        'queue': 'team-q',
                        'allowed_queues': ['team-q'],
                    }
                }
            }
        }
    }

    # Adding the new default to the list lets the save through.
    new_config.set_nested(
        ('workspaces', 'team-a', 'kubernetes', 'quota', 'allowed_queues'),
        ['team-q', 'other-q'])
    skypilot_config.update_api_server_config_no_lock(new_config)
    assert yaml_utils.read_yaml(str(config_path)) == {
        'workspaces': {
            'team-a': {
                'kubernetes': {
                    'quota': {
                        'queue': 'other-q',
                        'allowed_queues': ['team-q', 'other-q'],
                    }
                }
            }
        }
    }


# --- The server config is reloaded only when its source changed -------------


@pytest.fixture
def server_config_file(monkeypatch, tmp_path):
    """A server-mode config file, with counts of parses and lock takes."""
    monkeypatch.setenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, '1')
    monkeypatch.setenv(constants.SKY_RUNTIME_DIR_ENV_VAR_KEY, str(tmp_path))
    monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, raising=False)
    path = tmp_path / 'config.yaml'
    path.write_text('aws:\n  labels:\n    k: a\n')
    monkeypatch.setenv(skypilot_config.ENV_VAR_GLOBAL_CONFIG, str(path))
    monkeypatch.setattr(skypilot_config, '_server_config_cache', None)
    monkeypatch.setattr(skypilot_config, '_global_config_context',
                        skypilot_config.ConfigContext())

    counts = {'parse': 0, 'lock': 0}
    real_parse = skypilot_config._parse_and_validate_config

    def counting_parse(*args, **kwargs):
        counts['parse'] += 1
        return real_parse(*args, **kwargs)

    def counting_lock(*args, **kwargs):
        counts['lock'] += 1
        return _DummyLock()

    monkeypatch.setattr(skypilot_config, '_parse_and_validate_config',
                        counting_parse)
    monkeypatch.setattr(skypilot_config, 'get_skypilot_config_lock',
                        counting_lock)
    # Set before delenv, so monkeypatch removes the URI a parse of a `db:`
    # file sets in os.environ itself.
    monkeypatch.setenv(constants.ENV_VAR_DB_CONNECTION_URI, '')
    monkeypatch.delenv(constants.ENV_VAR_DB_CONNECTION_URI)
    yield path, counts


def _label() -> str:
    return skypilot_config.get_nested(('aws', 'labels', 'k'), None)


def _sqlite_config_db(monkeypatch, value: str) -> str:
    """Backs the config_yaml overlay with SQLite; returns a URL to use."""
    config_db.ensure_config_db_schema()
    db = db_utils.DatabaseManager('config', config_db._create_table)
    # Created before the URL is set, so the engine is SQLite.
    engine = db.get_engine()
    monkeypatch.setattr(config_db, '_db_manager', db)
    _set_config_yaml_row(engine, value)
    return str(engine.url)


def _set_config_yaml_row(engine, value: str) -> None:
    stmt = sqlite.insert(config_db.config_yaml_table).values(
        key=skypilot_config.API_SERVER_CONFIG_KEY, value=value)
    stmt = stmt.on_conflict_do_update(
        index_elements=[config_db.config_yaml_table.c.key],
        set_={config_db.config_yaml_table.c.value: value})
    with engine.begin() as conn:
        conn.execute(stmt)


def test_server_config_db_value_change_reloads(server_config_file, monkeypatch):
    """A config_yaml change is reloaded; an unchanged source takes neither the
    lock nor a parse."""
    path, counts = server_config_file
    path.write_text('')
    url = _sqlite_config_db(monkeypatch, 'aws:\n  labels:\n    k: db-a\n')
    monkeypatch.setenv(constants.ENV_VAR_DB_CONNECTION_URI, url)

    skypilot_config.safe_reload_config()
    assert _label() == 'db-a'
    assert counts == {'parse': 1, 'lock': 1}

    skypilot_config.safe_reload_config()
    assert _label() == 'db-a'
    assert counts == {'parse': 1, 'lock': 1}

    _set_config_yaml_row(config_db.get_engine(),
                         'aws:\n  labels:\n    k: db-b\n')
    skypilot_config.safe_reload_config()
    assert _label() == 'db-b'
    assert counts == {'parse': 2, 'lock': 2}


def test_server_config_same_size_and_mtime_rewrite_reloads(server_config_file):
    path, counts = server_config_file
    skypilot_config.reload_config()
    assert _label() == 'a'
    st = os.stat(path)

    path.write_text('aws:\n  labels:\n    k: b\n')
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert os.stat(path).st_size == st.st_size
    assert os.stat(path).st_mtime_ns == st.st_mtime_ns

    skypilot_config.reload_config()
    assert _label() == 'b'
    assert counts['parse'] == 2


def test_server_config_cache_is_private(server_config_file):
    """Mutating a loaded config never leaks into the cached one."""
    _, counts = server_config_file
    skypilot_config.reload_config()
    skypilot_config._get_loaded_config().set_nested(('aws', 'labels', 'k'),
                                                    'mutated-after-slow')
    skypilot_config.reload_config()
    assert counts['parse'] == 1
    assert _label() == 'a'

    skypilot_config._get_loaded_config().set_nested(('aws', 'labels', 'k'),
                                                    'mutated-after-fast')
    skypilot_config.reload_config()
    assert counts['parse'] == 1
    assert _label() == 'a'


def _with_event_loop(func):
    """`func` for a new thread: a SkyPilotContext needs an event loop there on
    Python 3.9."""

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            func()
        finally:
            loop.close()

    return run


def _pause_copy_of_label(monkeypatch, label: str):
    """Pauses the 'reuser' thread when it copies the config with `label`: the
    reuse path, after it matched the cache and before it swaps."""
    matched = threading.Event()
    release = threading.Event()
    real_deepcopy = copy.deepcopy

    def pausing_deepcopy(value, *args, **kwargs):
        if (threading.current_thread().name == 'reuser' and
                isinstance(value, config_utils.Config) and
                value.get('aws', {}).get('labels', {}).get('k') == label):
            matched.set()
            release.wait(10)
        return real_deepcopy(value, *args, **kwargs)

    monkeypatch.setattr(copy, 'deepcopy', pausing_deepcopy)
    return matched, release


def test_a_reused_config_never_replaces_a_newer_load(server_config_file,
                                                     monkeypatch):
    """The reuse path matches its sources without the config lock. A writer
    and a full load that finish before it swaps must not be undone."""
    path, _ = server_config_file
    skypilot_config.reload_config()
    matched, release = _pause_copy_of_label(monkeypatch, 'a')
    reuser = threading.Thread(target=skypilot_config.safe_reload_config,
                              name='reuser')
    reuser.start()
    assert matched.wait(10)
    path.write_text('aws:\n  labels:\n    k: b\n')
    skypilot_config.reload_config()
    release.set()
    reuser.join(10)
    assert not reuser.is_alive()
    assert _label() == 'b'


def test_a_load_in_another_context_does_not_skip_this_ones(
        server_config_file, monkeypatch):
    """Request contexts hold their own loaded config: a newer load in one
    context must not stop another from swapping in what it matched."""
    path, _ = server_config_file
    skypilot_config.reload_config()

    @context.contextual
    def load_in_another_context():
        skypilot_config.safe_reload_config()

    path.write_text('aws:\n  labels:\n    k: b\n')
    load_in_another_context()
    assert _label() == 'a'

    matched, release = _pause_copy_of_label(monkeypatch, 'b')
    seen = {}

    @context.contextual
    def reuse():
        _label()  # This context starts from the global config.
        skypilot_config.safe_reload_config()
        seen['label'] = _label()

    reuser = threading.Thread(target=_with_event_loop(reuse), name='reuser')
    reuser.start()
    assert matched.wait(10)
    path.write_text('aws:\n  labels:\n    k: c\n')
    load_in_another_context()
    release.set()
    reuser.join(10)
    assert not reuser.is_alive()
    assert seen['label'] == 'b'


def test_a_load_that_read_newer_data_is_not_outranked(server_config_file,
                                                      monkeypatch):
    """A full load that starts first but reads the source after it changed
    must win over a reuse that read the old source."""
    path, _ = server_config_file
    skypilot_config.reload_config()
    started = threading.Event()
    release = threading.Event()
    real_resolve = skypilot_config._resolve_server_config_path

    def pausing_resolve():
        if threading.current_thread().name == 'loader':
            started.set()
            release.wait(10)
        return real_resolve()

    monkeypatch.setattr(skypilot_config, '_resolve_server_config_path',
                        pausing_resolve)
    loader = threading.Thread(target=skypilot_config.reload_config,
                              name='loader')
    loader.start()
    assert started.wait(10)
    skypilot_config.safe_reload_config()
    path.write_text('aws:\n  labels:\n    k: b\n')
    release.set()
    loader.join(10)
    assert not loader.is_alive()
    assert _label() == 'b'


def test_a_context_created_at_the_swap_starts_from_the_global_one(
        server_config_file, monkeypatch):
    """A request context first touched by a stale swap inherits the global
    config's age, so the stale config does not replace it."""
    path, _ = server_config_file
    skypilot_config.reload_config()
    matched, release = _pause_copy_of_label(monkeypatch, 'a')
    seen = {}

    @context.contextual
    def reuse():
        skypilot_config.safe_reload_config()
        seen['label'] = _label()

    reuser = threading.Thread(target=_with_event_loop(reuse), name='reuser')
    reuser.start()
    assert matched.wait(10)
    path.write_text('aws:\n  labels:\n    k: b\n')
    skypilot_config.reload_config()
    release.set()
    reuser.join(10)
    assert not reuser.is_alive()
    assert seen['label'] == 'b'


def test_sync_handler_refresh_clears_request_caches_when_unchanged(
        server_config_file):
    _, counts = server_config_file
    calls = []

    @annotations.lru_cache(scope='request')
    def cached():
        calls.append(None)
        return len(calls)

    server_common.refresh_workspace_state_for_sync_handler()
    assert cached() == cached() == 1

    server_common.refresh_workspace_state_for_sync_handler()
    assert counts['parse'] == 1
    assert cached() == 2


def test_both_reload_entry_points_take_the_fast_path(server_config_file,
                                                     monkeypatch, tmp_path):
    path, counts = server_config_file
    skypilot_config.reload_config()
    assert counts == {'parse': 1, 'lock': 0}

    skypilot_config.reload_config()
    skypilot_config.safe_reload_config()
    assert counts == {'parse': 1, 'lock': 0}
    assert _label() == 'a'
    assert skypilot_config.loaded_config_path() == str(path)

    # The internal file wins over the server config and is parsed every time,
    # through either entry point, even while the server cache would match.
    internal = tmp_path / 'internal.yaml'
    internal.write_text('aws:\n  labels:\n    k: internal\n')
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, str(internal))
    skypilot_config.reload_config()
    assert _label() == 'internal'
    skypilot_config.reload_config()
    assert counts['parse'] == 3
    skypilot_config._set_loaded_config(config_utils.Config())
    skypilot_config.safe_reload_config()
    assert _label() == 'internal'
    assert counts == {'parse': 4, 'lock': 1}


def test_server_config_db_url_from_file_survives_env_restore(
        server_config_file, monkeypatch):
    """Executors restore os.environ after each request; the next request's
    fast path must still set the URL the file names."""
    path, counts = server_config_file
    url = _sqlite_config_db(monkeypatch, 'aws:\n  labels:\n    k: db-a\n')
    path.write_text(f'db: {url}\n')

    # Request 1: the first parse sets the URL from the file.
    skypilot_config.reload_config()
    assert os.environ[constants.ENV_VAR_DB_CONNECTION_URI] == url
    assert _label() == 'db-a'
    # The executor restores the environment it had before request 1.
    del os.environ[constants.ENV_VAR_DB_CONNECTION_URI]

    # Request 2.
    skypilot_config.reload_config()
    assert counts['parse'] == 1
    assert os.environ.get(constants.ENV_VAR_DB_CONNECTION_URI) == url
    assert _label() == 'db-a'


def test_server_config_db_url_from_env_is_left_alone(server_config_file,
                                                     monkeypatch):
    """A URL set outside the file is neither cleared nor replaced."""
    path, counts = server_config_file
    path.write_text('')
    url = _sqlite_config_db(monkeypatch, 'aws:\n  labels:\n    k: db-a\n')
    monkeypatch.setenv(constants.ENV_VAR_DB_CONNECTION_URI, url)

    skypilot_config.reload_config()
    skypilot_config.reload_config()
    assert counts['parse'] == 1
    assert os.environ.get(constants.ENV_VAR_DB_CONNECTION_URI) == url

    # Another URL set from outside is kept, not swapped back to the cached one.
    other_url = f'{url}?other'
    monkeypatch.setenv(constants.ENV_VAR_DB_CONNECTION_URI, other_url)
    skypilot_config.reload_config()
    assert os.environ.get(constants.ENV_VAR_DB_CONNECTION_URI) == other_url
    assert _label() == 'db-a'


def test_server_config_fast_path_sets_the_loaded_path(server_config_file,
                                                      monkeypatch, tmp_path):
    path, counts = server_config_file
    skypilot_config.reload_config()
    internal = tmp_path / 'internal.yaml'
    internal.write_text('aws:\n  labels:\n    k: internal\n')
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, str(internal))
    skypilot_config.reload_config()
    assert skypilot_config.loaded_config_path() == str(internal)

    monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG)
    skypilot_config.reload_config()
    assert counts['parse'] == 2
    assert skypilot_config.loaded_config_path() == str(path)
    assert _label() == 'a'


def test_server_config_db_url_change_without_a_row_reloads(
        server_config_file, monkeypatch):
    """A URL set later is part of the source even when the DB has no row:
    with a URL the file may hold nothing but `db`."""
    path, _ = server_config_file
    path.write_text('aws:\n  labels:\n    k: a\ngcp: {}\n')
    skypilot_config.reload_config()
    assert _label() == 'a'

    config_db.ensure_config_db_schema()
    db = db_utils.DatabaseManager('config', config_db._create_table)
    monkeypatch.setattr(config_db, '_db_manager', db)
    monkeypatch.setenv(constants.ENV_VAR_DB_CONNECTION_URI,
                       str(db.get_engine().url))
    with pytest.raises(ValueError, match='no other config is allowed'):
        skypilot_config.reload_config()


def test_server_reload_no_empty_window(server_config_file, monkeypatch):
    """Server-mode twin of test_reload_config_no_empty_window: mid-reload, a
    reader still sees the previous config."""
    path, _ = server_config_file
    path.write_text('rbac:\n  default_role: user\n')
    skypilot_config.reload_config()
    path.write_text('rbac:\n  default_role: viewer\n')

    observed = []
    counting_parse = skypilot_config._parse_and_validate_config

    def spy_parse(*args, **kwargs):
        observed.append(
            skypilot_config.get_nested(('rbac', 'default_role'), 'admin'))
        return counting_parse(*args, **kwargs)

    monkeypatch.setattr(skypilot_config, '_parse_and_validate_config',
                        spy_parse)
    skypilot_config.reload_config()

    assert observed == ['user']
    assert skypilot_config.get_nested(('rbac', 'default_role'),
                                      None) == 'viewer'


def test_server_config_parsed_before_plugins_load_is_validated_again(
        server_config_file, monkeypatch):
    """The import-time parse is lenient; once plugins load, the same file
    must be validated strictly instead of served from the cache."""
    path, _ = server_config_file
    path.write_text('workspaces:\n  default:\n    bogus_ws_key: 3\n')
    monkeypatch.setattr(plugins, '_plugins_loaded', False)
    skypilot_config.reload_config()
    monkeypatch.setattr(plugins, '_plugins_loaded', True)
    for reload in (skypilot_config.reload_config,
                   skypilot_config.safe_reload_config):
        with pytest.raises(sky.exceptions.InvalidSkyPilotConfigError):
            reload()


def test_reload_never_sees_a_partial_config_while_it_is_saved(
        server_config_file, monkeypatch):
    """The server config save replaces the file, so an unlocked reload never
    parses an empty or half-written file."""
    path, _ = server_config_file
    monkeypatch.setattr(skypilot_config, '_CONFIG_SAVE_VALIDATORS', [])
    monkeypatch.setattr(skypilot_config, '_CONFIG_POST_SAVE_HOOKS', [])
    monkeypatch.setattr(skypilot_config, '_CONFIG_UPDATE_HOOKS', [])
    monkeypatch.setattr(skypilot_config.config_map_utils,
                        'is_running_in_kubernetes', lambda: False)
    configs = [{
        'aws': {
            'labels': {f'key-{i}': f'{tag}-{i}' for i in range(500)}
        }
    } for tag in ('a', 'b')]
    yaml_utils.dump_yaml(str(path), configs[0])
    stop = threading.Event()
    saves = []

    def writer():
        while not stop.is_set():
            for config in configs:
                skypilot_config.update_api_server_config_no_lock(
                    config_utils.Config.from_dict(copy.deepcopy(config)))
                saves.append(1)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    bad = []
    try:
        for _ in range(300):
            try:
                skypilot_config.reload_config()
                loaded = dict(skypilot_config.to_dict())
            except Exception as e:  # pylint: disable=broad-except
                loaded = repr(e)
            if loaded not in configs:
                bad.append(loaded)
    finally:
        stop.set()
        thread.join(timeout=30)
    # A writer that died would make this test vacuous.
    assert saves and not thread.is_alive()
    assert not bad, f'{len(bad)} torn reads, e.g. {str(bad[0])[:200]}'


# --- A replayed job config gets the server's allowed_contexts ---------------

_JOB_CONFIG = """\
kubernetes:
  allowed_contexts: [ctx-a, ctx-b]
workspaces:
  team:
    kubernetes:
      allowed_contexts: [ctx-a, ctx-b]
  open: {}
  inherits:
    kubernetes:
      allowed_contexts: [ctx-a, ctx-b]
      namespace: ns-job
  gone:
    kubernetes:
      allowed_contexts: [ctx-b]
"""

_SERVER_WORKSPACES = """\
kubernetes:
  allowed_contexts: [ctx-a, ctx-b]
workspaces:
  team:
    kubernetes:
      allowed_contexts: [ctx-a]
  open:
    kubernetes:
      allowed_contexts: [ctx-a]
  inherits: {}
  added:
    kubernetes:
      allowed_contexts: [ctx-a]
"""


def _allowed_contexts(workspace: str):
    return skypilot_config.get_nested(
        ('workspaces', workspace, 'kubernetes', 'allowed_contexts'), None)


def _replay_job_config(monkeypatch, tmp_path) -> None:
    job_config = tmp_path / 'job.config_yaml'
    job_config.write_text(_JOB_CONFIG)
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, str(job_config))
    skypilot_config.reload_config()


def test_replayed_job_config_takes_server_allowed_contexts(
        server_config_file, monkeypatch, tmp_path):
    """A consolidated controller's request uses the workspaces' current
    allowed_contexts, not those saved when the job was submitted."""
    path, _ = server_config_file
    path.write_text(_SERVER_WORKSPACES)

    _replay_job_config(monkeypatch, tmp_path)

    assert _allowed_contexts('team') == ['ctx-a']
    assert _allowed_contexts('open') == ['ctx-a']
    # Unset on the server: the job's override goes, the global applies.
    assert _allowed_contexts('inherits') is None
    assert skypilot_config.get_nested(
        ('workspaces', 'inherits', 'kubernetes', 'namespace'), None) == 'ns-job'
    # A workspace the server no longer has keeps the job's value.
    assert _allowed_contexts('gone') == ['ctx-b']
    # One the job's file has no entry for still gets the server's value.
    assert _allowed_contexts('added') == ['ctx-a']
    # Only workspace values change.
    assert skypilot_config.get_nested(('kubernetes', 'allowed_contexts'),
                                      None) == ['ctx-a', 'ctx-b']
    with skypilot_config.local_active_workspace_ctx('team'):
        assert skypilot_config.get_workspace_cloud('kubernetes').get(
            'allowed_contexts') == ['ctx-a']

    # A later edit applies to the next request.
    path.write_text(_SERVER_WORKSPACES.replace('[ctx-a]', '[ctx-b]', 1))
    skypilot_config.reload_config()
    assert _allowed_contexts('team') == ['ctx-b']
    assert skypilot_config.get_server_allowed_contexts('team') == ['ctx-b']
    assert skypilot_config.get_server_allowed_contexts('inherits') is None


def test_replayed_job_config_takes_db_allowed_contexts(server_config_file,
                                                       monkeypatch, tmp_path):
    """Workspaces edited on a hosted server live in the config DB."""
    path, _ = server_config_file
    url = _sqlite_config_db(monkeypatch, _SERVER_WORKSPACES)
    path.write_text(f'db: {url}\n')

    _replay_job_config(monkeypatch, tmp_path)

    assert _allowed_contexts('team') == ['ctx-a']
    assert _allowed_contexts('inherits') is None


def test_job_config_without_workspaces_takes_server_allowed_contexts(
        server_config_file, monkeypatch, tmp_path):
    """A job submitted before any workspace was configured is narrowed too."""
    path, _ = server_config_file
    path.write_text(_SERVER_WORKSPACES)
    job_config = tmp_path / 'job.config_yaml'
    job_config.write_text('kubernetes:\n  allowed_contexts: [ctx-a, ctx-b]\n')
    monkeypatch.setenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, str(job_config))
    skypilot_config.reload_config()

    assert _allowed_contexts('added') == ['ctx-a']
    assert _allowed_contexts('inherits') is None
    with skypilot_config.local_active_workspace_ctx('added'):
        assert skypilot_config.get_workspace_cloud('kubernetes').get(
            'allowed_contexts') == ['ctx-a']


def test_job_config_outside_a_server_is_used_as_is(monkeypatch, tmp_path):
    """Outside an API server process the file is used as is."""
    monkeypatch.delenv(constants.ENV_VAR_IS_SKYPILOT_SERVER, raising=False)
    _replay_job_config(monkeypatch, tmp_path)

    assert _allowed_contexts('team') == ['ctx-a', 'ctx-b']
    assert _allowed_contexts('inherits') == ['ctx-a', 'ctx-b']
