"""Unit tests for dag_utils functions."""

import pytest

from sky import dag as dag_lib
from sky import task as task_lib
from sky.jobs.server import core as jobs_core
from sky.utils import dag_utils


class TestDumpChainDagToYamlStr:
    """Test dump_chain_dag_to_yaml_str function with user-specified YAML handling."""

    def test_dump_chain_dag_with_use_user_specified_yaml_false(self):
        """Test dumping chain DAG with use_user_specified_yaml=False (default)."""
        # Create a DAG with a task containing secrets
        dag = dag_lib.Dag()
        dag.name = 'test-dag'

        task = task_lib.Task(run='echo hello',
                             envs={'PUBLIC_VAR': 'public-value'},
                             secrets={
                                 'SECRET_KEY': 'secret-value',
                                 'API_TOKEN': 'api-token-123'
                             })
        dag.add(task)

        # Test default behavior (should not redact)
        yaml_str = dag_utils.dump_chain_dag_to_yaml_str(dag)

        # Verify secrets are not redacted
        assert 'secret-value' in yaml_str
        assert 'api-token-123' in yaml_str
        assert '<redacted>' not in yaml_str

        # Verify envs are preserved
        assert 'public-value' in yaml_str

    def test_dump_chain_dag_with_use_user_specified_yaml_true(self):
        """Test dumping chain DAG with use_user_specified_yaml=True."""
        # Create a DAG with a task containing secrets
        dag = dag_lib.Dag()
        dag.name = 'test-dag'

        task = task_lib.Task(run='echo hello',
                             envs={'PUBLIC_VAR': 'public-value'},
                             secrets={
                                 'SECRET_KEY': 'secret-value',
                                 'API_TOKEN': 'api-token-123'
                             })
        dag.add(task)

        # Test with explicit redaction
        yaml_str = dag_utils.dump_chain_dag_to_yaml_str(
            dag, use_user_specified_yaml=True)

        # Verify secrets are redacted
        assert 'secret-value' not in yaml_str
        assert 'api-token-123' not in yaml_str
        assert '<redacted>' in yaml_str

        # Verify envs are preserved
        assert 'public-value' in yaml_str

    def test_dump_chain_dag_with_mixed_secret_types(self):
        """Test dumping chain DAG with mixed secret value types."""
        # Create a DAG with a task containing different types of secrets
        dag = dag_lib.Dag()
        dag.name = 'test-dag'

        task = task_lib.Task(run='echo hello',
                             secrets={
                                 'STRING_SECRET': 'secret-string',
                                 'NUMERIC_SECRET': 5432,
                                 'BOOLEAN_SECRET': True,
                                 'NULL_SECRET': None
                             })
        dag.add(task)

        # Test with redaction enabled
        yaml_str_redacted = dag_utils.dump_chain_dag_to_yaml_str(
            dag, use_user_specified_yaml=True)

        # String values should be redacted
        assert 'secret-string' not in yaml_str_redacted
        assert '<redacted>' in yaml_str_redacted

        # All values should be redacted (including non-string values)
        assert '5432' not in yaml_str_redacted
        # Note: we avoid checking for 'true'/'null' as they may appear elsewhere in YAML
        # The key check is that <redacted> appears and original secret values don't

        # Test without redaction
        yaml_str_no_redact = dag_utils.dump_chain_dag_to_yaml_str(
            dag, use_user_specified_yaml=False)

        # All values should be preserved
        assert 'secret-string' in yaml_str_no_redact
        assert '5432' in yaml_str_no_redact
        assert 'true' in yaml_str_no_redact.lower()

    def test_dump_chain_dag_no_secrets(self):
        """Test dumping chain DAG when no secrets are present."""
        # Create a DAG with a task containing only envs
        dag = dag_lib.Dag()
        dag.name = 'test-dag'

        task = task_lib.Task(run='echo hello',
                             envs={
                                 'DEBUG': 'true',
                                 'PORT': '8080'
                             })
        dag.add(task)

        # Test both redaction modes (should be identical)
        yaml_str_redacted = dag_utils.dump_chain_dag_to_yaml_str(
            dag, use_user_specified_yaml=True)
        yaml_str_no_redact = dag_utils.dump_chain_dag_to_yaml_str(
            dag, use_user_specified_yaml=False)

        # Both should be identical since no secrets exist
        assert yaml_str_redacted == yaml_str_no_redact

        # Verify envs are preserved
        assert 'true' in yaml_str_redacted
        assert '8080' in yaml_str_redacted

        # No redaction markers should be present
        assert '<redacted>' not in yaml_str_redacted

    def test_dump_chain_dag_default_behavior_matches_task_default(self):
        """Test that DAG dumping default behavior matches Task default behavior."""
        # Create a DAG with a task containing secrets
        dag = dag_lib.Dag()
        dag.name = 'test-dag'

        task = task_lib.Task(run='echo hello',
                             secrets={'SECRET_KEY': 'secret-value'})
        dag.add(task)

        # Get default behavior from both methods
        dag_yaml_str = dag_utils.dump_chain_dag_to_yaml_str(dag)
        task_config = task.to_yaml_config()

        # Both should have the same redaction behavior (no redaction by default)
        assert 'secret-value' in dag_yaml_str
        assert task_config['secrets']['SECRET_KEY'] == 'secret-value'

        # Test explicit redaction for both
        dag_yaml_str_redacted = dag_utils.dump_chain_dag_to_yaml_str(
            dag, use_user_specified_yaml=True)
        task_config_redacted = task.to_yaml_config(use_user_specified_yaml=True)

        # Both should redact secrets
        assert 'secret-value' not in dag_yaml_str_redacted
        assert '<redacted>' in dag_yaml_str_redacted
        assert task_config_redacted['secrets']['SECRET_KEY'] == '<redacted>'

    def test_dump_chain_dag_multiple_tasks(self):
        """Test dumping chain DAG with multiple tasks having secrets."""
        # Create a chain DAG with multiple tasks
        with dag_lib.Dag() as dag:
            dag.name = 'multi-task-dag'

            task1 = task_lib.Task(
                run='echo task1',
                secrets={'TASK1_SECRET': 'task1-secret-value'})
            task2 = task_lib.Task(
                run='echo task2',
                secrets={'TASK2_SECRET': 'task2-secret-value'})

            # Add tasks in a chain relationship
            task1 >> task2

        # Test without redaction
        yaml_str_no_redact = dag_utils.dump_chain_dag_to_yaml_str(
            dag, use_user_specified_yaml=False)
        assert 'task1-secret-value' in yaml_str_no_redact
        assert 'task2-secret-value' in yaml_str_no_redact

        # Test with redaction
        yaml_str_redacted = dag_utils.dump_chain_dag_to_yaml_str(
            dag, use_user_specified_yaml=True)
        assert 'task1-secret-value' not in yaml_str_redacted
        assert 'task2-secret-value' not in yaml_str_redacted
        assert '<redacted>' in yaml_str_redacted


class TestJobGroupDetection:
    """Test job group vs pipeline detection based on execution field."""

    def test_job_group_with_execution_parallel(self):
        """Test that execution: parallel is detected as job group."""
        yaml_str = """
---
name: my-job-group
execution: parallel
---
name: trainer
run: echo hello
---
name: data-processor
run: echo world
"""
        assert dag_utils.is_job_group_yaml_str(yaml_str) is True
        dag = dag_utils.load_dag_from_yaml_str(yaml_str)
        assert dag.is_job_group() is True
        assert dag.execution == dag_lib.DagExecution.PARALLEL

    def test_pipeline_without_execution_field(self):
        """Test that missing execution field is detected as pipeline."""
        yaml_str = """
---
name: my-pipeline
---
name: task1
run: echo hello
---
name: task2
run: echo world
"""
        assert dag_utils.is_job_group_yaml_str(yaml_str) is False
        dag = dag_utils.load_dag_from_yaml_str(yaml_str)
        assert dag.is_job_group() is False
        assert dag.execution == dag_lib.DagExecution.SERIAL

    def test_pipeline_with_execution_serial(self):
        """Test that execution: serial is detected as pipeline."""
        yaml_str = """
---
name: my-pipeline
execution: serial
---
name: task1
run: echo hello
---
name: task2
run: echo world
"""
        assert dag_utils.is_job_group_yaml_str(yaml_str) is False
        dag = dag_utils.load_dag_from_yaml_str(yaml_str)
        assert dag.is_job_group() is False
        assert dag.execution == dag_lib.DagExecution.SERIAL

    def test_job_group_with_execution(self):
        """Test job group with execution field."""
        yaml_str = """
---
name: my-job-group
execution: parallel
---
name: trainer
run: echo hello
"""
        assert dag_utils.is_job_group_yaml_str(yaml_str) is True
        dag = dag_utils.load_dag_from_yaml_str(yaml_str)
        assert dag.is_job_group() is True
        assert dag.execution == dag_lib.DagExecution.PARALLEL

    def test_single_task_yaml_is_pipeline(self):
        """Test that single task YAML is detected as pipeline."""
        yaml_str = """
name: my-task
run: echo hello
"""
        assert dag_utils.is_job_group_yaml_str(yaml_str) is False
        dag = dag_utils.load_dag_from_yaml_str(yaml_str)
        assert dag.is_job_group() is False
        assert dag.execution == dag_lib.DagExecution.SERIAL

    def test_pipeline_with_invalid_execution_raises_error(self):
        """Test that invalid execution mode raises ValueError for pipeline."""
        yaml_str = """
---
name: my-pipeline
execution: invalid_mode
---
name: task1
run: echo hello
"""
        with pytest.raises(ValueError) as exc_info:
            dag_utils.load_dag_from_yaml_str(yaml_str)
        assert 'Invalid execution mode for pipeline' in str(exc_info.value)
        assert 'invalid_mode' in str(exc_info.value)

    def test_job_group_round_trip(self):
        """Test that job group can be serialized and deserialized."""
        yaml_str = """
---
name: my-job-group
execution: parallel
primary_tasks:
  - trainer
---
name: trainer
run: echo hello
---
name: data-processor
run: echo world
"""
        dag = dag_utils.load_dag_from_yaml_str(yaml_str)
        assert dag.is_job_group() is True

        # Round-trip
        dumped = dag_utils.dump_dag_to_yaml_str(dag)
        dag2 = dag_utils.load_dag_from_yaml_str(dumped)

        assert dag2.is_job_group() is True
        assert dag2.execution == dag_lib.DagExecution.PARALLEL
        assert dag2.name == 'my-job-group'
        assert len(dag2.tasks) == 2

    def test_pipeline_round_trip(self):
        """Test that pipeline can be serialized and deserialized."""
        yaml_str = """
---
name: my-pipeline
---
name: task1
run: echo hello
---
name: task2
run: echo world
"""
        dag = dag_utils.load_dag_from_yaml_str(yaml_str)
        assert dag.is_job_group() is False

        # Round-trip
        dumped = dag_utils.dump_dag_to_yaml_str(dag)
        dag2 = dag_utils.load_dag_from_yaml_str(dumped)

        assert dag2.is_job_group() is False
        assert dag2.execution == dag_lib.DagExecution.SERIAL
        assert dag2.name == 'my-pipeline'
        assert len(dag2.tasks) == 2


@pytest.mark.parametrize(('yaml_str', 'document', 'value_type'), [
    ('- run: echo hello\n', 1, 'list'),
    ('- run: echo hello\n---\nrun: echo world\n', 1, 'list'),
    ('name: pipeline\n---\nfalse\n', 2, 'bool'),
    ('name: group\nexecution: parallel\n---\nnot-a-mapping\n', 2, 'str'),
    ('0\n', 1, 'int'),
])
def test_load_dag_rejects_non_mapping_yaml_documents(tmp_path, yaml_str,
                                                     document, value_type):
    path = tmp_path / 'dag.yaml'
    path.write_text(yaml_str, encoding='utf-8')
    message = rf'YAML document {document} must be a mapping, got {value_type}'

    with pytest.raises(ValueError, match=message):
        dag_utils.load_dag_from_yaml_str(yaml_str)
    with pytest.raises(ValueError, match=message):
        dag_utils.load_dag_from_yaml(str(path))


def test_load_chain_dag_does_not_reject_legacy_names():
    """The shared chain-dag loader also reloads already-stored dags for job
    recovery (jobs/controller.py, recovery_strategy.py). It must not reject a
    name that predates name validation, or recovery of such a job would break.
    """
    tasks = '\n---\nname: task1\nrun: echo hi\n'
    for name in ['exp_', 'a___b', 'x@y', '训练', 123]:
        dag = dag_utils.load_chain_dag_from_yaml_str(f'name: {name}{tasks}')
        assert dag.name == name


def test_launch_dag_name_rejects_shell_metacharacters():
    """A pipeline header name (dag.name) flows into the controller launch-script
    file path; the launch path validates it so shell metacharacters cannot reach
    the script. A header-only name otherwise skips task-name validation."""
    for bad in ['bad$(id)', 'a; id', 'a`id`', 'a b', 'a/b', 'a\nb']:
        with pytest.raises(ValueError):
            jobs_core._validate_launch_dag_name(bad)
    # Legit, numeric, and absent names are accepted (no raise).
    jobs_core._validate_launch_dag_name('my-pipeline.v2')
    jobs_core._validate_launch_dag_name(123)
    jobs_core._validate_launch_dag_name(None)


def _job_group_yaml(name):
    return (f'name: {name}\nexecution: parallel\n'
            '---\nname: trainer\nrun: echo hi\n')


def test_job_group_loader_accepts_names_launch_validator_rejects():
    """A job group validates its own name (alphanumeric + '-'/'_'), accepting
    names the stricter pipeline validator rejects. The launch path skips the
    pipeline validator for job groups, so these must load and keep their name.
    """
    for name in ['train_', 'a___b', '训练', '-x']:
        dag = dag_utils.load_dag_from_yaml_str(_job_group_yaml(name))
        assert dag.is_job_group() is True
        assert dag.name == name
        # These are exactly the names the pipeline-only validator would reject,
        # which is why the launch path must skip it for job groups.
        with pytest.raises(ValueError):
            jobs_core._validate_launch_dag_name(name)


def test_job_group_loader_rejects_injection_names():
    """Skipping the pipeline validator for job groups is safe because the job
    group loader already rejects shell/path metacharacters in the group name,
    which is the value interpolated into the controller launch-script paths.
    """
    # (A newline in the name is rejected even earlier, when the YAML header
    # fails to parse, so it never reaches the group validator.)
    for bad in ['bad$(id)', 'a; id', 'a`id`', 'a b', 'a/b', 'a.b']:
        with pytest.raises(ValueError):
            dag_utils.load_dag_from_yaml_str(_job_group_yaml(bad))


def test_job_group_loader_rejects_non_string_names():
    """A list/dict job group name must be rejected, not silently accepted. The
    character check iterates the name, and a list/dict is iterable, so without an
    explicit type check ``all(...)`` would pass and leave an unusable name that
    the launch path (which trusts this validation for job groups) never catches.
    """
    for bad in ('name:\n  - a\n  - b\n', 'name:\n  k: v\n'):
        yaml_str = bad + 'execution: parallel\n---\nname: trainer\nrun: echo hi\n'
        with pytest.raises(ValueError):
            dag_utils.load_dag_from_yaml_str(yaml_str)
