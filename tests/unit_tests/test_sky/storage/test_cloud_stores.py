"""Unit tests for generated cloud storage COPY commands."""

import json
import os
import pathlib
import subprocess
from typing import Any, Optional

import pytest

from sky import cloud_stores


def _write_executable(path: pathlib.Path, content: str) -> None:
    path.write_text(content, encoding='utf-8')
    path.chmod(0o755)


def _run_gcs_copy_command(
    tmp_path: pathlib.Path,
    monkeypatch,
    credentials: Optional[Any] = None,
    *,
    raw_credentials: Optional[str] = None,
    gcloud_exit_code: int = 0,
    platform: str = 'Linux',
) -> tuple[str, pathlib.Path]:
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    log_path = tmp_path / 'commands.log'
    credential_dir = tmp_path / 'credential files'
    credential_dir.mkdir()
    credential_path = credential_dir / 'adc.json'
    if raw_credentials is not None:
        credential_path.write_text(raw_credentials, encoding='utf-8')
    elif credentials is not None:
        credential_path.write_text(json.dumps(credentials), encoding='utf-8')

    _write_executable(
        bin_dir / 'uname',
        '#!/bin/bash\n'
        f'printf "%s\\n" "{platform}"\n',
    )
    _write_executable(
        bin_dir / 'gcloud',
        '#!/bin/bash\n'
        'printf "gcloud:%s\\n" "$*" >> "$SKYPILOT_TEST_LOG"\n'
        'exit "${SKYPILOT_TEST_GCLOUD_EXIT_CODE:-0}"\n',
    )
    _write_executable(
        bin_dir / 'gsutil',
        '#!/bin/bash\n'
        'printf "gsutil:%s\\n" "$*" >> "$SKYPILOT_TEST_LOG"\n'
        'printf "pass_credentials:%s\\n" '
        '"${CLOUDSDK_CORE_PASS_CREDENTIALS_TO_GSUTIL:-unset}" '
        '>> "$SKYPILOT_TEST_LOG"\n',
    )

    monkeypatch.setattr(cloud_stores.GcsCloudStorage, '_INSTALL_GSUTIL', 'true')
    env = os.environ.copy()
    env['PATH'] = f'{bin_dir}:{env["PATH"]}'
    env['GOOGLE_APPLICATION_CREDENTIALS'] = str(credential_path)
    env['SKYPILOT_TEST_LOG'] = str(log_path)
    env['SKYPILOT_TEST_GCLOUD_EXIT_CODE'] = str(gcloud_exit_code)

    command = cloud_stores.GcsCloudStorage().make_sync_file_command(
        'gs://private-bucket/object', '/tmp/object')
    subprocess.run(command,
                   shell=True,
                   check=True,
                   executable='/bin/bash',
                   env=env)
    return log_path.read_text(encoding='utf-8'), credential_path


def test_gcs_copy_uses_external_account_without_gcloud_activation(
        tmp_path, monkeypatch):
    log, credential_path = _run_gcs_copy_command(
        tmp_path,
        monkeypatch,
        {
            'type': 'external_account',
            'audience': '//iam.googleapis.com/projects/123/locations/global/'
                        'workloadIdentityPools/pool/providers/provider',
            'subject_token_type': 'urn:ietf:params:oauth:token-type:jwt',
            'token_url': 'https://sts.googleapis.com/v1/token',
            'credential_source': {
                'file': '/var/run/secrets/skypilot-gcp/token',
            },
        },
    )

    assert 'gcloud:' not in log
    assert f'Credentials:gs_external_account_file={credential_path}' in log
    assert 'pass_credentials:0' in log
    assert 'cp gs://private-bucket/object /tmp/object' in log


def test_gcs_copy_activates_service_account_from_configured_path(
        tmp_path, monkeypatch):
    log, credential_path = _run_gcs_copy_command(
        tmp_path,
        monkeypatch,
        {
            'type': 'service_account',
        },
    )

    assert 'gcloud:auth activate-service-account' in log
    assert f'--key-file={credential_path}' in log
    assert 'Credentials:gs_external_account_file=' not in log
    assert 'cp gs://private-bucket/object /tmp/object' in log


def test_gcs_copy_keeps_user_credential_fallback(tmp_path, monkeypatch):
    log, _ = _run_gcs_copy_command(
        tmp_path,
        monkeypatch,
        {
            'type': 'authorized_user',
            'client_id': 'client-id',
        },
        gcloud_exit_code=1,
    )

    assert 'gcloud:auth activate-service-account' in log
    assert 'Credentials:gs_external_account_file=' not in log
    assert 'cp gs://private-bucket/object /tmp/object' in log


@pytest.mark.parametrize(
    ('credentials', 'raw_credentials'),
    (
        (None, None),
        (None, '{invalid json'),
        (['external_account'], None),
    ),
)
def test_gcs_copy_falls_back_when_adc_is_not_external_account(
    tmp_path,
    monkeypatch,
    credentials,
    raw_credentials,
):
    log, credential_path = _run_gcs_copy_command(
        tmp_path,
        monkeypatch,
        credentials,
        raw_credentials=raw_credentials,
        gcloud_exit_code=1,
    )

    assert 'gcloud:auth activate-service-account' in log
    assert f'--key-file={credential_path}' in log
    assert 'Credentials:gs_external_account_file=' not in log
    assert 'cp gs://private-bucket/object /tmp/object' in log


@pytest.mark.parametrize(
    ('platform', 'has_multiprocessing_option'),
    (
        ('Linux', False),
        ('Darwin', True),
    ),
)
def test_external_account_copy_preserves_platform_gsutil_options(
    tmp_path,
    monkeypatch,
    platform,
    has_multiprocessing_option,
):
    log, _ = _run_gcs_copy_command(
        tmp_path,
        monkeypatch,
        {
            'type': 'external_account',
        },
        platform=platform,
    )

    assert 'gcloud:' not in log
    assert ('GSUtil:parallel_process_count=1'
            in log) is has_multiprocessing_option


def test_gcs_directory_copy_keeps_rsync_arguments(monkeypatch):
    monkeypatch.setattr(cloud_stores.GcsCloudStorage, '_INSTALL_GSUTIL', 'true')

    command = cloud_stores.GcsCloudStorage().make_sync_dir_command(
        'gs://private-bucket/prefix', '/tmp/prefix')

    assert 'rsync -e -r gs://private-bucket/prefix /tmp/prefix' in command


@pytest.mark.parametrize('name', ['x$(touch injected)', "x'$(touch injected)'"])
def test_gcs_is_directory_does_not_expand_shell_syntax_in_url(
        tmp_path, monkeypatch, name):
    """The URL can be a file mount source from the user's task, and the check
    runs in a local shell on the API server."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cloud_stores.GcsCloudStorage, '_INSTALL_GSUTIL', 'true')
    # Prints the URL back as its last line, like `gsutil ls -d` on an object.
    monkeypatch.setattr(cloud_stores.GcsCloudStorage, '_gsutil_command',
                        "printf '%s\\n'")
    url = f'gs://bucket/{name}'

    assert not cloud_stores.GcsCloudStorage().is_directory(url)
    assert not (tmp_path / 'injected').exists()


# S3-compatible stores that drive the AWS CLI from the SkyPilot runtime env,
# with a sample source URL for each.
_RUNTIME_AWSCLI_STORES = [
    (cloud_stores.R2CloudStorage, 'r2://bucket/object'),
    (cloud_stores.OciS3CloudStorage, 'oci://bucket/object'),
    (cloud_stores.NebiusCloudStorage, 'nebius://bucket/object'),
    (cloud_stores.CoreWeaveCloudStorage, 'cw://bucket/object'),
    (cloud_stores.VastDataCloudStorage, 'vastdata://bucket/object'),
]


def _run_runtime_awscli_command(tmp_path: pathlib.Path,
                                monkeypatch,
                                store_cls,
                                source: str,
                                *,
                                image_has_aws: bool = True,
                                runtime_has_aws: bool = False,
                                uv_exit_code: int = 0,
                                method: str = 'make_sync_file_command'):
    """Runs a store's download command against stub `aws` and `uv` binaries.

    The home directory is `tmp_path`, so the runtime env is
    `tmp_path/skypilot-runtime` and uv is `tmp_path/.local/bin/uv`. Each stub
    appends a line to the log; the stub uv "installs" the AWS CLI by writing
    a stub `aws` into the runtime env.
    """
    monkeypatch.setattr(cloud_stores.cloudflare, 'create_endpoint',
                        lambda: 'https://r2.example.com')
    monkeypatch.setattr(cloud_stores.vastdata, 'get_endpoint',
                        lambda: 'https://vast.example.com')
    monkeypatch.setattr(cloud_stores.nebius, 'storage_credentials_env',
                        lambda: '')
    log_path = tmp_path / 'commands.log'
    log_path.touch()
    runtime_bin = tmp_path / 'skypilot-runtime' / 'bin'
    runtime_aws = ('#!/bin/bash\n'
                   'printf "runtime-aws:%s\\n" "$*" >> "$SKYPILOT_TEST_LOG"\n')
    if runtime_has_aws:
        runtime_bin.mkdir(parents=True)
        _write_executable(runtime_bin / 'aws', runtime_aws)
    uv_dir = tmp_path / '.local' / 'bin'
    uv_dir.mkdir(parents=True)
    _write_executable(
        uv_dir / 'uv',
        '#!/bin/bash\n'
        'printf "uv:%s\\n" "$*" >> "$SKYPILOT_TEST_LOG"\n'
        '[ "$SKYPILOT_TEST_UV_EXIT_CODE" = 0 ] || '
        'exit "$SKYPILOT_TEST_UV_EXIT_CODE"\n'
        'mkdir -p "$VIRTUAL_ENV/bin"\n'
        f'cat > "$VIRTUAL_ENV/bin/aws" <<\'STUB\'\n{runtime_aws}STUB\n'
        'chmod +x "$VIRTUAL_ENV/bin/aws"\n',
    )
    image_bin = tmp_path / 'image-bin'
    image_bin.mkdir()
    if image_has_aws:
        _write_executable(
            image_bin / 'aws',
            '#!/bin/bash\n'
            'printf "image-aws:%s\\n" "$*" >> "$SKYPILOT_TEST_LOG"\n',
        )

    env = os.environ.copy()
    env.pop('SKY_RUNTIME_DIR', None)
    env['HOME'] = str(tmp_path)
    env['PATH'] = f'{image_bin}:{env["PATH"]}'
    env['SKYPILOT_TEST_LOG'] = str(log_path)
    env['SKYPILOT_TEST_UV_EXIT_CODE'] = str(uv_exit_code)

    command = getattr(store_cls(), method)(source, str(tmp_path / 'dest'))
    result = subprocess.run(command,
                            shell=True,
                            check=False,
                            executable='/bin/bash',
                            env=env,
                            capture_output=True,
                            text=True)
    return result, log_path.read_text(encoding='utf-8').splitlines()


@pytest.mark.parametrize('method',
                         ['make_sync_file_command', 'make_sync_dir_command'])
@pytest.mark.parametrize('store_cls,source', _RUNTIME_AWSCLI_STORES)
def test_runtime_awscli_installed_when_image_ships_aws(tmp_path, monkeypatch,
                                                       store_cls, source,
                                                       method):
    """An `aws` on the image's PATH must not skip the runtime install (#10125).

    These stores used to check `aws --version` and then execute the runtime
    env's binary, so on an image with its own AWS CLI the download failed with
    `.../skypilot-runtime/bin/aws: No such file or directory`. The image's CLI
    is also never used, since an old release can ignore the `endpoint_url` in
    the store's profile and send requests to AWS.
    """
    result, log = _run_runtime_awscli_command(tmp_path,
                                              monkeypatch,
                                              store_cls,
                                              source,
                                              method=method)

    assert result.returncode == 0, result.stderr
    assert [line.split(':')[0] for line in log] == ['uv', 'runtime-aws']
    assert log[0] == 'uv:pip install awscli'
    assert log[1].startswith('runtime-aws:s3 ')
    assert 's3://bucket/object' in log[1]


@pytest.mark.parametrize('store_cls,source', _RUNTIME_AWSCLI_STORES)
def test_runtime_awscli_reused_when_already_installed(tmp_path, monkeypatch,
                                                      store_cls, source):
    result, log = _run_runtime_awscli_command(tmp_path,
                                              monkeypatch,
                                              store_cls,
                                              source,
                                              runtime_has_aws=True)

    assert result.returncode == 0, result.stderr
    assert [line.split(':')[0] for line in log] == ['runtime-aws']


@pytest.mark.parametrize('store_cls,source', _RUNTIME_AWSCLI_STORES)
def test_runtime_awscli_failed_install_stops_download(tmp_path, monkeypatch,
                                                      store_cls, source):
    result, log = _run_runtime_awscli_command(tmp_path,
                                              monkeypatch,
                                              store_cls,
                                              source,
                                              image_has_aws=False,
                                              uv_exit_code=3)

    assert result.returncode == 3
    assert log == ['uv:pip install awscli']
