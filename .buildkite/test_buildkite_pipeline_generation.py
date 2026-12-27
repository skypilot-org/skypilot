"""This script tests the buildkite pipeline generation script.

It modifies the smoke test files to print the test name and return without
running the actual test code, then runs the pipeline generation script
and compares the output to the generated pipeline.

Some parameters in smoke tests requires credentials to setup, so we need to
run the tests with the credentials.

PYTHONPATH=$(pwd)/tests:$PYTHONPATH \
pytest -n 0 --dist no .buildkite/test_buildkite_pipeline_generation.py

"""

import os
import pathlib
import re
import subprocess
import tempfile

import pytest
import yaml


def _insert_test_tracers(content):
    """Matches any function definition starting with `def test_...(` possibly
    spanning multiple lines, and inserts print statements.

    1) print(function_name)
    2) If 'generic_cloud' is in the parameters, prints "generic_cloud: {generic_cloud}".
    3) return

    Each of these inserted lines is indented 4 spaces more than the
    function definition line.

    Caveats:
      • Very naive parameter parsing.
      • Splits by commas, then strips out type annotations and defaults.
      • If you have advanced signatures, you may need a more robust approach.
    """

    pattern = re.compile(r'^(\s*)(def\s+test_\w+\(.*?\)):\s*\n',
                         flags=re.MULTILINE | re.DOTALL)

    def replacer(match):
        base_indent = match.group(1)  # e.g. "    "
        signature = match.group(
            2)  # e.g. "def test_job_queue(generic_cloud: str, x=42)"

        # Indent our inserted lines 4 spaces beyond the function definition:
        deeper_indent = base_indent + '    '

        # Remove leading "def " so we can isolate function name + parameters
        # signature_no_def might be "test_job_queue(generic_cloud: str, x=42)"
        signature_no_def = signature[4:].strip()

        # Try splitting on the first "("
        try:
            func_name, raw_params = signature_no_def.split('(', 1)
            func_name = func_name.strip()
            # Remove trailing ")" if it exists
            if raw_params.endswith(')'):
                raw_params = raw_params[:-1]
            # Flatten newlines/spaces
            raw_params = re.sub(r'\s+', ' ', raw_params).strip()
        except ValueError:
            # If splitting fails, fallback
            func_name = signature_no_def
            raw_params = ''

        # --------------------------------------------------
        # Parse out parameter names (naively)
        # --------------------------------------------------
        # 1) Split on commas.
        # 2) For each piece, remove type annotations (":something")
        #    and default values ("=something").
        # 3) Strip off leading "*" or "**".
        # e.g. "generic_cloud: str" => "generic_cloud"
        #      "x=42" => "x"
        #      "**kwargs" => "kwargs"
        # --------------------------------------------------
        arg_list = []
        if raw_params:
            for piece in raw_params.split(','):
                piece = piece.strip()
                # Remove type annotations and defaults (split off first colon or equals)
                piece = re.split(r'[:=]', piece, 1)[0]
                # Remove leading "*" or "**"
                piece = piece.lstrip('*').strip()
                if piece:
                    arg_list.append(piece)

        # Build the lines to insert
        lines = []
        # Keep original definition line + colon
        lines.append(f"{base_indent}{signature}:")
        # 1) Print function name
        lines.append(
            f"{deeper_indent}print('\\n{func_name}\\n', file=sys.stderr, flush=True)"
        )
        # 2) Print generic_cloud if present
        if 'generic_cloud' in arg_list:
            lines.append(
                f"{deeper_indent}print(f'generic_cloud: {{generic_cloud}}', file=sys.stderr, flush=True)"
            )
        # 3) Return
        lines.append(f"{deeper_indent}return\n")

        return "\n".join(lines)

    updated_content = pattern.sub(replacer, content)
    return 'import sys\n' + updated_content


def _extract_test_names_from_pipeline(pipeline_path):
    with open(pipeline_path, 'r') as f:
        pipeline = yaml.safe_load(f)

    test_names = set()
    for step in pipeline['steps']:
        command = step['command']
        # Extract test name from pytest command
        # e.g. "pytest tests/smoke_tests/test_basic.py::test_example_app --aws"
        assert '::' in command
        test_name = command.split('::')[-1].split()[
            0]  # Split on space to remove args
        test_names.add(test_name)

    return test_names


def _extract_steps_from_pipeline(pipeline_path):
    """Extract all steps from a pipeline YAML file."""
    with open(pipeline_path, 'r') as f:
        pipeline = yaml.safe_load(f)

    all_steps = []
    for group in pipeline['steps']:
        if 'steps' in group:
            all_steps.extend(group['steps'])
        else:
            all_steps.append(group)
    return all_steps


def test_same_name_in_different_release_files():
    """Batch collection must keep both steps and scope markers to each file."""
    with tempfile.TemporaryDirectory(dir='tests/smoke_tests') as directory:
        first = pathlib.Path(directory) / 'test_batch_first.py'
        second = pathlib.Path(directory) / 'test_batch_second.py'
        first.write_text('import pytest\n'
                         '@pytest.mark.no_auto_retry\n'
                         'def test_shared(): pass\n')
        second.write_text('def test_shared(): pass\n')
        env = dict(os.environ)
        env['PYTHONPATH'] = f"{pathlib.Path.cwd()}/tests:{env.get('PYTHONPATH', '')}"
        subprocess.run([
            'python', '.buildkite/generate_pipeline.py', '--args',
            '--kubernetes --rootdir=tests', '--file_pattern',
            f'{first.name},{second.name}'
        ],
                       env=env,
                       check=True)
        steps = _extract_steps_from_pipeline(
            '.buildkite/pipeline_smoke_tests_release.yaml')
        assert len(steps) == 2
        for path, retry in [(first, False), (second, True)]:
            node_id = f'{os.path.relpath(path)}::test_shared'
            step, = [s for s in steps if node_id in s['command'].split()]
            assert step['retry']['automatic'] is retry


def test_no_auto_retry_marker():
    """Test that no_auto_retry marker works correctly.

    This test uses the actual test_kubernetes_container_status_unknown_status_refresh
    test which has the marker applied.
    """
    # Generate pipeline for the specific test
    env = dict(os.environ)
    env['PYTHONPATH'] = f"{pathlib.Path.cwd()}/tests:{env.get('PYTHONPATH', '')}"

    subprocess.run([
        'python', '.buildkite/generate_pipeline.py', '--args', '--kubernetes',
        '--file_pattern', 'test_cluster_job'
    ],
                   env=env,
                   check=True)

    # Check the generated pipeline
    pipeline_path = pathlib.Path('.buildkite/pipeline_smoke_tests_release.yaml')
    steps = _extract_steps_from_pipeline(pipeline_path)

    # Find steps for test_kubernetes_container_status_unknown_status_refresh
    target_steps = [
        s for s in steps
        if 'test_kubernetes_container_status_unknown_status_refresh' in s.get(
            'label', '')
    ]

    # Should have exactly 1 step
    assert len(target_steps) == 1, \
        f"Expected 1 step, got {len(target_steps)}"

    # Verify no_auto_retry is applied
    step = target_steps[0]
    retry = step.get('retry', {})
    assert retry.get('automatic') is False, \
        f"no_auto_retry step should have automatic=False: {retry}"
    assert retry.get('manual', {}).get('allowed') is True, \
        f"no_auto_retry step should allow manual retry: {retry}"


def test_concurrency_group_marker():
    """Test that a concurrency_group(name) marker serializes a test globally.

    The marker should make the generated step carry that concurrency_group with
    a limit of 1, so instances of the test serialize across all builds and
    pipelines while every other step is unaffected.
    """
    # The generator only walks tests/smoke_tests, so the marked test must live
    # there. Use a throwaway file (removed in the finally block) rather than
    # marking a real test, so no real test's CI concurrency is changed.
    test_file = pathlib.Path(
        'tests/smoke_tests/test_concurrency_group_marker_tmp.py')
    test_file.write_text('import pytest\n'
                         '\n'
                         '\n'
                         '@pytest.mark.kubernetes\n'
                         '@pytest.mark.concurrency_group("my-global-lock")\n'
                         'def test_concurrency_group_example():\n'
                         '    pass\n')
    try:
        env = dict(os.environ)
        env['PYTHONPATH'] = f"{pathlib.Path.cwd()}/tests:" \
                            f"{env.get('PYTHONPATH', '')}"

        subprocess.run([
            'python', '.buildkite/generate_pipeline.py', '--args',
            '--kubernetes', '--file_pattern',
            'test_concurrency_group_marker_tmp'
        ],
                       env=env,
                       check=True)

        pipeline_path = pathlib.Path(
            '.buildkite/pipeline_smoke_tests_release.yaml')
        steps = _extract_steps_from_pipeline(pipeline_path)

        target_steps = [
            s for s in steps
            if 'test_concurrency_group_example' in s.get('label', '')
        ]
        assert len(target_steps) == 1, \
            f"Expected 1 step, got {len(target_steps)}"

        step = target_steps[0]
        assert step.get('concurrency') == 1, \
            f"concurrency_group step should have concurrency 1: {step}"
        assert step.get('concurrency_group') == 'my-global-lock', \
            f"concurrency_group step should carry the marker name: {step}"
    finally:
        test_file.unlink(missing_ok=True)


def test_serve_flag_reaches_collection():
    """`--serve` selects the serve tests and nothing else.

    `--serve` is a conftest flag the generator's own parser does not define,
    so it has to pass through to `pytest --collect-only`. The parser used to
    accept abbreviated long options, and `--serve` is an unambiguous prefix of
    its `--serve-consolidation`: it was consumed as that flag, never reached
    the collection, and every test was scheduled with `--serve-consolidation`
    appended.
    """
    test_file = pathlib.Path('tests/smoke_tests/test_serve_flag_tmp.py')
    test_file.write_text('import pytest\n'
                         '\n'
                         '\n'
                         '@pytest.mark.serve\n'
                         'def test_serve_flag_serve():\n'
                         '    pass\n'
                         '\n'
                         '\n'
                         'def test_serve_flag_other():\n'
                         '    pass\n')
    try:
        env = dict(os.environ)
        env['PYTHONPATH'] = (f"{pathlib.Path.cwd()}/tests:"
                             f"{env.get('PYTHONPATH', '')}")
        pipeline_path = pathlib.Path(
            '.buildkite/pipeline_smoke_tests_release.yaml')
        for args, consolidation in [
            ('--kubernetes --serve', False),
            ('--kubernetes --serve --serve-consolidation', True)
        ]:
            pipeline_path.unlink(missing_ok=True)
            subprocess.run([
                'python', '.buildkite/generate_pipeline.py', '--args', args,
                '--file_pattern', 'test_serve_flag_tmp'
            ],
                           env=env,
                           check=True)
            steps = _extract_steps_from_pipeline(pipeline_path)
            labels = [s['label'] for s in steps]
            assert labels == ['test_serve_flag_serve on kubernetes'], \
                f'{args!r}: expected only the serve test, got {labels}'
            command = steps[0]['command']
            assert ('--serve-consolidation' in command) == consolidation, \
                f'{args!r}: unexpected command {command}'
    finally:
        test_file.unlink(missing_ok=True)


def _k_selected(args):
    """Return the test names the generator selects for `args`."""
    env = dict(os.environ)
    env['PYTHONPATH'] = f"{pathlib.Path.cwd()}/tests:{env.get('PYTHONPATH', '')}"
    pipeline_path = pathlib.Path('.buildkite/pipeline_smoke_tests_release.yaml')
    pipeline_path.unlink(missing_ok=True)
    subprocess.run([
        'python', '.buildkite/generate_pipeline.py', '--args', args,
        '--file_pattern', 'test_k_expression_tmp'
    ],
                   env=env,
                   check=True)
    # Not _extract_test_names_from_pipeline: that one assumes a flat step
    # list, and the release pipeline nests its steps under a group.
    return {
        step['command'].split('::')[-1].split()[0]
        for step in _extract_steps_from_pipeline(pipeline_path)
    }


def test_k_expression_is_pytests_own():
    """`-k` selects what pytest would select, operators included.

    The generator used to apply `-k` itself, as a substring test against the
    test function name and the file path. That could not express `or` / `and`
    / `not`: a compound expression matched nothing and the build died on an
    empty pipeline. It also saw less than pytest does -- pytest matches each
    test's parents and its markers as well as its own name.
    """
    test_file = pathlib.Path('tests/smoke_tests/test_k_expression_tmp.py')
    # A throwaway file rather than real tests, so the assertions below cannot
    # be broken by an unrelated rename. `no_hyperbolic` is a cloud-exclusion
    # marker: it is inert under --kubernetes, so it only serves as a keyword
    # here.
    test_file.write_text('import pytest\n'
                         '\n'
                         '\n'
                         '@pytest.mark.no_hyperbolic\n'
                         'def test_kexpr_alpha():\n'
                         '    pass\n'
                         '\n'
                         '\n'
                         'def test_kexpr_beta():\n'
                         '    pass\n'
                         '\n'
                         '\n'
                         'def test_kexpr_gamma():\n'
                         '    pass\n')
    try:
        alpha, beta, gamma = ('test_kexpr_alpha', 'test_kexpr_beta',
                              'test_kexpr_gamma')

        # A bare substring keeps working, so every existing -k in CI keeps
        # selecting what it selects today.
        assert _k_selected('--kubernetes -k test_kexpr_alpha') == {alpha}

        # The operators, which is what this is for.
        assert _k_selected(f'--kubernetes -k "{alpha} or {gamma}"') == {
            alpha, gamma
        }
        assert _k_selected(f'--kubernetes -k "test_kexpr and not {beta}"') == {
            alpha, gamma
        }

        # A parent's name counts: naming the module takes the whole file,
        # which is how `-k cli` picks up all of test_cli.py.
        assert _k_selected('--kubernetes -k test_k_expression_tmp') == {
            alpha, beta, gamma
        }

        # So does a marker's name -- the one place this selects more than the
        # old substring test did, since `no_hyperbolic` appears in neither the
        # function name nor the path.
        assert _k_selected('--kubernetes -k no_hyperbolic') == {alpha}
    finally:
        test_file.unlink(missing_ok=True)


def test_k_expression_reaches_unsplit_steps():
    """A step that was not split per parameter still carries the -k.

    Most parametrized functions get one step per parameter, each naming that
    parameter with its own -k. `test_mount_and_storage` is excluded from that
    split, so its node id alone does not say which parameters were selected --
    without the caller's expression the step re-collects the whole function
    and runs every parameter, which is not what `pytest -k` would do.
    """
    # The exclusion is keyed on the path containing `test_mount_and_storage`,
    # so the throwaway file has to be named into it.
    test_file = pathlib.Path(
        'tests/smoke_tests/test_mount_and_storage_kexpr_tmp.py')
    test_file.write_text(
        'import pytest\n'
        '\n'
        '\n'
        "@pytest.mark.parametrize('store', ['ALPHA', 'BETA'])\n"
        'def test_kexpr_store(store):\n'
        '    pass\n')
    try:
        env = dict(os.environ)
        env['PYTHONPATH'] = (f"{pathlib.Path.cwd()}/tests:"
                             f"{env.get('PYTHONPATH', '')}")
        pipeline_path = pathlib.Path(
            '.buildkite/pipeline_smoke_tests_release.yaml')
        pipeline_path.unlink(missing_ok=True)
        subprocess.run([
            'python', '.buildkite/generate_pipeline.py', '--args',
            '--kubernetes -k alpha', '--file_pattern',
            'test_mount_and_storage_kexpr_tmp'
        ],
                       env=env,
                       check=True)
        steps = _extract_steps_from_pipeline(pipeline_path)
        assert len(steps) == 1, f'expected one unsplit step, got {steps}'
        command = steps[0]['command']
        # Lowercase `alpha` against the `ALPHA` id: pytest's -k is
        # case-insensitive, and the step has to select the same way.
        assert '-k alpha' in command, \
            f'the step dropped the -k, so it would run every parameter: {command}'
    finally:
        test_file.unlink(missing_ok=True)


@pytest.mark.parametrize('args', [
    '',
    '--aws',
    '--gcp',
    '--azure',
    '--kubernetes',
    '--generic-cloud aws',
    '--generic-cloud gcp',
    '--managed-jobs',
    '--managed-jobs --serve',
    '--managed-jobs --aws',
])
def test_generate_same_as_pytest(args):
    # Get all test files from smoke_tests directory
    test_files = [
        f'tests/smoke_tests/{f}' for f in os.listdir('tests/smoke_tests')
        if f.endswith('.py') and f != 'test_quick_tests_core.py'
    ]

    pytest_tests = set()
    try:
        # Modify each test file to just print and return
        for test_file in test_files:
            with open(test_file, 'r') as f:
                content = f.read()

            modified_content = _insert_test_tracers(content)

            with open(test_file, 'w') as f:
                f.write(modified_content)

        # Get all test functions from pytest for all files
        pytest_output = subprocess.check_output(
            f"pytest ./tests/test_smoke.py {args}",
            stderr=subprocess.STDOUT,
            text=True,
            shell=True)
        pytest_tests = set(re.findall(r"test_\w+", pytest_output))

        # Generate pipeline and extract test functions using YAML parsing
        env = dict(os.environ)
        env['PYTHONPATH'] = f"{pathlib.Path.cwd()}/tests:" \
                            f"{env.get('PYTHONPATH', '')}"

        subprocess.run(
            ['python', '.buildkite/generate_pipeline.py', '--args', args],
            env=env,
            check=True)

        # Extract test names using YAML parsing
        pipeline_tests = _extract_test_names_from_pipeline(
            '.buildkite/pipeline_smoke_tests_release.yaml')

        # Compare the sets
        assert pytest_tests == pipeline_tests, \
            f'Mismatch between pytest tests {pytest_tests} and pipeline tests {pipeline_tests}'

    finally:
        # Restore original files using git
        subprocess.run(['git', 'reset', '--hard', 'HEAD'], check=True)
