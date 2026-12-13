"""Tests that controller launch-script env rendering is shell-injection-safe.

A user-controlled controller env value (e.g. SKYPILOT_USAGE_RUN_ID,
SKYPILOT_USER) must not reach a shell command unquoted, nor inject extra keys
into the controller task's YAML `envs:` block. The old code used repr()/single
quotes (which a value containing `'` escapes) and emitted raw YAML values
(which a newline escapes).
"""
import os
import pathlib
import subprocess
import tempfile

import jinja2
import pytest

import sky
from sky.utils import common_utils
from sky.utils import controller_utils
from sky.utils import yaml_utils


def _source_and_read(export_lines, names):
    """Writes `export` lines to a file, sources it, returns the env values.

    Any injected marker payload must NOT run while writing or sourcing.
    """
    with tempfile.TemporaryDirectory() as d:
        envfile = os.path.join(d, 'envfile')
        with open(envfile, 'w', encoding='utf-8') as f:
            f.write('\n'.join(export_lines) + '\n')
        probe = (f'source {envfile}; ' +
                 '; '.join(f'printf "%s\\n" "${n}"' for n in names))
        out = subprocess.run(['bash', '-c', probe],
                             check=True,
                             capture_output=True,
                             text=True).stdout
        return out.splitlines()


def test_build_env_export_cmds_is_injection_safe():
    # ' breaks the old repr() quoting; " and $() cover the other shapes; a
    # non-str value exercises the str() coercion (shlex.quote rejects non-str).
    # The payloads `touch` a marker inside the tempdir; if any ran, the marker
    # would exist.
    with tempfile.TemporaryDirectory() as d:
        marker = os.path.join(d, 'INJECTED')
        envs = {
            'SKYPILOT_USAGE_RUN_ID': f"x'$(touch {marker})'",
            'SKYPILOT_USER': f'y"$(touch {marker}2)"',
            'NUMERIC': 2,
            'PLAIN': 'normal-value',
        }
        cmds = controller_utils.build_env_export_cmds(envs)
        values = _source_and_read(
            cmds,
            ['SKYPILOT_USAGE_RUN_ID', 'SKYPILOT_USER', 'NUMERIC', 'PLAIN'])
        assert not os.path.exists(marker), 'env export executed an injection'
        assert not os.path.exists(marker +
                                  '2'), 'env export executed an injection'
        assert values[0] == f"x'$(touch {marker})'"
        assert values[1] == f'y"$(touch {marker}2)"'
        assert values[2] == '2'  # numeric coerced via str()
        assert values[3] == 'normal-value'


def _jobs_controller_env_write_block():
    """The real env-write heredoc block from jobs-controller.yaml.j2.

    Extracted from the template file (not a copy) so this test tracks the
    actual template. Returns the block as it sits inside the `run: |` YAML
    scalar (2-space indented).
    """
    path = (pathlib.Path(sky.__file__).parent / 'templates' /
            'jobs-controller.yaml.j2')
    lines = path.read_text(encoding='utf-8').splitlines()
    start = next(i for i, ln in enumerate(lines)
                 if 'python3' in ln and 'SKYPILOT_CONTROLLER_ENVS_EOF' in ln)
    # python3 line, the `{{ controller_envs | tojson }}` body, the closing EOF.
    return '\n'.join(lines[start:start + 3])


def test_jobs_controller_template_env_write_is_injection_safe():
    block = _jobs_controller_env_write_block()
    with tempfile.TemporaryDirectory() as d:
        marker = os.path.join(d, 'INJECTED')
        envfile = os.path.join(d, 'envfile')
        controller_envs = {
            'SKYPILOT_USAGE_RUN_ID': f"x'$(touch {marker})'",
            'SKYPILOT_USER': f'y"$(touch {marker}2)"',
            'NUMERIC': 7,
            'PLAIN': 'normal-value',
        }
        rendered = jinja2.Template(block).render(
            remote_env_file_path=envfile, controller_envs=controller_envs)
        # The YAML block scalar strips the common 2-space indent before the
        # shell sees it; replicate that so the heredoc delimiter lands at col 0.
        script = '\n'.join(ln[2:] if ln.startswith('  ') else ln
                           for ln in rendered.splitlines())
        subprocess.run(['bash', '-c', script], check=True)
        assert not os.path.exists(marker), 'template env-write injected'
        assert not os.path.exists(marker + '2'), 'template env-write injected'
        probe = (f'source {envfile}; printf "%s\\n" '
                 '"$SKYPILOT_USAGE_RUN_ID" "$NUMERIC" "$PLAIN"')
        out = subprocess.run(['bash', '-c', probe],
                             check=True,
                             capture_output=True,
                             text=True).stdout.splitlines()
        assert not os.path.exists(marker)
        assert out[0] == f"x'$(touch {marker})'"
        assert out[1] == '7'
        assert out[2] == 'normal-value'


_CONTROLLER_TEMPLATES = [
    'jobs-controller.yaml.j2',
    'jobs-controller-provision.yaml.j2',
    'sky-serve-controller.yaml.j2',
]


def _envs_block(template_name):
    """The controller-task `envs:` block from a controller template."""
    path = (pathlib.Path(sky.__file__).parent / 'templates' / template_name)
    lines = path.read_text(encoding='utf-8').splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip() == 'envs:')
    end = next(i for i in range(start, len(lines)) if 'endfor' in lines[i])
    return '\n'.join(lines[start:end + 1])


def _render(block):
    """Render a template block through SkyPilot's Jinja env (sky_yaml_scalar)."""
    return common_utils._get_sky_jinja_env().from_string(block)  # pylint: disable=protected-access


@pytest.mark.parametrize('template_name', _CONTROLLER_TEMPLATES)
def test_controller_template_envs_block_no_yaml_injection(template_name):
    # A newline (or a YAML line separator U+2028) in a user-controlled env
    # value OR name must not inject new YAML keys into the controller task's
    # `envs:` block (fill-template -> yaml load). A non-BMP character (emoji)
    # must round-trip without a PyYAML ScannerError (sky_yaml_scalar emits it
    # directly, not as an ensure_ascii surrogate pair).
    block = _envs_block(template_name)
    # chr(0x2028) = U+2028 LINE SEPARATOR, built via chr() so no raw separator
    # sits in this source file; YAML treats it as a line break.
    # Also includes DEL (0x7f) and a C1 control (0x80): json.dumps leaves these
    # raw, and PyYAML's reader would reject the stream unless they are escaped.
    value_payload = ('bob\nINJECTED_VAL: pwned' + chr(0x2028) +
                     'INJECTED_LS: x' + chr(0x85) + 'INJECTED_NEL: y' +
                     chr(0x7f) + chr(0x80) + '😀')
    name_payload = 'EVIL\nINJECTED_KEY: pwned'
    rendered = _render(block).render(controller_envs={
        'SKYPILOT_USER': value_payload,
        name_payload: 'x',
        'NUMERIC': 7,
    })
    # Parse with the production loader (CSafeLoader when available), which has a
    # stricter character reader than pure-Python SafeLoader.
    parsed = yaml_utils.safe_load(rendered)
    assert set(parsed) == {'envs'}, f'injected a top-level key: {parsed}'
    assert parsed['envs']['SKYPILOT_USER'] == value_payload
    assert parsed['envs'][name_payload] == 'x'
    assert 'INJECTED_VAL' not in parsed
    assert 'INJECTED_KEY' not in parsed
    assert 'INJECTED_LS' not in parsed
    assert 'INJECTED_NEL' not in parsed
    # sky_yaml_scalar keeps a numeric value numeric (same as the raw emit did).
    assert parsed['envs']['NUMERIC'] == 7


# Templates whose file_mounts block interpolates a user-controlled mount path.
_FILE_MOUNT_TEMPLATES = [
    'jobs-controller.yaml.j2',
    'sky-serve-controller.yaml.j2',
]


def _file_mounts_block(template_name):
    """The controller-task `file_mounts:` block from a controller template.

    The block ends at the next top-level YAML key (e.g. `run:`), NOT at a
    column-0 Jinja control line such as `{%- if use_tls %}` -- those control
    lines and the mount entries they guard are part of the block and must be
    tested.
    """
    path = (pathlib.Path(sky.__file__).parent / 'templates' / template_name)
    lines = path.read_text(encoding='utf-8').splitlines()
    start = next(
        i for i, ln in enumerate(lines) if ln.strip() == 'file_mounts:')
    end = next(i for i in range(start + 1, len(lines))
               if lines[i] and not lines[i][0].isspace() and
               not lines[i].lstrip().startswith('{%'))
    return '\n'.join(lines[start:end])


@pytest.mark.parametrize('template_name', _FILE_MOUNT_TEMPLATES)
def test_controller_template_file_mounts_no_yaml_injection(template_name):
    # A newline in a user-supplied file-mount destination path (reachable in
    # non-consolidation, no-cloud-storage mode) must not inject new YAML keys
    # into the controller task's `file_mounts:` block. The serve template also
    # mounts user-supplied TLS key/cert paths inside a `{% if use_tls %}` block;
    # render with use_tls=True and a malicious local TLS path to cover them too.
    block = _file_mounts_block(template_name)
    evil_dest = '/data\nINJECTED_MOUNT: pwned'
    # The trailing `x:` keeps the raw render valid YAML, so a missing filter
    # shows up as an injected key rather than a ScannerError.
    evil_key = '/tls/key\nINJECTED_KEY: pwned\nx:'
    evil_cert = '/tls/crt\nINJECTED_CERT: pwned\ny:'
    # Consolidation on + no optional configs => only the always-rendered rows
    # plus the user-controlled file mount are emitted.
    rendered = _render(block).render(
        remote_original_user_yaml_path='/r/orig.yaml',
        original_user_dag_path='/l/orig.yaml',
        remote_user_yaml_path='/r/user.yaml',
        user_yaml_path='/l/user.yaml',
        remote_task_yaml_path='/r/task.yaml',
        local_task_yaml_path='/l/task.yaml',
        local_user_config_path=None,
        modified_catalogs={},
        local_to_controller_file_mounts={evil_dest: '/l/mount'},
        is_consolidation_mode=True,
        consolidation_mode_job_id=1,
        local_plugins_config_path=None,
        use_tls=True,
        remote_tls_keyfile='/r/tls.key',
        local_tls_keyfile=evil_key,
        remote_tls_certfile='/r/tls.crt',
        local_tls_certfile=evil_cert,
    )
    parsed = yaml_utils.safe_load(rendered)
    assert set(parsed) == {'file_mounts'}, f'injected a top-level key: {parsed}'
    assert parsed['file_mounts'][evil_dest] == '/l/mount'
    assert 'INJECTED_MOUNT' not in parsed
    if template_name == 'sky-serve-controller.yaml.j2':
        assert 'use_tls' in block
        assert parsed['file_mounts']['/r/tls.key'] == evil_key
        assert parsed['file_mounts']['/r/tls.crt'] == evil_cert


def test_contains_control_or_line_break():
    # The trust-boundary guard used for request env vars and the serve
    # entrypoint: rejects control chars and the three YAML line-break code
    # points, accepts ordinary text (incl. non-BMP).
    assert not common_utils.contains_control_or_line_break('normal-value.v1')
    assert not common_utils.contains_control_or_line_break('训练😀')
    for bad in [
            '\n', '\r', '\t', '\x00', '\x7f', '\x80', '\x85', '\x9f',
            chr(0x2028),
            chr(0x2029)
    ]:
        assert common_utils.contains_control_or_line_break('a' + bad + 'b'), bad
