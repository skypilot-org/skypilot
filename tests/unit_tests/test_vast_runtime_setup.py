"""Tests for the Vast container runtime setup template."""
import os
from pathlib import Path
import shutil
import subprocess

import jinja2
import pytest
import yaml

from sky.skylet import constants


@pytest.mark.parametrize(('systemd_running', 'patch_installed'),
                         [(False, False), (True, True)])
def test_vast_root_runtime_setup(tmp_path, systemd_running, patch_installed):
    """Run setup as root on minimal and fully equipped containers."""
    template = jinja2.Template(
        (Path(__file__).parents[2] /
         'sky/templates/vast-ray.yml.j2').read_text(encoding='utf-8'))
    rendered = template.render(
        num_nodes=1,
        create_instance_kwargs={},
        credentials={},
        docker_login_config=None,
        initial_setup_commands=['sudo true;'],
        ssh_max_sessions_config=constants.SET_SSH_MAX_SESSIONS_CONFIG_CMD)
    command, = yaml.safe_load(rendered)['setup_commands']

    etc = tmp_path / 'etc'
    (etc / 'security').mkdir(parents=True)
    (etc / 'ssh').mkdir()
    systemd = tmp_path / 'run' / 'systemd' / 'system'
    if systemd_running:
        systemd.mkdir(parents=True)
        (etc / 'systemd').mkdir()
        (etc / 'systemd' / 'system.conf').touch()

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for tool in ('bash', 'grep', 'mkdir', 'touch'):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    for tool, script in {
            'apt-get': 'printf "%s\n" "$*" >> "$HOME/apt-get.log"',
            'id': 'echo 0',
            'sudo': 'echo "unexpected sudo" >&2; exit 127',
            'systemctl': 'printf "%s\n" "$*" >> "$HOME/systemctl.log"',
    }.items():
        executable = bin_dir / tool
        executable.write_text(f'#!/bin/sh\n{script}\n', encoding='utf-8')
        executable.chmod(0o755)
    if patch_installed:
        (bin_dir / 'patch').symlink_to('/bin/true')
    command = command.replace('/etc/',
                              f'{etc}/').replace('/run/systemd/system',
                                                 str(systemd))
    result = subprocess.run(
        ['bash', '-ec', command],
        env=dict(os.environ, HOME=str(tmp_path), PATH=str(bin_dir)),
        check=True,
        capture_output=True,
        text=True,
    )

    assert 'unexpected sudo' not in result.stderr
    assert 'MaxSessions 200' in (etc / 'ssh' / 'sshd_config').read_text()
    assert 'hard nofile 1048576' in (etc / 'security' / 'limits.d' /
                                     '99-skypilot.conf').read_text()
    systemctl_calls = (tmp_path / 'systemctl.log').read_text()
    assert ('set-property' in systemctl_calls) == systemd_running
    assert ('daemon-reload' in systemctl_calls) == systemd_running
    apt_log = tmp_path / 'apt-get.log'
    if patch_installed:
        assert not apt_log.exists()
    else:
        assert apt_log.read_text().splitlines() == [
            'update', 'install -y patch'
        ]
