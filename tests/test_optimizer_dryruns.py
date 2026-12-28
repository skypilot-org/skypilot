import io
import re
import sys
import tempfile
import textwrap
import time
from typing import Callable, Optional, Set
import uuid

from click import testing as cli_testing
import pytest

import sky
from sky import clouds
from sky import exceptions
from sky import optimizer
from sky import skypilot_config
from sky.catalog import common as catalog_common
from sky.client.cli import command
from sky.provision.hotaisle import hotaisle_utils
from sky.utils import registry
from sky.utils import resources_utils


def _test_parse_task_yaml(spec: str, test_fn: Optional[Callable] = None):
    """Tests parsing a task from a YAML spec and running a test_fn."""
    with tempfile.NamedTemporaryFile('w') as f:
        f.write(spec)
        f.flush()
        with sky.Dag():
            task = sky.Task.from_yaml(f.name)
            if test_fn is not None:
                test_fn(task)


def _test_parse_cpus(spec, expected_cpus):

    def test_fn(task):
        assert list(task.resources)[0].cpus == expected_cpus

    _test_parse_task_yaml(spec, test_fn)


def _test_parse_memory(spec, expected_memory):

    def test_fn(task):
        assert list(task.resources)[0].memory == expected_memory

    _test_parse_task_yaml(spec, test_fn)


def _test_parse_accelerators(spec, expected_accelerators):

    def test_fn(task):
        assert list(task.resources)[0].accelerators == expected_accelerators

    _test_parse_task_yaml(spec, test_fn)


def _make_resources(
    *resources_args,
    **resources_kwargs,
):
    # Should create Resources here, since it uses the enabled clouds.
    return sky.Resources(*resources_args, **resources_kwargs)


def _test_resources(
    *resources_args,
    expected_cloud: clouds.Cloud = None,
    **resources_kwargs,
):
    """This function is testing for the core functions on server side."""
    resources = _make_resources(*resources_args, **resources_kwargs)
    resources.validate()
    if expected_cloud is not None:
        assert expected_cloud.is_same_cloud(resources.cloud)


def _unique_cluster_name() -> str:
    """A per-call unique cluster name for dryrun launches.

    An unnamed launch falls back to the default cluster name, which is
    deterministic per user -- so under pytest-xdist every unnamed dryrun
    test in this file contends for the SAME cluster status lock, and a
    loser surfaces ExecutionPausedError ("locked by another operation")
    as a spurious failure. Unique names make the tests lock-disjoint.
    """
    return f'dryrun-{uuid.uuid4().hex[:8]}'


def _test_resources_from_yaml(spec: str, cluster_name: str = None):
    if cluster_name is None:
        cluster_name = _unique_cluster_name()
    resources = sky.Resources.from_yaml_config(spec)
    with sky.Dag() as dag:
        task = sky.Task('test_task')
        task.set_resources(resources)
    sky.stream_and_get(sky.launch(dag, dryrun=True, cluster_name=cluster_name))
    return resources


def _test_resources_launch(*resources_args,
                           cluster_name: str = None,
                           **resources_kwargs):
    """This function is testing for the core functions on client side."""
    if cluster_name is None:
        cluster_name = _unique_cluster_name()
    resources = _make_resources(*resources_args, **resources_kwargs)
    resources.validate()
    with sky.Dag() as dag:
        task = sky.Task('test_task')
        task.set_resources({resources})
    sky.stream_and_get(sky.launch(dag, dryrun=True, cluster_name=cluster_name))
    assert True


def test_resources_aws(enable_all_clouds):
    _test_resources_launch(infra='aws', instance_type='g4dn.xlarge')


def test_resources_azure(enable_all_clouds):
    _test_resources_launch(infra='azure', instance_type='Standard_NC24s_v3')


def test_resources_gcp(enable_all_clouds):
    _test_resources_launch(infra='gcp', instance_type='n1-standard-16')
    _test_resources_launch(infra='gcp', instance_type='a3-highgpu-8g')


def test_partial_cpus(enable_all_clouds):
    _test_resources_launch(cpus=4)
    _test_resources_launch(cpus='4')
    _test_resources_launch(cpus='7+')


def test_partial_memory(enable_all_clouds):
    _test_resources_launch(memory=32)
    _test_resources_launch(memory='32')
    _test_resources_launch(memory='32+')


def test_partial_k80(enable_all_clouds):
    _test_resources_launch(accelerators='K80')


def test_partial_m60(enable_all_clouds):
    _test_resources_launch(accelerators='M60')


def test_partial_p100(enable_all_clouds):
    _test_resources_launch(accelerators='P100')


def test_partial_t4(enable_all_clouds):
    _test_resources_launch(accelerators='T4')
    _test_resources_launch(accelerators={'T4': 8}, use_spot=True)


def test_partial_tpu(enable_all_clouds):
    _test_resources_launch(accelerators='tpu-v3-8')


def test_partial_t4(enable_all_clouds):
    _test_resources_launch(sky.AWS(), accelerators='T4')
    _test_resources_launch(sky.AWS(), accelerators='T4', use_spot=True)
    _test_resources_launch(sky.AWS(), accelerators={'T4': 8})


def test_invalid_cloud_tpu(enable_all_clouds):
    with pytest.raises(AssertionError) as e:
        _test_resources_launch(cloud=sky.AWS(), accelerators='tpu-v3-8')
    assert 'Cloud must be GCP' in str(e.value)


@pytest.mark.parametrize('enable_all_clouds',
                         [[sky.Azure(), sky.GCP()]],
                         indirect=True)
def test_clouds_not_enabled_aws(enable_all_clouds):
    with pytest.raises(exceptions.ResourcesUnavailableError):
        _test_resources_launch(sky.AWS())


@pytest.mark.parametrize('enable_all_clouds', [[sky.AWS()]], indirect=True)
def test_clouds_not_enabled_azure(enable_all_clouds):
    with pytest.raises(exceptions.ResourcesUnavailableError):
        _test_resources_launch(sky.Azure())


@pytest.mark.parametrize('enable_all_clouds', [[sky.AWS()]], indirect=True)
def test_clouds_not_enabled_gcp(enable_all_clouds):
    with pytest.raises(exceptions.ResourcesUnavailableError):
        _test_resources_launch(sky.GCP())


def test_instance_type_mismatches_cpus(enable_all_clouds):
    bad_instance_and_cpus = [
        # Actual: 8
        ('m6i.2xlarge', 4),
        # Actual: 2
        ('c6i.large', 4),
    ]
    for instance, cpus in bad_instance_and_cpus:
        with pytest.raises(ValueError) as e:
            _test_resources_launch(sky.AWS(), instance_type=instance, cpus=cpus)
        assert 'does not have the requested number of vCPUs' in str(e.value)


def test_instance_type_mismatches_memory(enable_all_clouds):
    bad_instance_and_memory = [
        # Actual: 32
        ('m6i.2xlarge', 4),
        # Actual: 4
        ('c6i.large', 2),
    ]
    for instance, memory in bad_instance_and_memory:
        with pytest.raises(ValueError) as e:
            _test_resources_launch(sky.AWS(),
                                   instance_type=instance,
                                   memory=memory)
        assert 'does not have the requested memory' in str(e.value)


def test_invalid_disk_size(enable_all_clouds):
    # disk_size must be a positive integer; 0 and negative values were
    # previously accepted silently and surfaced only at provision time.
    for bad_size in [0, -1, -100]:
        with pytest.raises(ValueError) as e:
            _test_resources(sky.AWS(), disk_size=bad_size)
        assert 'disk_size' in str(e.value)
        assert 'positive' in str(e.value)


def test_invalid_accelerator_count(enable_all_clouds):
    # Accelerator counts must be positive. Zero or negative counts were
    # previously accepted and produced either a misleading "catalog does
    # not contain" error or (on Kubernetes) a silently-launched pod with
    # zero GPUs. Test both AWS and Kubernetes paths since the original
    # bug report was specifically about the Kubernetes zero-GPU pod.
    for cloud in [sky.AWS(), sky.Kubernetes()]:
        for bad_accel in ['V100:0', 'V100:-1', {'V100': 0}, {'V100': -2}]:
            with pytest.raises(ValueError) as e:
                _test_resources(cloud, accelerators=bad_accel)
            assert 'positive' in str(e.value).lower()


def test_ports_comma_separated(enable_all_clouds):
    # A string like '8000,9000' was previously passed through as a single
    # "port", producing an unhelpful range-format error. Split on commas
    # before validating so the common CLI form works.
    r = _make_resources(sky.AWS(), ports='8000,9000')
    assert sorted(r.ports) == ['8000', '9000']


def test_ports_comma_separated_with_bad_entry(enable_all_clouds):
    # '8000,9000,abc' should still error, but name the offending entry
    # rather than printing the whole string as one bad port.
    with pytest.raises(ValueError) as e:
        _make_resources(sky.AWS(), ports='8000,9000,abc')
    # The error should reference the actual bad token, not the full string.
    assert 'abc' in str(e.value)
    assert '8000,9000,abc' not in str(e.value)


def test_instance_type_matches_cpus(enable_all_clouds):
    _test_resources_launch(sky.AWS(), instance_type='c6i.8xlarge', cpus=32)
    _test_resources_launch(sky.Azure(),
                           instance_type='Standard_E8s_v5',
                           cpus='8')
    _test_resources_launch(sky.GCP(), instance_type='n1-standard-8', cpus='7+')
    _test_resources_launch(sky.AWS(), instance_type='g4dn.2xlarge', cpus=8.0)


def test_instance_type_matches_memory(enable_all_clouds):
    _test_resources_launch(sky.AWS(), instance_type='c6i.8xlarge', memory=64)
    _test_resources_launch(sky.Azure(),
                           instance_type='Standard_E8s_v5',
                           memory='64')
    _test_resources_launch(sky.GCP(),
                           instance_type='n1-standard-8',
                           memory='30+')
    _test_resources_launch(sky.AWS(), instance_type='g4dn.2xlarge', memory=32)


def _cheapest_lambda_instance_types(min_cpus: float,
                                    min_memory_gb: float) -> Set[str]:
    """Cheapest Lambda instance types with >= min_cpus and >= min_memory_gb.

    Lambda's hosted catalog only lists instance types Lambda currently
    offers, so it gains and loses whole families from day to day (e.g. all
    A6000 types disappeared on 2026-11-30). Deriving the expectation from the
    catalog keeps the test checking that the optimizer picks the cheapest
    feasible Lambda instance without pinning a name that can vanish.
    """
    df = catalog_common.read_catalog('lambda/vms.csv')
    df = df[(df['vCPUs'] >= min_cpus) & (df['MemoryGiB'] >= min_memory_gb)]
    df = df.dropna(subset=['Price'])
    if df.empty:
        return set()
    return set(df[df['Price'] == df['Price'].min()]['InstanceType'])


def _assert_lambda_choice(stdout: str, min_cpus: float,
                          min_memory_gb: float) -> None:
    expected = _cheapest_lambda_instance_types(min_cpus, min_memory_gb)
    if not expected:
        # Nothing in the current Lambda catalog satisfies the request.
        return
    # Match whole instance names so e.g. 'gpu_1x_a100' does not match
    # 'gpu_1x_a100_sxm4'.
    assert any(
        re.search(rf'(?<![\w.-]){re.escape(instance_type)}(?![\w.-])', stdout)
        for instance_type in expected
    ), (f'Expected one of the cheapest Lambda instance types {expected} with '
        f'>= {min_cpus} vCPUs and >= {min_memory_gb} GB memory in:\n{stdout}')


def test_instance_type_from_cpu_memory(enable_all_clouds, capfd):
    _test_resources_launch(cpus=8)
    stdout, _ = capfd.readouterr()
    # Choose General Purpose instance types
    assert 'm6i.2xlarge' in stdout  # AWS, 8 vCPUs, 32 GB memory
    assert 'Standard_D8s_v5' in stdout  # Azure, 8 vCPUs, 32 GB memory
    assert 'n4-standard-8' in stdout  # GCP, 8 vCPUs, 32 GB memory

    _test_resources_launch(memory=32)
    stdout, _ = capfd.readouterr()
    # Choose memory-optimized instance types, when the memory
    # is specified
    assert 'r6i.xlarge' in stdout  # AWS, 4 vCPUs, 32 GB memory
    assert 'Standard_E4s_v5' in stdout  # Azure, 4 vCPUs, 32 GB memory
    assert 'n4-highmem-4' in stdout  # GCP, 4 vCPUs, 32 GB memory

    _test_resources_launch(memory='64+')
    stdout, _ = capfd.readouterr()
    # Choose memory-optimized instance types
    assert 'r6i.2xlarge' in stdout  # AWS, 8 vCPUs, 64 GB memory
    assert 'Standard_E8s_v5' in stdout  # Azure, 8 vCPUs, 64 GB memory
    assert 'n4-highmem-8' in stdout  # GCP, 8 vCPUs, 64 GB memory
    _assert_lambda_choice(stdout, min_cpus=0, min_memory_gb=64)

    _test_resources_launch(cpus='4+', memory='4+')
    stdout, _ = capfd.readouterr()
    # Choose compute-optimized instance types, when the memory
    # requirement is less than the memory of General Purpose
    # instance types.
    assert 'n2-highcpu-4' in stdout  # GCP, 4 vCPUs, 4 GB memory
    assert 'c6i.xlarge' in stdout  # AWS, 4 vCPUs, 8 GB memory
    assert 'Standard_F4s_v2' in stdout  # Azure, 4 vCPUs, 8 GB memory
    _assert_lambda_choice(stdout, min_cpus=4, min_memory_gb=4)

    _test_resources_launch(accelerators='T4')
    stdout, _ = capfd.readouterr()
    # Choose cheapest T4 instance type
    assert 'g4dn.xlarge' in stdout  # AWS, 4 vCPUs, 16 GB memory, 1 T4 GPU
    assert 'Standard_NC4as_T4_v3' in stdout  # Azure, 4 vCPUs, 28 GB memory, 1 T4 GPU
    assert 'n1-highmem-4' in stdout  # GCP, 4 vCPUs, 26 GB memory, 1 T4 GPU

    _test_resources_launch(cpus='16+', memory='32+', accelerators='T4')
    stdout, _ = capfd.readouterr()
    # Choose cheapest T4 instance type that satisfies the requirement
    assert 'n1-standard-16' in stdout  # GCP, 16 vCPUs, 60 GB memory, 1 T4 GPU
    assert 'g4dn.4xlarge' in stdout  # AWS, 16 vCPUs, 64 GB memory, 1 T4 GPU
    assert 'Standard_NC16as_T4_v3' in stdout  # Azure, 16 vCPUs, 110 GB memory, 1 T4 GPU

    _test_resources_launch(memory='200+', accelerators='T4')
    stdout, _ = capfd.readouterr()
    # Choose cheapest T4 instance type that satisfies the requirement
    assert 'n1-highmem-32' in stdout  # GCP, 32 vCPUs, 208 GB memory, 1 T4 GPU
    assert 'g4dn.16xlarge' in stdout  # AWS, 64 vCPUs, 256 GB memory, 1 T4 GPU
    assert 'Azure' not in stdout  # Azure does not have a 1 T4 GPU instance type with 200+ GB memory


def test_instance_type_mistmatches_accelerators(enable_all_clouds):
    bad_instance_and_accs = [
        # Actual: T4
        ('g4dn.xlarge', 'K80'),
        # Actual: None
        ('m4.2xlarge', 'T4'),
    ]
    for instance, acc in bad_instance_and_accs:
        with pytest.raises(exceptions.ResourcesMismatchError) as e:
            _test_resources_launch(sky.AWS(),
                                   instance_type=instance,
                                   accelerators=acc)
        assert 'Infeasible resource demands found' in str(e.value)

    with pytest.raises(exceptions.ResourcesMismatchError) as e:
        _test_resources_launch(sky.GCP(),
                               instance_type='n2-standard-8',
                               accelerators={'V100': 1})
        assert 'can only be attached to N1 VMs,' in str(e.value), str(e.value)

    with pytest.raises(exceptions.ResourcesMismatchError) as e:
        _test_resources_launch(sky.GCP(),
                               instance_type='a2-highgpu-1g',
                               accelerators={'A100': 2})
        assert 'cannot be attached to' in str(e.value), str(e.value)

    with pytest.raises(exceptions.ResourcesMismatchError) as e:
        _test_resources_launch(sky.AWS(),
                               instance_type='g4dn.12xlarge',
                               accelerators={'T4': 1})
        assert 'Infeasible resource demands found' in str(e.value)


def test_instance_type_matches_accelerators(enable_all_clouds):
    _test_resources_launch(sky.AWS(),
                           instance_type='g4dn.xlarge',
                           accelerators='T4')
    _test_resources_launch(sky.GCP(),
                           instance_type='n1-standard-2',
                           accelerators='V100')

    _test_resources_launch(sky.GCP(),
                           instance_type='n1-standard-8',
                           accelerators='tpu-v3-8',
                           accelerator_args={'tpu_vm': False})
    _test_resources_launch(sky.GCP(),
                           instance_type='a2-highgpu-1g',
                           accelerators='a100')
    _test_resources_launch(sky.GCP(),
                           instance_type='a3-highgpu-8g',
                           accelerators={'H100': 8})

    _test_resources_launch(sky.AWS(),
                           instance_type='g4dn.metal',
                           accelerators={'T4': 8})


def test_invalid_instance_type(enable_all_clouds):
    for cloud in [sky.AWS(), sky.Azure(), sky.GCP(), None]:
        with pytest.raises(ValueError) as e:
            _test_resources(cloud, instance_type='invalid')
        assert 'Invalid instance type' in str(e.value)


def test_infer_cloud_from_instance_type(enable_all_clouds):
    # AWS instances
    _test_resources(instance_type='m5.12xlarge', expected_cloud=sky.AWS())
    _test_resources_launch(instance_type='m5.12xlarge')
    _test_resources(instance_type='g4dn.12xlarge', expected_cloud=sky.AWS())
    _test_resources_launch(instance_type='g4dn.12xlarge')
    _test_resources(instance_type='g4dn.2xlarge', expected_cloud=sky.AWS())
    _test_resources_launch(instance_type='g4dn.2xlarge')
    # GCP instances
    _test_resources(instance_type='n1-standard-96', expected_cloud=sky.GCP())
    _test_resources_launch(instance_type='n1-standard-96')
    #Azure instances
    _test_resources(instance_type='Standard_NC12s_v3',
                    expected_cloud=sky.Azure())
    _test_resources_launch(instance_type='Standard_NC12s_v3')


def test_invalid_cpus(enable_all_clouds):
    for cloud in [sky.AWS(), sky.Azure(), sky.GCP(), None]:
        with pytest.raises(ValueError) as e:
            _test_resources(cloud, cpus='invalid')
        assert '"cpus" field should be' in str(e.value)


def test_invalid_memory(enable_all_clouds):
    for cloud in [sky.AWS(), sky.Azure(), sky.GCP(), None]:
        with pytest.raises(ValueError) as e:
            _test_resources(cloud, memory='invalid')
        assert '"memory" field should be' in str(e.value)


def test_invalid_region(enable_all_clouds):
    for cloud in [sky.AWS(), sky.Azure(), sky.GCP()]:
        with pytest.raises(ValueError) as e:
            _test_resources(cloud, region='invalid')
        assert 'Invalid region' in str(e.value)

    with pytest.raises(exceptions.ResourcesUnavailableError) as e:
        _test_resources_launch(sky.GCP(),
                               region='us-west1',
                               accelerators='tpu-v3-8')
        assert 'No launchable resource found' in str(e.value)


def test_invalid_zone(enable_all_clouds):
    for cloud in [sky.AWS(), sky.GCP()]:
        with pytest.raises(ValueError) as e:
            _test_resources(cloud, zone='invalid')
        assert 'Invalid zone' in str(e.value)

    with pytest.raises(ValueError) as e:
        _test_resources(sky.Azure(), zone='invalid')
    assert 'Azure does not support zones.' in str(e.value)

    with pytest.raises(ValueError) as e:
        _test_resources(sky.AWS(), region='us-east-1', zone='us-east-2a')
    assert 'Invalid zone' in str(e.value)

    with pytest.raises(ValueError) as e:
        _test_resources(sky.GCP(), region='us-west2', zone='us-west1-a')
    assert 'Invalid zone' in str(e.value)

    input_zone = 'us-central1'
    expected_candidates = [
        'us-central1-a', 'us-central1-b', 'us-central1-c', 'us-central1-f'
    ]
    with pytest.raises(ValueError) as e:
        _test_resources(sky.GCP(), zone=input_zone)
    assert 'Invalid zone' in str(e.value)
    for cand in expected_candidates:
        assert cand in str(e.value)


def test_invalid_image(enable_all_clouds):
    with pytest.raises(ValueError) as e:
        _test_resources(cloud=sky.AWS(), image_id='ami-0868a20f5a3bf9702')
    assert 'in a specific region' in str(e.value)

    with pytest.raises(ValueError) as e:
        _test_resources(image_id='ami-0868a20f5a3bf9702')
    assert 'Cloud must be specified' in str(e.value)

    with pytest.raises(ValueError) as e:
        _test_resources(cloud=sky.Lambda(), image_id='some-image')
    assert 'Lambda cloud only supports Docker images' in str(e.value)


def test_valid_image(enable_all_clouds):
    _test_resources(infra='aws/us-east-1', image_id='ami-0868a20f5a3bf9702')
    _test_resources(
        infra='gcp/us-central1',
        image_id=
        'projects/ubuntu-os-cloud/global/images/ubuntu-2204-jammy-v20240927')
    _test_resources(
        infra='gcp',
        image_id=
        'projects/ubuntu-os-cloud/global/images/ubuntu-2204-jammy-v20240927')


def test_parse_cpus_from_yaml():
    spec = textwrap.dedent("""\
        resources:
            cpus: 1""")
    _test_parse_cpus(spec, '1')

    spec = textwrap.dedent("""\
        resources:
            cpus: 1.5""")
    _test_parse_cpus(spec, '1.5')

    spec = textwrap.dedent("""\
        resources:
            cpus: '3+' """)
    _test_parse_cpus(spec, '3+')

    spec = textwrap.dedent("""\
        resources:
            cpus: 3+ """)
    _test_parse_cpus(spec, '3+')


def test_parse_memory_from_yaml():
    spec = textwrap.dedent("""\
        resources:
            memory: 32""")
    _test_parse_memory(spec, '32')

    spec = textwrap.dedent("""\
        resources:
            memory: 1.5""")
    _test_parse_memory(spec, '1.5')

    spec = textwrap.dedent("""\
        resources:
            memory: '3+' """)
    _test_parse_memory(spec, '3+')

    spec = textwrap.dedent("""\
        resources:
            memory: 3+ """)
    _test_parse_memory(spec, '3+')


def test_parse_accelerators_from_yaml():
    spec = textwrap.dedent("""\
      resources:
        accelerators: V100""")
    _test_parse_accelerators(spec, {'V100': 1})

    spec = textwrap.dedent("""\
      resources:
        accelerators: V100:4""")
    _test_parse_accelerators(spec, {'V100': 4})

    spec = textwrap.dedent("""\
      resources:
        accelerators: V100:0.5""")
    _test_parse_accelerators(spec, {'V100': 0.5})

    spec = textwrap.dedent("""\
      resources:
        accelerators: \"V100: 0.5\"""")
    _test_parse_accelerators(spec, {'V100': 0.5})

    spec = textwrap.dedent("""\
      resources:
        accelerators: {V100: 0.5}""")
    _test_parse_accelerators(spec, {'V100': 0.5})

    # Invalid.
    spec = textwrap.dedent("""\
      resources:
        accelerators: \"V100: expected_a_float_here\"""")
    with pytest.raises(ValueError) as e:
        _test_parse_accelerators(spec, None)
        assert 'The "accelerators" field as a str ' in str(e.value)


def test_invalid_num_nodes():
    for invalid_value in (-1, 2.2, 1.0):
        with pytest.raises(ValueError) as e:
            with sky.Dag():
                task = sky.Task()
                task.num_nodes = invalid_value
            assert 'num_nodes should be a positive int' in str(e.value)


def test_parse_empty_yaml():
    spec = textwrap.dedent("""\
        """)

    def test_fn(task):
        assert task.num_nodes == 1

    _test_parse_task_yaml(spec, test_fn)


def test_parse_name_only_yaml():
    spec = textwrap.dedent("""\
        name: test_task
        """)

    def test_fn(task):
        assert task.name == 'test_task'

    _test_parse_task_yaml(spec, test_fn)


def test_parse_invalid_envs_yaml():
    spec = textwrap.dedent("""\
        envs:
          hello world: 1  # invalid key
          123: val  # invalid key
          good_key: val
        """)
    with pytest.raises(ValueError) as e:
        _test_parse_task_yaml(spec)
    assert '\'123\', \'hello world\' do not match any of the regexes' in str(
        e.value)


def test_parse_valid_envs_yaml():
    spec = textwrap.dedent("""\
        envs:
          hello_world: 1
          HELLO: val
          GOOD123: 123
        """)
    _test_parse_task_yaml(spec)


def test_invalid_accelerators_regions(enable_all_clouds):
    task = sky.Task(run='echo hi')
    task.set_resources(
        sky.Resources(
            infra='aws/us-west-1',
            accelerators='A100:8',
        ))
    with pytest.raises(exceptions.ResourcesUnavailableError) as e:
        sky.stream_and_get(
            sky.launch(task, cluster_name='should-fail', dryrun=True))
        assert 'No launchable resource found for' in str(e.value), str(e.value)


def test_infer_cloud_from_region_or_zone(enable_all_clouds):
    # Maps to GCP.
    _test_resources_launch(region='us-east1')
    _test_resources_launch(zone='us-west2-a')

    # Maps to AWS.
    # Not use us-east-2 or us-west-1 as it is also supported by Lambda.
    _test_resources_launch(region='eu-south-1')
    _test_resources_launch(zone='us-west-2a')

    # `sky launch`
    _test_resources_launch()

    # Same-named regions need `cloud`.
    _test_resources_launch(region='us-east-1', cloud=sky.AWS())
    _test_resources_launch(region='us-east-1', cloud=sky.Lambda())

    # Cases below: cannot infer cloud.

    # Same-named region: AWS and Lambda.
    with pytest.raises(ValueError) as e:
        _test_resources_launch(region='us-east-1')
    assert ('Multiple enabled clouds have region/zone of the same names'
            in str(e))

    # Typo, fuzzy hint.
    with pytest.raises(ValueError) as e:
        _test_resources_launch(zone='us-west-2-a', cloud=sky.AWS())
    err = str(e.value)
    assert 'Did you mean one of these:' in err and 'us-west-2a' in err

    # Detailed hints.
    # ValueError: Invalid (region None, zone 'us-west-2-a') for any cloud among
    # [AWS, Azure, GCP, IBM, Lambda, OCI, SCP]. Details:
    # Cloud   Hint
    # -----   ----
    # AWS     Invalid zone 'us-west-2-a' Did you mean one of these: 'us-west-2a'?
    # Azure   Azure does not support zones.
    # GCP     Invalid zone 'us-west-2-a' Did you mean one of these: 'us-west2-a'?
    # IBM     Invalid zone 'us-west-2-a'
    # Lambda  Lambda Cloud does not support zones.
    # OCI     Invalid zone 'us-west-2-a'
    # SCP     SCP Cloud does not support zones.
    with pytest.raises(ValueError) as e:
        _test_resources_launch(zone='us-west-2-a')
    assert ('Invalid (region None, zone \'us-west-2-a\') for any cloud among'
            in str(e.value))

    with pytest.raises(ValueError) as e:
        _test_resources_launch(zone='us-west-2z')
    assert ('Invalid (region None, zone \'us-west-2z\') for any cloud among'
            in str(e.value))

    with pytest.raises(ValueError) as e:
        _test_resources_launch(region='us-east1', zone='us-west2-a')
    assert (
        'Invalid (region \'us-east1\', zone \'us-west2-a\') for any cloud among'
        in str(e.value))


def test_invalid_region_suggests_close_match(enable_all_clouds):
    """Close-typo regions like 'us-east' should suggest 'us-east-1'.

    Previously the fuzzy-match cutoff was 0.9, which required near-identical
    strings and missed common typos where the user omitted the numeric suffix.
    """
    with pytest.raises(ValueError) as e:
        _test_resources_launch(region='us-east', cloud=sky.AWS())
    msg = str(e.value)
    assert "Invalid region 'us-east'" in msg
    assert 'Did you mean one of these' in msg
    assert 'us-east-1' in msg


def test_invalid_zone_returns_multiple_close_matches(enable_all_clouds):
    """At the widened cutoff, close typos should surface several candidates.

    'us-west-2-a' (extra hyphen) is roughly equidistant from the whole
    us-west-2 zone family, so the user should see more than just the
    nearest match. This locks in the wider candidate set made possible
    by lowering the difflib cutoff.
    """
    with pytest.raises(ValueError) as e:
        _test_resources_launch(zone='us-west-2-a', cloud=sky.AWS())
    msg = str(e.value)
    assert 'Did you mean one of these' in msg
    # Multiple sibling zones should be offered, not only the closest.
    for zone in ('us-west-2a', 'us-west-2b', 'us-west-2c'):
        assert zone in msg, f'Expected {zone!r} in suggestion, got: {msg!r}'


def test_invalid_cloud_name_suggests_close_match():
    """Typo'd cloud names like 'gpc' should suggest 'gcp'.

    Previously the cloud registry only dumped the full list of valid clouds
    with no close-match hint.
    """
    with pytest.raises(ValueError) as e:
        registry.CLOUD_REGISTRY.from_str('gpc')
    msg = str(e.value)
    assert "'gpc'" in msg
    assert 'Did you mean' in msg
    assert "'gcp'" in msg


def test_ordered_resources(enable_all_clouds):
    captured_output = io.StringIO()
    # Add fileno() method to avoid issues with executor trying to duplicate fds
    captured_output.fileno = lambda: 1
    original_stdout = sys.stdout
    try:
        sys.stdout = captured_output  # Redirect stdout to the StringIO object

        with sky.Dag() as dag:
            task = sky.Task('test_task')
            task.set_resources([
                sky.Resources(accelerators={'V100': 1}),
                sky.Resources(accelerators={'T4': 1}),
                sky.Resources(accelerators={'K80': 1}),
                sky.Resources(accelerators={'T4': 4}),
            ])
        dag = sky.optimize(dag)
        cli_runner = cli_testing.CliRunner()
        request_id = sky.launch(task,
                                dryrun=True,
                                cluster_name=_unique_cluster_name())
        result = cli_runner.invoke(command.api_logs, [request_id])
        assert not result.exit_code

        # Access the captured output
        output = captured_output.getvalue()
        assert any('V100' in line and '✔' in line for line in output.splitlines()), \
            'Expected to find a line with V100 and ✔ indicating V100 was chosen'
    finally:
        sys.stdout = original_stdout  # Restore original stdout


def test_disk_tier_mismatch(enable_all_clouds):
    for cloud in registry.CLOUD_REGISTRY.values():
        for tier in cloud._SUPPORTED_DISK_TIERS:
            sky.Resources(cloud=cloud, disk_tier=tier)
        for unsupported_tier in (set(resources_utils.DiskTier) -
                                 cloud._SUPPORTED_DISK_TIERS):
            with pytest.raises(ValueError) as e:
                resource = sky.Resources(cloud=cloud,
                                         disk_tier=unsupported_tier)
                resource.validate()
            assert f'is not supported' in str(e.value), str(e.value)


def test_optimize_disk_tier(enable_all_clouds, monkeypatch):
    # Hot Aisle has no static catalog: BEST needs a live, in-stock offer.
    monkeypatch.setenv('HOTAISLE_API_TOKEN', 'test-token')
    monkeypatch.setenv('HOTAISLE_TEAM', 'test-team')
    monkeypatch.setenv('HOTAISLE_ENDPOINT', 'https://example.test/api')
    monkeypatch.setattr(
        hotaisle_utils.HotAisleClient, 'list_available_virtual_machines',
        lambda self: [{
            'Quantity': 1,
            'OnDemandPrice': 100,
            'Specs': {
                'cpu_cores': 4,
                'ram_capacity': 16 * 1024**3
            },
        }])

    def _get_all_candidate_cloud(r: sky.Resources) -> Set[clouds.Cloud]:
        task = sky.Task()
        task.set_resources(r)
        _, per_cloud_candidates, _, _, _ = (
            optimizer._fill_in_launchable_resources(task,
                                                    blocked_resources=None))
        return set(per_cloud_candidates.keys())

    all_clouds = set(registry.CLOUD_REGISTRY.values())
    all_clouds_without_slurm = set()
    for cloud in all_clouds:
        if not isinstance(cloud, clouds.Slurm):
            all_clouds_without_slurm.add(cloud)

    # All cloud supports BEST disk tier.
    best_tier_resources = sky.Resources(disk_tier=resources_utils.DiskTier.BEST)
    best_tier_candidates = _get_all_candidate_cloud(best_tier_resources)
    assert (
        best_tier_candidates == all_clouds_without_slurm), best_tier_candidates

    # Only AWS, GCP, Azure, OCI supports LOW disk tier.
    low_tier_resources = sky.Resources(disk_tier=resources_utils.DiskTier.LOW)
    low_tier_candidates = _get_all_candidate_cloud(low_tier_resources)
    assert low_tier_candidates == set(
        map(registry.CLOUD_REGISTRY.get,
            ['aws', 'gcp', 'azure', 'oci', 'nebius'])), low_tier_candidates

    # Only AWS, GCP, Azure, OCI supports HIGH disk tier.
    high_tier_resources = sky.Resources(disk_tier=resources_utils.DiskTier.HIGH)
    high_tier_candidates = _get_all_candidate_cloud(high_tier_resources)
    assert high_tier_candidates == set(
        map(registry.CLOUD_REGISTRY.get,
            ['aws', 'gcp', 'azure', 'oci', 'nebius'])), high_tier_candidates

    # Only AWS, GCP supports ULTRA disk tier.
    ultra_tier_resources = sky.Resources(
        disk_tier=resources_utils.DiskTier.ULTRA)
    ultra_tier_candidates = _get_all_candidate_cloud(ultra_tier_resources)
    assert ultra_tier_candidates == set(
        map(registry.CLOUD_REGISTRY.get, ['aws', 'gcp'])), ultra_tier_candidates


def test_launch_dryrun_with_reservations_and_dummy_sink(enable_all_clouds):
    """
    Tests that 'sky launch --dryrun' with reservations configured
    does not raise an AssertionError when Optimizer processes DummySink.
    Simulates 'sky launch --gpus A100:8 --cloud aws --dryrun'
    """
    override_config_dict = {
        'aws': {
            'specific_reservations': ['cr-xxx', 'cr-yyy']
        }
    }
    runner = cli_testing.CliRunner()
    with skypilot_config.override_skypilot_config(override_config_dict):
        # Ensure AWS is treated as an enabled cloud. The enable_all_clouds
        # fixture should typically handle this.
        result = runner.invoke(
            command.launch, ['--cloud', 'aws', '--gpus', 'A100:8', '--dryrun'])

        # Check for a successful dryrun invocation
        if result.exit_code != 0:
            pytest.fail(f"'sky launch --dryrun' failed with exit code "
                        f"{result.exit_code}.\nOutput:\n{result.output}\n"
                        f"Exception Info: {result.exc_info}")

    # If no exception is raised and exit code is 0, the test passes.


def test_resource_hints_for_invalid_resources(capfd, enable_all_clouds):
    """Tests that helpful hints are shown when no matching resources are found."""
    # Test when there are no fuzzy candidates
    with pytest.raises(exceptions.ResourcesUnavailableError):
        _test_resources_launch(cloud=sky.AWS(), cpus=111, memory=999)
    stdout, _ = capfd.readouterr()
    assert 'Try specifying a different CPU count' in stdout
    assert 'add "+" to the end of the CPU count' in stdout
    assert 'Try specifying a different memory size' in stdout
    assert 'add "+" to the end of the memory size' in stdout
    assert 'Did you mean:' not in stdout  # No fuzzy candidates


# Parametrized test for accelerator memory filtering - enables parallel execution
# via pytest-xdist for faster CI runs while maintaining full cloud coverage.
@pytest.mark.parametrize(
    'spec,expected,unexpected',
    [
        # Test exact memory match - T4 has 16GB memory
        ({
            'accelerators': '16GB'
        }, ['T4'], []),
        # Test memory with plus (greater than or equal) - V100 has 32GB, A100 has 40GB/80GB
        ({
            'accelerators': '32GB+'
        }, ['V100', 'A100'], ['T4']),
        # Test list format with memory plus
        ({
            'accelerators': ['32GB+']
        }, ['V100', 'A100'], ['T4']),
        # Test dict format with multiple accelerators
        ({
            'accelerators': {
                '32GB+': 1,
                'T4': 1
            }
        }, ['V100', 'A100', 'T4'], []),
        # Test list format with multiple accelerators
        ({
            'accelerators': ['32GB+', 'T4']
        }, ['V100', 'A100', 'T4'], []),
        # Test list format with different memory specs
        ({
            'accelerators': ['32GB+', '16gb']
        }, ['V100', 'A100', 'T4'], []),
        # Test memory with different units (16GB in MB)
        ({
            'accelerators': '16384MB'
        }, ['T4'], []),
    ])
def test_accelerator_memory_filtering(capfd, enable_all_clouds, spec, expected,
                                      unexpected):
    """Test filtering accelerators by memory requirements."""
    _test_resources_from_yaml(spec)
    stdout, _ = capfd.readouterr()
    for acc in expected:
        assert acc in stdout, f'Expected {acc} in output for spec {spec}'
    for acc in unexpected:
        assert acc not in stdout, f'Unexpected {acc} in output for spec {spec}'


# Parametrized test for accelerator manufacturer filtering - enables parallel
# execution via pytest-xdist for faster CI runs.
@pytest.mark.parametrize(
    'spec,expected,unexpected',
    [
        # Test NVIDIA GPUs with exact memory - T4 has 16GB
        ({
            'accelerators': 'nvidia:16GB:1'
        }, ['T4'], []),
        # Test NVIDIA GPUs with memory plus - V100 has 32GB, A100 has 40GB/80GB
        ({
            'accelerators': 'nvidia:32GB+'
        }, ['V100', 'A100'], ['T4']),
    ])
def test_accelerator_manufacturer_filtering(capfd, enable_all_clouds, spec,
                                            expected, unexpected):
    """Test filtering accelerators by manufacturer."""
    _test_resources_from_yaml(spec)
    stdout, _ = capfd.readouterr()
    for acc in expected:
        assert acc in stdout, f'Expected {acc} in output for spec {spec}'
    for acc in unexpected:
        assert acc not in stdout, f'Unexpected {acc} in output for spec {spec}'


def test_candidate_logging(enable_all_clouds, capfd):
    """
    Verifies that the optimizer candidate log outputs the correct chosen/cheapest resource.
    """
    with sky.Dag() as dag:
        task = sky.Task('test_candidate_logging')
        task.set_resources([
            sky.Resources(accelerators={'L4': 1},
                          use_spot=True,
                          cloud=sky.AWS()),
            # Other more expensive GPUs
            sky.Resources(accelerators={'A100': 1}, use_spot=True),
            sky.Resources(accelerators={'H100': 1}, use_spot=True),
            sky.Resources(accelerators={'H200': 1}, use_spot=True),
        ])
    sky.optimize(dag)
    sky.stream_and_get(
        sky.launch(dag, dryrun=True, cluster_name=_unique_cluster_name()))
    stdout, _ = capfd.readouterr()
    l4_section = any(
        'L4:1' in line and '✔' in line for line in stdout.splitlines())
    assert l4_section, 'Expected L4:1 to be chosen.'
    assert f'Multiple {sky.AWS()} instances satisfy L4:1. The cheapest [spot](gpus=L4:1' in stdout, 'Expected L4:1 to be marked as cheapest.'
