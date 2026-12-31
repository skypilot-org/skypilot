"""Smoke tests for gang scheduling by the default Kubernetes scheduler.

They need Kubernetes 1.37 or later with the GenericWorkload feature gate and
the scheduling.k8s.io/v1beta1 API enabled, both off by default, and are skipped
on a cluster without them. The topology test also needs the
TopologyAwareWorkloadScheduling feature gate.

Capacity is controlled with an extended resource that only these tests use, so
that they do not depend on the size of the nodes or on what else runs there: a
node has one slot of it, and each pod requests one.
"""
import json
import subprocess
from typing import Any, Dict, List, Optional
import uuid

import pytest
from smoke_tests import smoke_tests_utils

import sky

# Carried by a cluster's pods, PodGroup and Workload.
_CLUSTER_LABEL = 'skypilot-was-test'
_POD_GROUPS = 'podgroups.scheduling.k8s.io'
_WORKLOADS = 'workloads.scheduling.k8s.io'


def _kubectl(*args: str, stdin: Optional[str] = None) -> Dict[str, Any]:
    out = subprocess.run(['kubectl', *args, '-o', 'json'],
                         input=stdin,
                         capture_output=True,
                         text=True,
                         check=True)
    return json.loads(out.stdout)


def _skip_unless_supported(num_nodes: int, topology: bool = False) -> List[str]:
    """Returns the names of num_nodes nodes to schedule on."""
    # A dry run is validated by the API server, which drops the constraint
    # when the topology feature gate is off.
    workload = {
        'apiVersion': 'scheduling.k8s.io/v1beta1',
        'kind': 'Workload',
        'metadata': {
            'name': 'skypilot-was-test-probe'
        },
        'spec': {
            'podGroupTemplates': [{
                'name': 'probe',
                'schedulingPolicy': {
                    'gang': {
                        'minCount': 1
                    }
                },
                'schedulingConstraints': {
                    'topology': [{
                        'key': 'kubernetes.io/hostname'
                    }]
                },
            }]
        },
    }
    try:
        served = _kubectl('create',
                          '--dry-run=server',
                          '-f',
                          '-',
                          stdin=json.dumps(workload))
    except subprocess.CalledProcessError as e:
        if 'no matches for kind' not in e.stderr:
            raise
        pytest.skip('The cluster does not serve the Workload API.')
    if topology and not served['spec']['podGroupTemplates'][0].get(
            'schedulingConstraints'):
        pytest.skip('TopologyAwareWorkloadScheduling is not enabled.')
    nodes = [
        node['metadata']['name']
        for node in _kubectl('get', 'nodes')['items']
        if not node['spec'].get('taints') and
        not node['spec'].get('unschedulable')
    ]
    if len(nodes) < num_nodes:
        pytest.skip(f'Needs {num_nodes} schedulable nodes, found {len(nodes)}.')
    return nodes[:num_nodes]


def _set_slot(node: str, resource: str, count: Optional[int]) -> str:
    """Gives the node this many slots; None removes the resource."""
    value = None if count is None else str(count)
    patch = json.dumps({
        'status': {
            field: {
                resource: value
            } for field in ('capacity', 'allocatable')
        }
    })
    return (f'kubectl patch node {node} --subresource=status --type=merge '
            f'-p \'{patch}\'')


def _task(name: str,
          resource: str,
          num_nodes: int,
          topology_key: Optional[str] = None,
          priority_class: Optional[str] = None) -> str:
    task = {
        'num_nodes': num_nodes,
        'resources': {
            'cpus': '0.5+',
            'memory': '1+',
        },
        'config': {
            'kubernetes': {
                'provision_timeout': 600,
                'workload_aware_scheduling': {
                    'enabled': True,
                },
                'custom_metadata': {
                    'labels': {
                        _CLUSTER_LABEL: name
                    }
                },
                'pod_config': {
                    'spec': {
                        'containers': [{
                            'resources': {
                                'requests': {
                                    resource: 1
                                },
                                'limits': {
                                    resource: 1
                                },
                            }
                        }]
                    }
                },
            }
        },
        'run': 'echo "rank $SKYPILOT_NODE_RANK"',
    }
    if topology_key is not None:
        task['config']['kubernetes']['workload_aware_scheduling'][
            'topology_key'] = topology_key
    if priority_class is not None:
        task['resources']['priority_class'] = priority_class
    # JSON is YAML.
    return smoke_tests_utils.write_task_yaml(json.dumps(task))


# Each step below runs in its own shell, so `exit` ends only that step. A check
# must not end in `a && b; c`, which ignores a failed `a`.


def _get_pod_nodes(name: str) -> str:
    """Sets $nodes to the node of each of the cluster's pods that has one."""
    return (f'nodes=$(kubectl get pods -A -l {_CLUSTER_LABEL}={name} '
            '-o jsonpath=\'{range .items[*]}{.spec.nodeName}{"\\n"}{end}\') '
            '|| exit 1; nodes=$(echo "$nodes" | grep . | sort); '
            'echo "nodes: $nodes"; ')


def _expect_none_scheduled(name: str) -> str:
    """Waits for the scheduler to reject the gang, then checks its pods."""
    condition = ('{.items[*].status.conditions[?(@.type=='
                 '"PodGroupInitiallyScheduled")].reason}')
    return (f'for i in $(seq 60); do reason=$(kubectl get {_POD_GROUPS} -A '
            f'-l {_CLUSTER_LABEL}={name} -o jsonpath=\'{condition}\'); '
            f'[ "$reason" = Unschedulable ] && break; sleep 2; done; '
            f'echo "reason: $reason"; [ "$reason" = Unschedulable ] || exit 1; '
            f'{_get_pod_nodes(name)}[ -z "$nodes" ]')


def _expect_scheduled_on(name: str, nodes: List[str]) -> str:
    expected = '\n'.join(sorted(nodes))
    return f'{_get_pod_nodes(name)}[ "$nodes" = "{expected}" ]'


def _expect_no_objects(name: str) -> str:
    """Waits for the cluster's pods, PodGroup and Workload to be gone."""
    return (f'for i in $(seq 30); do left=$(kubectl get '
            f'pods,{_POD_GROUPS},{_WORKLOADS} -A -l {_CLUSTER_LABEL}={name} '
            f'-o name) && [ -z "$left" ] && exit 0; sleep 2; done; '
            f'echo "left: $left"; exit 1')


def _wait_for_job(name: str) -> str:
    return smoke_tests_utils.get_cmd_wait_until_job_status_contains_matching_job_id(  # pylint: disable=line-too-long
        cluster_name=name,
        job_id='1',
        job_status=[sky.JobStatus.SUCCEEDED],
        timeout=360)


@pytest.mark.kubernetes
@pytest.mark.no_dependency
@pytest.mark.no_remote_server  # Patches nodes with kubectl directly.
def test_workload_aware_scheduling_gang_and_preemption():
    """A cluster's pods are scheduled, and preempted, all together.

    1. With room for one of its two pods, neither is scheduled. With room for
       both, the cluster runs.
    2. A more important cluster that needs one of the two nodes preempts both
       pods, not just the one in its way.
    3. sky down removes the PodGroup and the Workload.
    """
    nodes = _skip_unless_supported(num_nodes=2)
    name = smoke_tests_utils.get_cluster_name()
    low, high = f'{name}-l', f'{name}-h'
    tag = f'was{uuid.uuid4().hex[:8]}'
    resource = f'{tag}.skypilot.co/slot'
    infra = smoke_tests_utils.AGENT_K8S_INFRA
    low_task = _task(low, resource, num_nodes=2)
    high_task = _task(high, resource, num_nodes=1, priority_class=tag)
    smoke_tests_utils.run_one_test(
        smoke_tests_utils.Test(
            'workload_aware_scheduling_gang_and_preemption',
            [
                f'kubectl create priorityclass {tag} --value=1000',
                _set_slot(nodes[0], resource, 1),
                f'sky launch -y --async -c {low} {infra} {low_task}',
                _expect_none_scheduled(low),
                _set_slot(nodes[1], resource, 1),
                _wait_for_job(low),
                _expect_scheduled_on(low, nodes),
                f'sky launch -y -c {high} {infra} {high_task}',
                f'sky logs {high} 1 --status',
                f'{_get_pod_nodes(low)}[ -z "$nodes" ]',
                f'sky status --refresh {low}; ' +
                smoke_tests_utils.get_cmd_wait_until_cluster_is_not_found(
                    low, timeout=60),
                _expect_no_objects(low),
                f'sky down -y {high}',
                _expect_no_objects(high),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {low} {high} || true',
                f'kubectl delete priorityclass {tag} --ignore-not-found',
                *[_set_slot(node, resource, None) for node in nodes],
                f'rm -f {low_task} {high_task}'),
            timeout=smoke_tests_utils.get_timeout('kubernetes'),
        ))


@pytest.mark.kubernetes
@pytest.mark.no_dependency
@pytest.mark.no_remote_server  # Patches nodes with kubectl directly.
def test_workload_aware_scheduling_topology():
    """A cluster with a topology key waits for one domain with enough room.

    The two nodes that have room at first are in different racks.
    """
    nodes = _skip_unless_supported(num_nodes=3, topology=True)
    name = smoke_tests_utils.get_cluster_name()
    tag = f'was{uuid.uuid4().hex[:8]}'
    resource = f'{tag}.skypilot.co/slot'
    rack = f'{tag}.skypilot.co/rack'
    task = _task(name, resource, num_nodes=2, topology_key=rack)
    smoke_tests_utils.run_one_test(
        smoke_tests_utils.Test(
            'workload_aware_scheduling_topology',
            [
                f'kubectl label node {nodes[0]} {rack}=a',
                f'kubectl label node {nodes[1]} {nodes[2]} {rack}=b',
                _set_slot(nodes[0], resource, 1),
                _set_slot(nodes[1], resource, 1),
                f'sky launch -y --async -c {name} '
                f'{smoke_tests_utils.AGENT_K8S_INFRA} {task}',
                _expect_none_scheduled(name),
                _set_slot(nodes[2], resource, 1),
                _wait_for_job(name),
                _expect_scheduled_on(name, nodes[1:]),
                f'sky down -y {name}',
                _expect_no_objects(name),
            ],
            smoke_tests_utils.chain_teardown(
                f'sky down -y {name} || true',
                *[_set_slot(node, resource, None) for node in nodes],
                f'kubectl label node {" ".join(nodes)} {rack}-',
                f'rm -f {task}'),
            timeout=smoke_tests_utils.get_timeout('kubernetes'),
        ))
