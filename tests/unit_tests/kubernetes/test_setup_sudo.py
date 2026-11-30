"""Shell regression tests for Kubernetes setup privilege handling."""

from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize('uid,has_sudo', [('0', False), ('1000', True),
                                          ('1000', False)])
def test_setup_sudo(tmp_path: Path, uid: str, has_sudo: bool) -> None:
    template = (Path(__file__).parents[3] /
                'sky/templates/kubernetes-ray.yml.j2').read_text()
    prelude = template.split('setup_commands:',
                             1)[1].split('  - |', 1)[1].split(
                                 '{%- for initial_setup_command', 1)[0]
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name in ('bash',):
        (bin_dir / name).symlink_to(shutil.which(name))
    stubs = f'id() {{ printf "{uid}\\n"; }};'
    if has_sudo:
        stubs += ' sudo() { "$@"; };'
    (tmp_path / '.bashrc').write_text('alias sudo=""\n')
    command = ('true && ([ -f ~/.bashrc ] && source ~/.bashrc || true)'
               f' && PATH={bin_dir} && export PATH OMP_NUM_THREADS=1 '
               f'PYTHONWARNINGS=ignore && {stubs} (' + prelude +
               '\nsudo bash -c \'printf setup-ok\')')
    result = subprocess.run(['/bin/bash', '--login', '-c', '-i', command],
                            env={'HOME': str(tmp_path)},
                            check=False,
                            capture_output=True,
                            text=True)
    if uid == '0' or has_sudo:
        assert result.returncode == 0, result.stderr
        assert result.stdout.endswith('setup-ok')
    else:
        assert result.returncode == 127
        assert 'sudo: command not found' in result.stderr
