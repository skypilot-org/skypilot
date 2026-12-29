"""Nebius Object Storage reads ~/.nebius/s3.* first, then ~/.aws."""
import os
import pathlib
import subprocess
from unittest import mock

import botocore.configloader
import botocore.exceptions
import pytest

from sky import check
from sky import cloud_stores
from sky import clouds
from sky.adaptors import nebius
from sky.clouds import nebius as nebius_cloud
from sky.data import storage
from sky.utils import annotations
from sky.utils import registry

_OWN_ENDPOINT = 'https://storage.own.example'
_LEGACY_ENDPOINT = 'https://storage.legacy.example'
_OWN_ENV = ('AWS_SHARED_CREDENTIALS_FILE=~/.nebius/s3.credentials '
            'AWS_CONFIG_FILE=~/.nebius/s3.config ')


def _write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _credentials(key: str) -> str:
    return (f'[nebius]\naws_access_key_id = {key}\n'
            f'aws_secret_access_key = {key}-secret\n')


def _config(endpoint: str) -> str:
    return f'[profile nebius]\nendpoint_url = {endpoint}\nregion = r\n'


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    for name in ('AWS_SHARED_CREDENTIALS_FILE', 'AWS_CONFIG_FILE',
                 'AWS_PROFILE', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY',
                 'AWS_ENDPOINT_URL'):
        monkeypatch.delenv(name, raising=False)

    def clear():
        nebius._session.cache_clear()
        nebius._client.cache_clear()
        nebius._resource.cache_clear()
        annotations.clear_request_level_cache()

    clear()
    yield tmp_path
    clear()


def _own(home, credentials=True, config=True):
    if credentials:
        _write(home / '.nebius/s3.credentials', _credentials('OWNKEY'))
    if config:
        _write(home / '.nebius/s3.config', _config(_OWN_ENDPOINT))


def _legacy(home):
    _write(
        home / '.aws/credentials', '[default]\naws_access_key_id = AWSKEY\n'
        'aws_secret_access_key = AWSKEY-secret\n' + _credentials('LEGACYKEY'))
    _write(home / '.aws/config', _config(_LEGACY_ENDPOINT))


def _no_section(home):
    _write(home / '.nebius/s3.credentials', '[other]\naws_access_key_id = x\n')
    _write(home / '.nebius/s3.config', _config(_OWN_ENDPOINT))


@pytest.mark.parametrize('setup,expected', [
    (lambda h: None, None),
    (_legacy, None),
    (_own, ('~/.nebius/s3.credentials', '~/.nebius/s3.config')),
    (lambda h: (_own(h), _legacy(h)),
     ('~/.nebius/s3.credentials', '~/.nebius/s3.config')),
    (lambda h: _own(h, config=False), None),
    (lambda h: _own(h, credentials=False), None),
    (_no_section, None),
],
                         ids=[
                             'none', 'legacy', 'own', 'both', 'own-no-config',
                             'own-no-credentials', 'own-no-section'
                         ])
def test_storage_credential_files(home, setup, expected):
    setup(home)
    assert nebius.storage_credential_files() == expected


_KEYS = 'aws_access_key_id = x\naws_secret_access_key = y\n'


# 'error': botocore cannot parse the files; they are still picked, so the
# parse error surfaces instead of a silent switch to ~/.aws.
@pytest.mark.parametrize('credentials,config,expected', [
    ('[nebius]\n' + _KEYS, '[profile nebius]\nregion = r\n', True),
    ('[nebius]\n' + _KEYS, '[profile "nebius"]\nregion = r\n', True),
    ('[nebius]\n' + _KEYS, '[profile   nebius]\nregion = r\n', True),
    ('[default]\n' + _KEYS + '# [nebius]\n', '[profile nebius]\nregion = r\n',
     False),
    ('[nebius]\n' + _KEYS, '[default]\nregion = r\n; [profile nebius]\n',
     False),
    ('[nebius-old]\n' + _KEYS, '[profile nebius]\nregion = r\n', False),
    ('[nebius]\n' + _KEYS, '[profile nebius-dev]\nregion = r\n', False),
    ('[nebius]\n' + _KEYS, '[nebius]\nregion = r\n', False),
    ('[nebius]\n' + _KEYS + '[nebius]\n' + _KEYS,
     '[profile nebius]\nregion = r\n', 'error'),
    ('[nebius]\n' + _KEYS + _KEYS, '[profile nebius]\nregion = r\n', 'error'),
    ('[nebius]\n' + _KEYS, 'region = r\n[profile nebius]\n', 'error'),
],
                         ids=[
                             'plain', 'quoted-profile', 'spaced-profile',
                             'commented-credentials', 'commented-config',
                             'other-credentials-name', 'other-profile-name',
                             'config-without-profile-prefix',
                             'duplicate-section', 'duplicate-key',
                             'key-before-header'
                         ])
def test_storage_credential_files_parse_like_botocore(home, credentials, config,
                                                      expected):
    _write(home / '.nebius/s3.credentials', credentials)
    _write(home / '.nebius/s3.config', config)
    picked = nebius.storage_credential_files() is not None
    assert picked == (expected is not False)

    # botocore, which boto3 and the aws CLI use, agrees.
    def botocore_sees():
        try:
            creds = botocore.configloader.raw_config_parse(
                str(home / '.nebius/s3.credentials'))
            profiles = botocore.configloader.build_profile_map(
                botocore.configloader.raw_config_parse(
                    str(home / '.nebius/s3.config')))['profiles']
        except botocore.exceptions.ConfigParseError:
            return 'error'
        return 'nebius' in creds and 'nebius' in profiles

    assert botocore_sees() == expected


def test_session_reads_own_files_over_env(home, monkeypatch):
    _own(home)
    decoy = home / 'decoy'
    _write(decoy / 'credentials', _credentials('DECOYKEY'))
    _write(decoy / 'config', _config('https://decoy.example'))
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE',
                       str(decoy / 'credentials'))
    monkeypatch.setenv('AWS_CONFIG_FILE', str(decoy / 'config'))

    creds = nebius.get_nebius_credentials(nebius.session())
    assert creds.access_key == 'OWNKEY'
    assert nebius.client('s3').meta.endpoint_url == _OWN_ENDPOINT
    assert (
        nebius.resource('s3').meta.client.meta.endpoint_url == _OWN_ENDPOINT)


def test_session_client_resource_follow_the_files(home):
    _legacy(home)

    def seen():
        return (nebius.get_nebius_credentials(nebius.session()).access_key,
                nebius.client('s3').meta.endpoint_url,
                nebius.resource('s3').meta.client.meta.endpoint_url)

    assert seen() == ('LEGACYKEY', _LEGACY_ENDPOINT, _LEGACY_ENDPOINT)
    # Created at runtime, e.g. by an upload: no restart, no cache clear.
    _own(home)
    assert seen() == ('OWNKEY', _OWN_ENDPOINT, _OWN_ENDPOINT)
    (home / '.nebius/s3.credentials').unlink()
    assert seen() == ('LEGACYKEY', _LEGACY_ENDPOINT, _LEGACY_ENDPOINT)


def test_session_client_resource_follow_a_key_rotation(home):
    _own(home)

    def seen():
        return (nebius.get_nebius_credentials(nebius.session()).access_key,
                nebius.client('s3')._request_signer._credentials.access_key,
                nebius.resource(
                    's3').meta.client._request_signer._credentials.access_key,
                nebius.client('s3').meta.endpoint_url)

    assert seen() == ('OWNKEY', 'OWNKEY', 'OWNKEY', _OWN_ENDPOINT)
    # Same paths, same sizes: only the stat stamp tells the caches apart.
    credentials = home / '.nebius/s3.credentials'
    config = home / '.nebius/s3.config'
    _write(credentials, _credentials('NEWKEY'))
    _write(config, _config(_OWN_ENDPOINT.replace('own', 'new')))
    for path in (credentials, config):
        mtime = path.stat().st_mtime_ns + 10**9
        os.utime(path, ns=(mtime, mtime))
    new_endpoint = _OWN_ENDPOINT.replace('own', 'new')
    assert seen() == ('NEWKEY', 'NEWKEY', 'NEWKEY', new_endpoint)


def _nebius_only_mounts():
    others = [
        c for c in registry.CLOUD_REGISTRY.values()
        if not isinstance(c, clouds.Nebius)
    ]
    with mock.patch.object(check.cloudflare,
                           'check_storage_credentials',
                           return_value=(False, None)):
        return check.get_cloud_credential_file_mounts(excluded_clouds=others)


def test_own_files_keep_aws_keys_off_the_nebius_mount(home):
    # AWS excluded (e.g. aws.remote_identity: NO_UPLOAD) and ~/.aws holds an
    # AWS key: only the own files may reach the cluster.
    _legacy(home)
    _own(home)
    mounts = _nebius_only_mounts()
    assert '~/.nebius/s3.credentials' in mounts
    assert '~/.nebius/s3.config' in mounts
    assert not [k for k in mounts if k.startswith('~/.aws')]


def test_legacy_profile_still_mounts_aws(home):
    # Baseline arm: the same check sees ~/.aws when it is the only source.
    _legacy(home)
    mounts = _nebius_only_mounts()
    assert '~/.aws/credentials' in mounts
    assert '~/.aws/config' in mounts
    assert not [k for k in mounts if 's3.' in k]


@pytest.mark.parametrize('setup,enabled', [(lambda h: None, False),
                                           (_legacy, True), (_own, True)],
                         ids=['none', 'legacy', 'own'])
def test_storage_check(home, setup, enabled):
    setup(home)
    ok, hint = nebius_cloud.Nebius._check_storage_credentials()
    assert ok is enabled
    if not enabled:
        assert ('AWS_SHARED_CREDENTIALS_FILE=~/.nebius/s3.credentials '
                'AWS_CONFIG_FILE=~/.nebius/s3.config aws configure '
                '--profile nebius') in hint
        assert 'endpoint_url' in hint


@pytest.mark.parametrize('own', [True, False], ids=['own', 'legacy'])
def test_cli_commands_carry_the_own_files(home, own, monkeypatch):
    monkeypatch.chdir(home)
    (_own if own else _legacy)(home)
    cloud_storage = cloud_stores.NebiusCloudStorage()
    for cmd in (cloud_storage.make_sync_dir_command('nebius://b/d', '/tmp/d'),
                cloud_storage.make_sync_file_command('nebius://b/f', '/tmp/f')):
        aws_cmd = cmd.split(' && ')[-1]
        if own:
            assert aws_cmd.startswith(_OWN_ENV), aws_cmd
        else:
            assert 'AWS_SHARED_CREDENTIALS_FILE' not in aws_cmd, aws_cmd

    store = _store()
    commands = _store_commands(store)
    assert set(commands) == {
        'delete_bucket', 'delete_sub_path', 'upload_files', 'upload_dir',
        'get_bucket_hint'
    }
    for name, cmd in commands.items():
        if own:
            for env in _OWN_ENV.split():
                assert env in cmd, (name, cmd)
        else:
            assert 'AWS_SHARED_CREDENTIALS_FILE' not in cmd, (name, cmd)
            assert 'AWS_CONFIG_FILE' not in cmd, (name, cmd)

    mount = store.mount_command('/mnt/b')
    if own:
        assert ('AWS_SHARED_CREDENTIALS_FILE=~/.nebius/s3.credentials '
                'AWS_PROFILE=nebius') in mount
    else:
        assert 'AWS_SHARED_CREDENTIALS_FILE' not in mount
        assert 'AWS_PROFILE=nebius' in mount


def _store():
    """A NebiusStore as reconstruction builds it, without cloud calls."""
    with mock.patch.object(storage.NebiusStore, '_validate'), \
            mock.patch.object(storage.NebiusStore, 'initialize'):
        store = storage.NebiusStore(name='b',
                                    source=None,
                                    _bucket_sub_path='sub')
    store.bucket = mock.Mock()
    store.bucket.name = 'b'
    store.client = mock.Mock()
    return store


def _store_commands(store):
    commands = {}

    def capture(name):

        def run(command, *args, **kwargs):
            del args, kwargs
            commands[name] = command
            return True

        return run

    with mock.patch.object(store,
                           '_execute_remove_command',
                           side_effect=capture('delete_bucket')):
        store._delete_bucket('b')
    with mock.patch.object(store,
                           '_execute_remove_command',
                           side_effect=capture('delete_sub_path')):
        store._delete_bucket_sub_path('b', 'sub')

    src = pathlib.Path(store.name + '-src').absolute()
    src.mkdir(exist_ok=True)

    def upload(source_paths, file_cmd, dir_cmd, *args, **kwargs):
        del source_paths, args, kwargs
        commands['upload_files'] = file_cmd(str(src), ['a.txt'])
        commands['upload_dir'] = dir_cmd(str(src), 'dir')

    with mock.patch.object(storage.data_utils,
                           'parallel_upload',
                           side_effect=upload):
        store.batch_aws_rsync([src])

    store.source = None
    store.client.head_bucket.side_effect = botocore.exceptions.ClientError(
        {'Error': {
            'Code': '403'
        }}, 'HeadBucket')
    with pytest.raises(storage.exceptions.StorageBucketGetError) as e:
        store._get_bucket()
    commands['get_bucket_hint'] = str(e.value)
    return commands


def test_store_rebuilt_from_a_handle_rereads_the_files(home):
    _legacy(home)
    assert _store().config.credentials_file is None
    _own(home)
    rebuilt = _store()
    assert rebuilt.config.credentials_file == '~/.nebius/s3.credentials'
    assert rebuilt.config.config_file == '~/.nebius/s3.config'


def test_own_env_prefix_runs_in_a_shell(home):
    # The prefix relies on unquoted ~; a quoted path would not expand.
    _own(home)
    out = subprocess.run(
        f'{nebius.storage_credentials_env()}sh -c '
        '\'cat "$AWS_SHARED_CREDENTIALS_FILE" "$AWS_CONFIG_FILE"\'',
        shell=True,
        check=True,
        capture_output=True,
        text=True,
        env={
            'HOME': str(home),
            'PATH': '/usr/bin:/bin'
        }).stdout
    assert 'OWNKEY' in out and _OWN_ENDPOINT in out
    assert nebius.storage_credentials_env() == _OWN_ENV
