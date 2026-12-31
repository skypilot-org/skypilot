"""Every node gets the cluster SSH key, with or without cloud credentials.

Each ``sky/templates/*-ray.yml.j2`` adds ``~/.ssh/sky-cluster-key`` to the
nodes' SSH config, and the head uses it to reach the workers (``mpirun``,
``pdsh``). The key reaches the nodes as a file mount. When that mount sat
inside the ``credentials`` loop, a launch that uploads no credential files
(Kubernetes alone, whose kubeconfig is not uploaded by default) rendered no
key, and SSH from the head to the workers failed with "Permission denied".

These tests render only the ``file_mounts`` block of each template, so they
cover every cloud without building each one's full set of variables.
"""
import pathlib
import re

import jinja2
import pytest
import yaml

_TEMPLATES_DIR = (pathlib.Path(__file__).resolve().parents[3] / 'sky' /
                  'templates')
_KEY_REMOTE_PATH = '~/.ssh/sky-cluster-key'
_FILE_MOUNTS_RE = re.compile(r'^file_mounts: \{\n.*?^\}\n', re.M | re.S)


def _templates_with_cluster_key():
    return sorted(p for p in _TEMPLATES_DIR.glob('*-ray.yml.j2')
                  if _KEY_REMOTE_PATH in p.read_text())


def _render_file_mounts(template_path, credentials):
    match = _FILE_MOUNTS_RE.search(template_path.read_text())
    assert match is not None, f'no file_mounts block in {template_path.name}'
    rendered = jinja2.Template(match.group(0)).render(
        sky_ray_yaml_remote_path='~/.sky/sky_ray.yml',
        sky_ray_yaml_local_path='/tmp/sky_ray.yml',
        sky_remote_path='/tmp/sky_wheels',
        sky_wheel_hash='WHEELHASH',
        sky_local_path='/tmp/local_wheel.whl',
        ssh_private_key='~/.ssh/sky-key',
        credentials=credentials,
    )
    return yaml.safe_load(rendered)['file_mounts']


def test_templates_found():
    # Guards the parametrization below against silently matching nothing.
    assert len(_templates_with_cluster_key()) >= 20


@pytest.mark.parametrize('template_path',
                         _templates_with_cluster_key(),
                         ids=lambda p: p.name)
@pytest.mark.parametrize(
    'credentials', [
        {},
        {
            '~/.aws/credentials': '/home/user/.aws/credentials'
        },
        {
            '~/.aws/credentials': '/home/user/.aws/credentials',
            '~/.config/gcloud': '/home/user/.config/gcloud',
        },
    ],
    ids=['no-credentials', 'one-credential', 'two-credentials'])
def test_cluster_key_is_mounted(template_path, credentials):
    file_mounts = _render_file_mounts(template_path, credentials)
    assert file_mounts.get(_KEY_REMOTE_PATH) == '~/.ssh/sky-key'
    for remote_path, local_path in credentials.items():
        assert file_mounts[remote_path] == local_path
