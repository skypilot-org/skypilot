"""Unit tests for sky.provision.gcp.instance_utils."""

import pytest

from sky.provision.gcp import instance_utils


@pytest.mark.parametrize('create', [True, False])
def test_tpu_node_command_does_not_expand_shell_syntax(tmp_path, monkeypatch,
                                                       create):
    """The TPU name and runtime version come from the user's task, and the
    gcloud command runs in a local shell on the API server."""
    monkeypatch.chdir(tmp_path)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    args_log = tmp_path / 'gcloud_args'
    gcloud = bin_dir / 'gcloud'
    gcloud.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {args_log}\n',
                      encoding='utf-8')
    gcloud.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}:/usr/bin:/bin')
    tpu_name = 'tpu$(touch injected)'
    version = 'v$(touch injected)'
    config = {
        'name': tpu_name,
        'acceleratorType': 'v2-8',
        'runtimeVersion': version,
    }

    if create:
        instance_utils.create_tpu_node('proj', 'us-central1-b', config, 'vpc')
    else:
        instance_utils.delete_tpu_node('proj', 'us-central1-b', config)

    assert not (tmp_path / 'injected').exists()
    args = args_log.read_text(encoding='utf-8').splitlines()
    assert tpu_name in args
    if create:
        assert f'--version={version}' in args


@pytest.mark.parametrize('create', [True, False])
def test_tpu_node_command_handles_numeric_yaml_values(tmp_path, monkeypatch,
                                                      create):
    """The provider config is a YAML round-trip, so a value like
    runtimeVersion '2.1' or a numeric name is read back as a float/int.
    shlex.quote() rejects non-str, so the fields are str()-ed first; without
    that, create and delete raise TypeError (regression on `sky down`)."""
    monkeypatch.chdir(tmp_path)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    args_log = tmp_path / 'gcloud_args'
    gcloud = bin_dir / 'gcloud'
    gcloud.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {args_log}\n',
                      encoding='utf-8')
    gcloud.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}:/usr/bin:/bin')
    config = {
        'name': 1234,  # numeric name -> int after YAML round-trip
        'acceleratorType': 'v2-8',
        'runtimeVersion': 2.1,  # '2.1' -> float after YAML round-trip
    }

    if create:
        instance_utils.create_tpu_node('proj', 'us-central1-b', config, 'vpc')
    else:
        instance_utils.delete_tpu_node('proj', 'us-central1-b', config)

    args = args_log.read_text(encoding='utf-8').splitlines()
    assert '1234' in args
    if create:
        assert '--version=2.1' in args
