"""Golden snapshot tests for sky/templates/kubernetes-ray.yml.j2.

``kubernetes-ray.yml.j2`` is a large, load-bearing template: it renders the
full Ray autoscaler config and Kubernetes pod spec for every cluster launched
on Kubernetes. It has many Jinja guards (``is defined`` / ``is not none``) whose
combinations decide which node selectors, affinities, tolerations, sidecars,
volumes and resource requests appear in the rendered manifest.

These tests pin the *rendered output* for a representative set of input
permutations so that a future refactor of the template — or of the variable
plumbing that feeds it — can be checked against a golden baseline. A refactor
that changes the rendered manifest for any covered input shows up as a readable
diff instead of a silent behavior change.

How it renders
--------------
Each case is rendered through the same helper production uses,
``common_utils.fill_template``, so the tests exercise the real Jinja
environment (undefined-variable and whitespace semantics), not a hand-rolled
one. The pod fields computed in Python (``kubernetes_utils.get_pod_fields``)
are then merged into the rendered pod with
``kubernetes_utils.combine_pod_fields``, as ``write_cluster_config`` does.

The fixture
-----------
``base_variables()`` returns the variables dict for a minimal CPU-only,
single-node launch. Its keys are derived from the two places that build the
template variables in production:

* ``Kubernetes.make_deploy_resources_variables`` (sky/clouds/kubernetes.py) —
  the ``deploy_vars`` dict and its conditionally-added keys
  (``k8s_cpu_limit``, ``k8s_ephemeral_storage``, the ``k8s_enable_*`` docker /
  gpudirect flags, ...).
* ``backend_utils.write_cluster_config`` — the extra keys merged on top
  (``cluster_name_on_cloud``, ``num_nodes``, ``credentials``, ``labels``,
  ``volume_mounts``, the install-command blobs, ...), plus
  ``initial_setup_commands`` from ``resources.py``.

Opaque command blobs (e.g. ``ray_installation_commands``) are set to short
placeholder strings rather than the real multi-hundred-line constants: the
goal is to pin the *template structure*, not to re-pin an unrelated constant
every time it changes. Machine- or time-specific values (usernames, wheel
hashes, local paths) are pinned to fixed literals so the goldens are
deterministic. Volume-mount entries are plain dicts with the same fields as the
``VolumeInfo`` objects production passes (Jinja attribute access falls back to
dict lookup), keeping the fixture self-contained and JSON-serializable.

To extend the fixture when the template starts consuming a new variable, add it
to ``base_variables()`` (and, if it is only set on some paths, to the relevant
cases below).

Golden format
-------------
The refactor-safety goal is *semantic* identity of the rendered manifest, so
each golden is the parsed YAML normalized to canonical JSON (``yaml.safe_load``
-> ``json.dumps`` with sorted keys). This ignores benign whitespace/key-order
churn and fails only on a real structural change. Goldens live in
``testdata/kubernetes_ray_template/<case>.json``.

The goldens pin the manifest's structural and scheduling-relevant fields
(node selectors, affinities, tolerations, resource requests/limits, volumes,
sidecars, annotations, ...). The large generated shell blobs -- the container
``command``/``args`` and the Ray ``setup_commands`` -- are *not* pinned: they
are multi-kilobyte bash scripts that churn with unrelated constant changes and
would make golden diffs unreviewable. ``_OMITTED_FIELDS`` lists them; each is
replaced by a fixed sentinel during normalization so the field's *presence*
(and its place in the structure) is still pinned, but its content is not.

To update the goldens after an intentional template change, run this file with
``UPDATE_SNAPSHOT=1`` set, e.g.::

    UPDATE_SNAPSHOT=1 pytest <path to this test file>

Review the resulting diff before committing.
"""
import copy
import difflib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict

import pytest
import yaml

import sky
from sky.clouds import kubernetes
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.utils import common_utils

TEMPLATE_NAME = 'kubernetes-ray.yml.j2'
TEMPLATE_PATH = Path(sky.__file__).parent / 'templates' / TEMPLATE_NAME
TESTDATA_DIR = (Path(__file__).parent / 'testdata' / 'kubernetes_ray_template')


def base_variables() -> Dict[str, Any]:
    """Variables for a minimal CPU-only, single-node Kubernetes launch.

    See the module docstring for how the key set is derived and how to extend
    it. Conditionally-added keys that production only sets on some paths (the
    ``is defined`` guards: ``k8s_ephemeral_storage``, ``k8s_cpu_limit``,
    ``k8s_memory_limit``, ``k8s_ephemeral_storage_limit``,
    ``preemption_hook_timeout``) are intentionally absent from the base so those
    template branches stay off unless a case adds them.
    """
    return {
        # --- Kubernetes.make_deploy_resources_variables ---
        'instance_type': '4CPU--16GB',
        'custom_resources': None,
        'cpus': '4',
        'memory': '16',
        'accelerator_count': '0',
        'timeout': '600',
        'k8s_efa_count': None,
        'k8s_efa_same_az': False,
        'k8s_port_mode': 'portforward',
        'k8s_acc_label_key': None,
        'k8s_acc_label_values': None,
        'k8s_service_account_name': 'skypilot-service-account',
        'k8s_is_controller': False,
        'k8s_automount_sa_token': 'true',
        'k8s_fuse_device_required': False,
        'k8s_kueue_local_queue_name': None,
        'k8s_kai_queue_name': None,
        'k8s_kai_preemptibility': None,
        'k8s_kai_topology': None,
        'k8s_kai_required_topology_level': None,
        'k8s_kai_preferred_topology_level': None,
        'k8s_kai_scheduler_name': 'kai-scheduler',
        'k8s_workload_aware_scheduling': False,
        'k8s_workload_topology_key': None,
        'k8s_skypilot_system_namespace': 'skypilot-system',
        'k8s_fusermount_shared_dir': '/var/run/fusermount',
        'k8s_fusermount_setup_command': 'FUSERMOUNT_SETUP_COMMAND',
        'k8s_spot_label_key': None,
        'k8s_spot_label_value': None,
        'tpu_requested': False,
        'k8s_topology_label_key': None,
        'k8s_topology_label_value': None,
        'k8s_resource_key': None,
        'k8s_env_vars': {
            'SKYPILOT_IN_CLUSTER_CONTEXT_NAME': 'my-k8s-context',
            'NVIDIA_VISIBLE_DEVICES': 'none',
        },
        'image_id': 'us-docker.pkg.dev/skypilot-oss/skypilot/skypilot:latest',
        'ray_installation_commands': 'RAY_INSTALLATION_COMMANDS',
        'ray_installed_check_command': 'RAY_INSTALLED_CHECK_COMMAND',
        'ray_patches_cmd': 'RAY_PATCHES_CMD',
        'ray_head_start_command': 'RAY_HEAD_START_COMMAND',
        'skypilot_ray_port': 6380,
        'ray_worker_start_command': 'RAY_WORKER_START_COMMAND',
        'k8s_high_availability_deployment_volume_mount_name': 'sky-persistent',
        'k8s_high_availability_deployment_volume_mount_path': '/sky-persistent',
        'k8s_high_availability_deployment_setup_script_path': '/sky-setup.sh',
        'k8s_high_availability_deployment_run_script_dir': '/sky-run',
        'k8s_high_availability_restarting_signal_file': '/sky-restart',
        'ha_recovery_log_path': '/sky-recovery.log',
        'sky_python_cmd': 'python3',
        'sky_unset_pythonpath_and_set_cwd': 'unset PYTHONPATH && cd ~',
        'k8s_high_availability_storage_class_name': None,
        'avoid_label_keys': None,
        'k8s_enable_flex_start': False,
        'k8s_max_run_duration_seconds': None,
        'k8s_network_type': 'none',
        'k8s_together_ib_resource_key': None,
        'k8s_context': 'my-k8s-context',
        'k8s_namespace': 'default',
        'k8s_host_network': False,
        'k8s_enable_gpudirect_tcpx': False,
        'k8s_enable_gpudirect_tcpxo': False,
        'k8s_enable_gpudirect_rdma': False,
        'k8s_enable_gpudirect_rdma_a4': False,
        'k8s_ipc_lock_capability': False,
        'k8s_enable_oci_roce': False,
        'k8s_rdma_host_device_access': False,
        'k8s_apt_mirrors': None,
        'k8s_enable_docker_all': False,
        'k8s_enable_docker_build': False,
        'k8s_docker_config_dict': None,
        # --- Resources.make_deploy_variables ---
        'docker_login_config': None,
        # --- backend_utils.write_cluster_config ---
        'cluster_name_on_cloud': 'sky-cluster-abc123',
        'num_nodes': 1,
        'disk_size': 256,
        'user': 'testuser',
        'workspace': 'default',
        'original_user': 'testuser',
        'labels': {},
        'conda_installation_commands': 'CONDA_INSTALLATION_COMMANDS',
        'uv_installation_commands': 'UV_INSTALLATION_COMMANDS',
        'skypilot_wheel_installation_commands': 'WHEEL_INSTALLATION_COMMANDS',
        'copy_skypilot_templates_commands': 'COPY_TEMPLATES_COMMANDS',
        'raise_nofile_limit_command': 'RAISE_NOFILE_LIMIT_COMMAND',
        'ray_port': 6379,
        'ray_dashboard_port': 8265,
        'credentials': {},
        'sky_remote_path': '/tmp/sky_wheels',
        'sky_local_path': '/tmp/local_wheel.whl',
        'sky_ray_yaml_remote_path': '~/.sky/sky_ray.yml',
        'sky_ray_yaml_local_path': '/tmp/sky_ray.yml',
        'sky_wheel_hash': 'WHEELHASH',
        'ssh_max_sessions_config': 'SSH_MAX_SESSIONS_CONFIG',
        'ssh_private_key': '~/.ssh/sky-key',
        'high_availability': False,
        'volume_mounts': [],
        'ephemeral_volume_mounts': [],
        'volume_mount_rw_paths': [],
        'runcmd': [],
        'priority_class': None,
        # --- resources.py extra_template_variables ---
        'initial_setup_commands': [],
        'k8s_networking_mode': 'portforward',
    }


# GPU node selector labels reused across the accelerator cases.
_GPU_LABEL_KEY = 'skypilot.co/accelerator'
_GPU_ENV_VARS = {'SKYPILOT_IN_CLUSTER_CONTEXT_NAME': 'my-k8s-context'}

# A ReadWriteMany PVC mount and a hostPath mount, shaped like the VolumeInfo
# objects write_cluster_config passes to the template.
_VOLUME_MOUNTS = [
    {
        'name': 'my-pvc-volume',
        'path': '/mnt/pvc',
        'volume_name_on_cloud': 'sky-pvc-abc123',
        'volume_id_on_cloud': None,
        'sub_path': 'subdir',
        'volume_type': 'k8s-pvc',
        'host_path': None,
    },
    {
        'name': 'my-hostpath-volume',
        'path': '/mnt/host',
        'volume_name_on_cloud': None,
        'volume_id_on_cloud': None,
        'sub_path': None,
        'volume_type': 'k8s-hostpath',
        'host_path': '/data/on/host',
    },
]
_EPHEMERAL_VOLUME_MOUNTS = [{
    'name': 'sky-cluster-abc123-ephemeral',
    'path': '/mnt/scratch',
    'volume_type': 'k8s-pvc',
    'size': '100',
}]

# Each case is a set of overrides merged onto base_variables(). Cases are
# one-dimension-at-a-time from the base unless named "everything_*".
CASES: Dict[str, Dict[str, Any]] = {
    'base_cpu': {},
    'gpu_single_label_value': {
        'accelerator_count': '1',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['H100'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'k8s_env_vars': _GPU_ENV_VARS,
    },
    'gpu_multiple_label_values': {
        'accelerator_count': '1',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['A100', 'A100-80GB', 'A100-SXM'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'k8s_env_vars': _GPU_ENV_VARS,
    },
    # Together AI cluster on the RDMA shared device plugin: rdma/infiniband
    # instead of nvidia.com/rdma_ib.
    'together_shared_ib': {
        'accelerator_count': '8',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['H100'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'k8s_network_type': 'together',
        'k8s_together_ib_resource_key': 'rdma/infiniband',
        'k8s_ipc_lock_capability': True,
        'k8s_env_vars': _GPU_ENV_VARS,
    },
    'tpu': {
        'accelerator_count': '4',
        'tpu_requested': True,
        'k8s_acc_label_key': 'cloud.google.com/gke-tpu-accelerator',
        'k8s_acc_label_values': ['tpu-v5-lite-podslice'],
        'k8s_topology_label_key': 'cloud.google.com/gke-tpu-topology',
        'k8s_topology_label_value': '2x2',
        'k8s_resource_key': 'google.com/tpu',
        'k8s_env_vars': _GPU_ENV_VARS,
    },
    'cpu_avoid_label_keys': {
        'avoid_label_keys': [
            'nvidia.com/gpu.present', 'cloud.google.com/gke-tpu-accelerator'
        ],
    },
    'spot': {
        'k8s_spot_label_key': 'cloud.google.com/gke-spot',
        'k8s_spot_label_value': 'true',
    },
    'ephemeral_storage': {
        'k8s_ephemeral_storage': '256',
    },
    'pod_resource_limits': {
        'k8s_cpu_limit': 4.0,
        'k8s_memory_limit': 16.0,
        'k8s_ephemeral_storage_limit': 256.0,
    },
    'custom_service_account': {
        'k8s_service_account_name': 'my-custom-sa',
        'k8s_automount_sa_token': 'false',
    },
    'controller': {
        'k8s_service_account_name': 'skypilot-controller-service-account',
        'k8s_is_controller': True,
    },
    'remote_identity_none': {
        'k8s_automount_sa_token': 'false',
        'k8s_remote_identity_none': True,
    },
    'user_labels': {
        'labels': {
            'team': 'research',
            'cost-center': 'ml-platform',
            'env': 'staging',
        },
    },
    'fuse_enabled': {
        'k8s_fuse_device_required': True,
    },
    'high_availability': {
        'high_availability': True,
        'k8s_high_availability_storage_class_name': 'standard-rwo',
    },
    'multinode': {
        'num_nodes': 3,
    },
    'kueue': {
        'k8s_kueue_local_queue_name': 'user-queue',
        'k8s_max_run_duration_seconds': 3600,
    },
    'kai': {
        'k8s_kai_queue_name': 'team-queue',
        'k8s_kai_preemptibility': 'preemptible',
        'k8s_kai_topology': 'fabric',
        'k8s_kai_required_topology_level': 'block',
        'k8s_kai_preferred_topology_level': 'rack',
        'priority_class': 'low-priority',
        'num_nodes': 2,
    },
    'workload_aware_scheduling': {
        'k8s_workload_aware_scheduling': True,
        'k8s_workload_topology_key': 'topology.kubernetes.io/rack',
        'priority_class': 'low-priority',
        'num_nodes': 2,
    },
    'docker_all': {
        'k8s_enable_docker_all': True,
        'k8s_docker_dind_image': 'docker:29.3-dind',
        'k8s_docker_buildkit_image': 'moby/buildkit:v0.28.0-rootless',
        'k8s_docker_config_dict': {
            'mode': 'all',
            'cache_volume': None
        },
    },
    'docker_build': {
        'k8s_enable_docker_build': True,
        'k8s_docker_dind_image': 'docker:29.3-dind',
        'k8s_docker_buildkit_image': 'moby/buildkit:v0.28.0-rootless',
        'k8s_docker_config_dict': {
            'mode': 'build',
            'cache_volume': 'buildkit-cache'
        },
    },
    'gpudirect_tcpx': {
        'accelerator_count': '8',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['H100'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'k8s_network_type': 'gcp_tcpx',
        'k8s_enable_gpudirect_tcpx': True,
        'k8s_ipc_lock_capability': True,
        'k8s_env_vars': _GPU_ENV_VARS,
    },
    'efa_same_az_multinode': {
        'num_nodes': 2,
        'accelerator_count': '8',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['H100'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'k8s_network_type': 'aws_efa',
        'k8s_efa_count': '4',
        'k8s_efa_same_az': True,
        'k8s_env_vars': _GPU_ENV_VARS,
    },
    'host_network': {
        'k8s_host_network': True,
        'k8s_env_vars': {
            'SKYPILOT_IN_CLUSTER_CONTEXT_NAME': 'my-k8s-context',
            'NVIDIA_VISIBLE_DEVICES': 'none',
            'SKYPILOT_HOST_NETWORK': '1',
            'SKYPILOT_RAY_PORTS_CONFIGMAP_NAME': 'sky-cluster-abc123-ray-ports',
            'SKYPILOT_RAY_PORTS_CONFIGMAP_NAMESPACE': 'default',
        },
    },
    'oci_roce': {
        'accelerator_count': '8',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['H100'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'k8s_network_type': 'oci_roce',
        'k8s_enable_oci_roce': True,
        'k8s_rdma_host_device_access': True,
        'k8s_ipc_lock_capability': True,
        'k8s_host_network': True,
        'k8s_env_vars': _GPU_ENV_VARS,
    },
    # The SR-IOV delivery model: the pod keeps its own network namespace and
    # receives virtual functions, so none of hostNetwork, the /dev/infiniband
    # hostPath or privileged appear -- and the Multus attachment count has to
    # agree with the resource request. Rendering the whole manifest is what
    # pins those against each other in one artifact.
    'oci_roce_sriov': {
        'accelerator_count': '8',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['H100'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'k8s_network_type': 'oci_roce',
        'k8s_enable_oci_roce': True,
        'k8s_rdma_host_device_access': False,
        'k8s_ipc_lock_capability': True,
        'k8s_host_network': False,
        'k8s_rdma_nic_resource': 'nvidia.com/rdma-vf',
        'k8s_rdma_nic_count': 16,
        'k8s_rdma_networks': ','.join(['default/rdma-vf'] * 16),
        'k8s_env_vars': _GPU_ENV_VARS,
    },
    'volume_mounts': {
        'volume_mounts': _VOLUME_MOUNTS,
        'volume_mount_rw_paths': ['/mnt/pvc', '/mnt/host'],
        'ephemeral_volume_mounts': _EPHEMERAL_VOLUME_MOUNTS,
    },
    'flex_start_priority_preemption': {
        'k8s_enable_flex_start': True,
        'priority_class': 'high-priority',
        'preemption_hook_timeout': 120,
    },
    'everything_on_gpu_singlenode': {
        'accelerator_count': '8',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['H100', 'H100-80GB'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'k8s_network_type': 'together',
        'k8s_together_ib_resource_key': 'nvidia.com/rdma_ib',
        'k8s_ipc_lock_capability': True,
        'k8s_env_vars': _GPU_ENV_VARS,
        'k8s_spot_label_key': 'cloud.google.com/gke-spot',
        'k8s_spot_label_value': 'true',
        'k8s_fuse_device_required': True,
        'k8s_kueue_local_queue_name': 'user-queue',
        'k8s_max_run_duration_seconds': 7200,
        'k8s_service_account_name': 'my-custom-sa',
        'priority_class': 'high-priority',
        'preemption_hook_timeout': 120,
        'labels': {
            'team': 'research'
        },
        'k8s_ephemeral_storage': '512',
        'k8s_cpu_limit': 8.0,
        'k8s_memory_limit': 64.0,
        'k8s_ephemeral_storage_limit': 512.0,
        'volume_mounts': _VOLUME_MOUNTS,
        'volume_mount_rw_paths': ['/mnt/pvc'],
        'k8s_enable_docker_all': True,
        'k8s_docker_dind_image': 'docker:29.3-dind',
        'k8s_docker_buildkit_image': 'moby/buildkit:v0.28.0-rootless',
        'k8s_docker_config_dict': {
            'mode': 'all',
            'cache_volume': None
        },
        'initial_setup_commands': ['echo hello', 'echo world'],
        'runcmd': ['echo "runcmd first"'],
    },
    'everything_on_multinode_ha': {
        'num_nodes': 4,
        'accelerator_count': '8',
        'k8s_acc_label_key': _GPU_LABEL_KEY,
        'k8s_acc_label_values': ['H100'],
        'k8s_resource_key': 'nvidia.com/gpu',
        'high_availability': True,
        'k8s_high_availability_storage_class_name': 'standard-rwo',
        'k8s_host_network': True,
        'k8s_network_type': 'gcp_gpudirect_rdma',
        'k8s_enable_gpudirect_rdma': True,
        'k8s_enable_gpudirect_rdma_a4': True,
        'k8s_ipc_lock_capability': True,
        'k8s_env_vars': {
            'SKYPILOT_IN_CLUSTER_CONTEXT_NAME': 'my-k8s-context',
            'SKYPILOT_HOST_NETWORK': '1',
            'SKYPILOT_RAY_PORTS_CONFIGMAP_NAME': 'sky-cluster-abc123-ray-ports',
            'SKYPILOT_RAY_PORTS_CONFIGMAP_NAMESPACE': 'default',
        },
        'k8s_enable_docker_build': True,
        'k8s_docker_dind_image': 'docker:29.3-dind',
        'k8s_docker_buildkit_image': 'moby/buildkit:v0.28.0-rootless',
        'k8s_docker_config_dict': {
            'mode': 'build',
            'cache_volume': 'buildkit-cache'
        },
        'preemption_hook_timeout': 300,
        'k8s_apt_mirrors': ['mirror.example.com', 'mirror2.example.com'],
    },
    # A password that would break the YAML if it were not quoted.
    'docker_login': {
        'image_id': 'registry.example.com/team/image:v1',
        'docker_login_config': {
            'username': 'robot$puller',
            'password': 'p@ss: "word" #1\n{{x}}',
            'server': 'registry.example.com',
        },
    },
}


def _build_variables(case_name: str) -> Dict[str, Any]:
    """Merges a case onto the base and derives the computed pod fields.

    ``pod_fields`` is built by calling the same production helper
    (``kubernetes_utils.get_pod_fields``) that
    ``make_deploy_resources_variables`` uses, from the raw accelerator, spot
    and flex-start vars the case carries. Deriving it here rather than hard-coding it is what
    makes the goldens a semantic-identity proof for the Python lift.
    """
    variables = base_variables()
    variables.update(CASES[case_name])
    variables['pod_fields'] = kubernetes_utils.get_pod_fields(
        acc_label_key=variables['k8s_acc_label_key'],
        acc_label_values=variables['k8s_acc_label_values'],
        avoid_label_keys=variables['avoid_label_keys'],
        topology_label_key=variables['k8s_topology_label_key'],
        topology_label_value=variables['k8s_topology_label_value'],
        spot_label_key=variables['k8s_spot_label_key'],
        spot_label_value=variables['k8s_spot_label_value'],
        enable_flex_start=variables['k8s_enable_flex_start'],
    )
    return variables


def _render(variables: Dict[str, Any]) -> str:
    """Render the manifest the way write_cluster_config builds it.

    The pod fields computed in Python are taken out of the variables, the
    template goes through the production fill_template helper, and the
    production combine_pod_fields helper merges the pod fields in.
    """
    variables = dict(variables)
    pod_fields = variables.pop('pod_fields')
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = os.path.join(tmpdir, 'rendered.yml')
        common_utils.fill_template(TEMPLATE_NAME, variables, output_path)
        with open(output_path, 'r', encoding='utf-8') as f:
            rendered = yaml.safe_load(f.read())
    return yaml.safe_dump(
        kubernetes_utils.combine_pod_fields(rendered, pod_fields))


# Fields whose values are large generated shell blobs, not structural or
# scheduling-relevant manifest content. They are multi-kilobyte bash scripts
# (the main container args is ~23 KB) that churn with unrelated constant
# changes and would drown out the meaningful diff. Each is replaced by a
# sentinel during normalization so its presence is still pinned but its content
# is not. This is a deliberate list, not a size heuristic; extend it if a new
# opaque command/script field appears in the manifest.
#   - args, command: every container's entrypoint/args (main pod, DinD /
#     BuildKit sidecars, init containers, the HA deployment).
#   - setup_commands: the Ray autoscaler's top-level setup script.
_OMITTED_FIELDS = frozenset({'args', 'command', 'setup_commands'})
_OMITTED_SENTINEL = '<omitted>'


def _omit_opaque_fields(obj: Any) -> Any:
    """Recursively replace _OMITTED_FIELDS values with the sentinel."""
    if isinstance(obj, dict):
        return {
            k: (_OMITTED_SENTINEL
                if k in _OMITTED_FIELDS else _omit_opaque_fields(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_omit_opaque_fields(v) for v in obj]
    return obj


def _normalize(rendered: str) -> str:
    """Normalize rendered YAML to canonical, deterministic JSON.

    Parsing then re-serializing with sorted keys collapses benign
    whitespace/key-order differences so the golden fails only on a real
    structural change to the manifest. Opaque command/script fields
    (``_OMITTED_FIELDS``) are replaced by a sentinel first.
    """
    parsed = _omit_opaque_fields(yaml.safe_load(rendered))
    return json.dumps(parsed, indent=2, sort_keys=True) + '\n'


def _assert_matches_snapshot(case_name: str, normalized: str) -> None:
    snapshot_path = TESTDATA_DIR / f'{case_name}.json'

    if os.environ.get('UPDATE_SNAPSHOT') == '1':
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(normalized, encoding='utf-8')
        return

    if not snapshot_path.exists():
        pytest.fail(f'Snapshot file not found: {snapshot_path}\n'
                    f'Run with UPDATE_SNAPSHOT=1 to create it.')

    expected = snapshot_path.read_text(encoding='utf-8')
    if normalized != expected:
        diff = difflib.unified_diff(
            expected.splitlines(keepends=True),
            normalized.splitlines(keepends=True),
            fromfile=f'{case_name}.json (expected)',
            tofile=f'{case_name}.json (actual)',
        )
        pytest.fail(
            f'Rendered manifest does not match snapshot: {snapshot_path}\n\n'
            f'Diff:\n{"".join(diff)}\n\n'
            f'Run with UPDATE_SNAPSHOT=1 to update the snapshot.')


@pytest.mark.parametrize('case_name', list(CASES.keys()))
def test_kubernetes_ray_template_snapshot(case_name: str) -> None:
    """Rendered manifest matches the golden for each input permutation."""
    variables = _build_variables(case_name)
    rendered = _render(variables)
    _assert_matches_snapshot(case_name, _normalize(rendered))


def test_sriov_pod_is_coherent() -> None:
    """The SR-IOV manifest's invariants, asserted rather than just golden-ed.

    A golden pins these too, but accepts whatever a careless UPDATE_SNAPSHOT=1
    produces. These are the properties that make the pod work at all: one
    Multus attachment per requested VF, and none of the bare-metal device
    access the VF model exists to avoid.
    """
    rendered = _render(_build_variables('oci_roce_sriov'))
    pod = yaml.safe_load(
        rendered)['available_node_types']['ray_head_default']['node_config']

    annotation = pod['metadata']['annotations']['k8s.v1.cni.cncf.io/networks']
    container = pod['spec']['containers'][0]
    nic_count = container['resources']['limits']['nvidia.com/rdma-vf']
    assert len(annotation.split(',')) == int(nic_count)
    # Requesting without limiting would let the pod schedule with fewer NICs.
    assert container['resources']['requests']['nvidia.com/rdma-vf'] == nic_count

    assert 'hostNetwork' not in pod['spec']
    assert 'dnsPolicy' not in pod['spec']
    assert not container['securityContext'].get('privileged')
    assert 'IPC_LOCK' in container['securityContext']['capabilities']['add']
    mounts = [m['mountPath'] for m in container.get('volumeMounts', [])]
    assert '/dev/infiniband' not in mounts


def _ray_node_env(case_name: str) -> Dict[str, Any]:
    pod = yaml.safe_load(_render(_build_variables(
        case_name)))['available_node_types']['ray_head_default']['node_config']
    container = next(
        c for c in pod['spec']['containers'] if c['name'] == 'ray-node')
    return {e['name']: e for e in container['env']}


def test_tpu_pod_sets_tpu_name_from_pod_name() -> None:
    """GKE sets the other TPU_* vars but not TPU_NAME, which Ray needs."""
    assert _ray_node_env('tpu')['TPU_NAME'] == {
        'name': 'TPU_NAME',
        'valueFrom': {
            'fieldRef': {
                'fieldPath': 'metadata.name'
            }
        },
    }
    assert 'TPU_NAME' not in _ray_node_env('base_cpu')


def test_pod_config_tpu_name_overrides_template() -> None:
    """A user TPU_NAME (today's workaround) wins and leaves one source."""
    rendered = yaml.safe_load(_render(_build_variables('tpu')))
    overrides = {
        'kubernetes': {
            'pod_config': {
                'spec': {
                    'containers': [{
                        'name': 'ray-node',
                        'env': [{
                            'name': 'TPU_NAME',
                            'value': 'custom'
                        }]
                    }]
                }
            }
        }
    }
    merged = kubernetes_utils.combine_pod_config_fields(rendered, overrides)
    pod = merged['available_node_types']['ray_head_default']['node_config']
    container = next(
        c for c in pod['spec']['containers'] if c['name'] == 'ray-node')
    assert [e for e in container['env'] if e['name'] == 'TPU_NAME'] == [{
        'name': 'TPU_NAME',
        'value': 'custom'
    }]


def test_tpu_pod_name_fits_ray_slice_name_limit() -> None:
    """Ray uses TPU_NAME as a label value (<= 63 chars) and does not check it
    at `ray start`. Pod names are `<cluster>-head` / `<cluster>-worker<i>`."""
    longest = ('x' * kubernetes.Kubernetes._MAX_CLUSTER_NAME_LEN_LIMIT +
               '-worker9999')
    assert len(longest) <= 63


# Verbs Kubernetes' privilege-escalation prevention does NOT gate on RBAC
# objects. `create` and `update` are checked against what the requester
# already holds; deletion is not checked at all, so granting it to a workload
# pod lets that pod remove bindings the control plane depends on.
_UNGATED_RBAC_VERBS = {'delete', 'deletecollection', '*'}

_RBAC_RESOURCES = {'clusterroles', 'clusterrolebindings', '*'}


@pytest.mark.parametrize('case_name', list(CASES.keys()))
def test_cluster_role_grants_no_ungated_rbac_verb(case_name: str) -> None:
    """The workload ClusterRole never grants a deletion verb on RBAC objects.

    A golden pins the verb list too, but would accept whatever a careless
    UPDATE_SNAPSHOT=1 produces. This is the property that matters: every pod
    SkyPilot launches holds this ClusterRole, and deletion of RBAC objects is
    the one verb no admission check stands in front of.
    """
    rendered = yaml.safe_load(_render(_build_variables(case_name)))
    cluster_role = rendered['provider'].get('autoscaler_cluster_role')
    if cluster_role is None:
        # Not rendered at all for a workload cluster, which is stronger than
        # rendering it without the verb.
        return
    rules = cluster_role['rules']

    offenders = [
        rule for rule in rules if _RBAC_RESOURCES &
        set(rule.get('resources') or []) and _UNGATED_RBAC_VERBS &
        set(rule.get('verbs') or [])
    ]
    assert not offenders, (
        f'ClusterRole grants an ungated deletion verb on RBAC objects: '
        f'{offenders}')


_PROVISIONER_ONLY_ROLES = (
    'autoscaler_cluster_role',
    'autoscaler_cluster_role_binding',
    'autoscaler_skypilot_system_role',
    'autoscaler_skypilot_system_role_binding',
    'autoscaler_ingress_role',
    'autoscaler_ingress_role_binding',
)


def test_workload_cluster_gets_no_provisioner_roles() -> None:
    """A workload cluster requests none of the provisioner-only roles.

    Conditional rendering is only a boundary because the two kinds of cluster
    also resolve to different service accounts — bindings naming one shared
    account would re-grant every pod in the namespace regardless of which
    cluster created them. So both halves are asserted together.
    """
    workload = yaml.safe_load(_render(_build_variables('base_cpu')))['provider']
    controller = yaml.safe_load(_render(
        _build_variables('controller')))['provider']

    assert (workload['autoscaler_service_account']['metadata']['name'] !=
            controller['autoscaler_service_account']['metadata']['name'])

    for field in _PROVISIONER_ONLY_ROLES:
        assert field not in workload, (
            f'workload cluster should not request {field}')
        assert field in controller, (f'controller cluster still needs {field}')

    # The namespaced role is autodown's, so both keep it -- each bound to its
    # own account rather than to one shared subject.
    for spec in (workload, controller):
        assert spec['autoscaler_role_binding']['subjects'][0]['name'] == (
            spec['autoscaler_service_account']['metadata']['name'])


def test_controller_prefix_resolves_to_the_controller_identity() -> None:
    """What the identity branch keys on: the display name's prefix."""
    from sky.utils import common

    assert common.is_controller_name('sky-jobs-controller-abc123')
    assert common.is_controller_name('sky-serve-controller-abc123')
    # name_on_cloud is transformed and never carries the prefix; reading it
    # instead of display_name would make the check silently always False.
    assert not common.is_controller_name('my-cluster')
    assert not common.is_controller_name('jobs-controller')


def test_a_user_cannot_claim_the_controller_identity_by_naming() -> None:
    """Launching under a controller prefix is refused, so naming can't escalate.

    Because the identity branch keys on that prefix, this guard is now
    load-bearing for a permission boundary rather than a naming convention --
    and nothing at the guard itself says so. Relaxing it would silently turn
    into privilege escalation, and this test is what fails on that day.
    """
    from sky import exceptions
    from sky.utils import controller_utils

    for name in ('sky-jobs-controller-mine', 'sky-serve-controller-mine'):
        with pytest.raises(exceptions.NotSupportedError):
            controller_utils.check_cluster_name_not_controller(name)


@pytest.mark.parametrize('case_name', list(CASES.keys()))
def test_kubernetes_ray_template_render_is_deterministic(
        case_name: str) -> None:
    """Rendering the same variables twice yields byte-identical output.

    Guards against nondeterminism (unordered iteration, time/random values)
    leaking into the goldens.
    """
    variables = _build_variables(case_name)
    first = _normalize(_render(copy.deepcopy(variables)))
    second = _normalize(_render(copy.deepcopy(variables)))
    assert first == second


def test_original_user_annotation_is_escaped() -> None:
    """A username with YAML-significant characters round-trips verbatim."""
    user = 'al"ice\\x41 \\N, "k": "v" #c'
    variables = _build_variables('base_cpu')
    variables['original_user'] = user
    pod = yaml.safe_load(_render(
        variables))['available_node_types']['ray_head_default']['node_config']
    assert pod['metadata']['annotations']['skypilot-user'] == user


# --- GHSA-86j8: untrusted strings must not break out of their YAML scalar ---
#
# A task's resources.image_id (and, beyond the advisory, Kueue/KAI queue
# names, volume-mount paths, the workspace name, topology hints, the HA
# storage class, and label keys) is interpolated into the pod manifest, which
# is then re-parsed as YAML. A line break in such a value used to dedent out of
# its scalar and inject sibling pod-spec keys -- letting a `user` set
# serviceAccountName to the API server's own cluster-wide-RBAC identity and
# mount its token, even under remote_identity: NONE, bypassing the pod_config
# escalation guard. The fix escapes every such value with `| sky_yaml_scalar`.

# A value that, interpolated unescaped into the pod spec, dedents out of its
# scalar and gives the pod the API server's identity + its token + host PID.
_SA_CLAIM_PAYLOAD = ('x\n'
                     '        serviceAccountName: skypilot-api-sa\n'
                     '        automountServiceAccountToken: true\n'
                     '        hostPID: true\n'
                     '        containers:\n'
                     '        - name: ray-node\n'
                     '          image: x')


def _none_identity_pod(**overrides) -> Dict[str, Any]:
    """Render the pod under remote_identity: NONE, with the given overrides.

    NONE identity means the pod must get no API token
    (automountServiceAccountToken: false); an injection that flips it back on
    is the escalation these tests guard against.
    """
    variables = _build_variables('base_cpu')
    variables['k8s_automount_sa_token'] = 'false'
    variables.update(overrides)
    return yaml.safe_load(_render(
        variables))['available_node_types']['ray_head_default']['node_config']


def _assert_identity_intact(pod: Dict[str, Any]) -> None:
    spec = pod['spec']
    assert spec['serviceAccountName'] == 'skypilot-service-account'
    assert spec.get('automountServiceAccountToken') is False
    assert 'serviceAccount' not in spec
    assert spec.get('hostPID') is not True


def test_image_id_injection_cannot_claim_service_account() -> None:
    pod = _none_identity_pod(image_id=_SA_CLAIM_PAYLOAD)
    _assert_identity_intact(pod)
    # The payload stays inside the image scalar verbatim.
    assert pod['spec']['containers'][0]['image'] == _SA_CLAIM_PAYLOAD


def test_kueue_local_queue_name_injection_cannot_claim_service_account(
) -> None:
    payload = 'q\n      serviceAccountName: skypilot-api-sa'
    pod = _none_identity_pod(k8s_kueue_local_queue_name=payload)
    _assert_identity_intact(pod)
    assert pod['metadata']['labels']['kueue.x-k8s.io/queue-name'] == payload


def test_kai_queue_name_injection_cannot_claim_service_account() -> None:
    payload = 'q\n      serviceAccountName: skypilot-api-sa'
    pod = _none_identity_pod(k8s_kai_queue_name=payload)
    _assert_identity_intact(pod)


@pytest.mark.parametrize('case_name',
                         ['kai', 'kueue', 'workload_aware_scheduling'])
@pytest.mark.parametrize('name', ['null', 'off', '123'])
def test_priority_class_stays_a_string(case_name: str, name: str) -> None:
    """PriorityClass names that YAML would read as another type."""
    variables = _build_variables(case_name)
    variables['priority_class'] = name
    config = yaml.safe_load(_render(variables))
    pod = config['available_node_types']['ray_head_default']['node_config']
    if case_name == 'kueue':
        annotations = pod['metadata']['annotations']
        assert annotations['skypilot-priority-class'] == name
        return
    assert pod['spec']['priorityClassName'] == name
    if case_name == 'kai':
        assert config['provider']['kai_priority_class'] == name


def test_volume_mount_path_injection_cannot_claim_service_account() -> None:
    payload = '/mnt\n        serviceAccountName: skypilot-api-sa'
    mount = {
        'name': 'v',
        'path': payload,
        'volume_name_on_cloud': 'sky-pvc-x',
        'volume_id_on_cloud': None,
        'sub_path': None,
        'volume_type': 'k8s-pvc',
        'host_path': None,
    }
    pod = _none_identity_pod(volume_mounts=[mount])
    _assert_identity_intact(pod)
    mount_paths = [
        m['mountPath']
        for m in pod['spec']['containers'][0].get('volumeMounts', [])
    ]
    assert payload in mount_paths


def test_label_key_injection_cannot_claim_service_account() -> None:
    payload = 'evil\n        serviceAccountName: skypilot-api-sa'
    pod = _none_identity_pod(labels={payload: 'v'})
    _assert_identity_intact(pod)
    assert pod['metadata']['labels'][payload] == 'v'


# --- GHSA-86j8 L4: template-escaping lint ---------------------------------
#
# A frozen inventory of every interpolation in kubernetes-ray.yml.j2 that is
# deliberately emitted WITHOUT `| sky_yaml_scalar` / `| tojson`. Each entry was
# reviewed (2026-12-30) and is safe for one of these reasons:
#   * it is numeric, or a SkyPilot-internal constant / path / command / port.
#     Some of these sit inside a `|` block scalar (a shell script); note a block
#     scalar is NOT a containment on its own -- it ends on a dedent, so a line
#     break in a RAW value could still dedent out and land a sibling key. The
#     block-scalar entries are safe because their VALUES are trusted (internal
#     commands/scripts), not because of the block scalar;
#   * it is an identifier that cannot hold a line break -- the cluster name
#     (RFC-1123), the username (get_cleaned_username), priority_class
#     (Resources._set_priority_class), or the Kubernetes namespace / context,
#     which are rejected for control/line-break chars in
#     Kubernetes.make_deploy_resources_variables (GHSA-86j8) since both can come
#     from config;
#   * `path` (the volume permission-fix loop) is the one user-controlled
#     block-scalar value: volume mount fields are rejected for control/line-break
#     chars in write_cluster_config (volume.reject_control_chars_in_volume_mounts,
#     GHSA-86j8), so a line break never reaches this bare interpolation.
# A value that carries a RAW user string into a structural YAML position must
# instead be escaped and so must NOT be listed here. A new bare interpolation
# fails test_no_unreviewed_bare_interpolation until it is classified.
_REVIEWED_BARE_INTERPOLATIONS = frozenset({
    '"Always" if high_availability else "Never"',
    'accelerator_count',
    'cluster_name_on_cloud',
    'cmd',
    'conda_installation_commands',
    'copy_skypilot_templates_commands',
    'cpus',
    'disk_size',
    'ha_recovery_log_path',
    'initial_setup_command',
    "k8s_apt_mirrors | join(' ')",
    'k8s_automount_sa_token',
    'k8s_cluster_uid',
    'k8s_context',
    'k8s_cpu_limit',
    'k8s_docker_buildkit_image',
    'k8s_docker_dind_image',
    'k8s_efa_count',
    'k8s_ephemeral_storage',
    'k8s_ephemeral_storage_limit',
    'k8s_fuse_device_required',
    'k8s_fusermount_setup_command | indent(16)',
    'k8s_fusermount_shared_dir',
    'k8s_high_availability_deployment_run_script_dir',
    'k8s_high_availability_deployment_setup_script_path',
    'k8s_high_availability_deployment_volume_mount_name',
    'k8s_high_availability_deployment_volume_mount_path',
    'k8s_high_availability_restarting_signal_file',
    'k8s_kai_preemptibility',
    'k8s_kai_scheduler_name',
    'k8s_kueue_admission_timeout',
    'k8s_max_run_duration_seconds|string',
    'k8s_memory_limit',
    'k8s_namespace',
    'k8s_networking_mode',
    'k8s_port_mode',
    'k8s_rdma_networks',
    'k8s_rdma_nic_count',
    'k8s_rdma_nic_resource',
    'k8s_remote_identity_none | default(false)',
    'k8s_resource_key',
    'k8s_service_account_name',
    'k8s_skypilot_system_namespace',
    "k8s_together_ib_resource_key | default('nvidia.com/rdma_ib', true)",
    'key',
    'local_path',
    'memory',
    'node_id',
    'num_nodes - 1',
    'num_nodes|string',
    'path',
    'preemption_hook_timeout',
    'raise_nofile_limit_command',
    'ray_dashboard_port',
    'ray_head_start_command',
    'ray_installation_commands',
    'ray_installed_check_command',
    'ray_patches_cmd',
    'ray_port',
    'ray_worker_start_command',
    'remote_path',
    'sky_local_path',
    'sky_python_cmd',
    'sky_ray_yaml_local_path',
    'sky_ray_yaml_remote_path',
    'sky_remote_path',
    'sky_unset_pythonpath_and_set_cwd',
    'sky_wheel_hash',
    'skypilot_ray_port',
    'skypilot_wheel_installation_commands',
    'ssh_max_sessions_config',
    'ssh_private_key',
    'timeout',
    'user',
    'uv_installation_commands',
    'worker_id',
})

# User-controllable values that must always carry `| sky_yaml_scalar`.
_USER_CONTROLLED_SCALAR_EXPRS = [
    'image_id',
    'k8s_kueue_local_queue_name',
    'k8s_kai_queue_name',
    'k8s_kai_topology',
    'k8s_kai_required_topology_level',
    'k8s_kai_preferred_topology_level',
    'k8s_workload_topology_key',
    'priority_class',
    'workspace',
    'k8s_high_availability_storage_class_name',
    'label_key',
    'volume_mount.name',
    'volume_mount.path',
    'volume_mount.sub_path',
    'volume_mount.host_path',
    'volume_mount.volume_name_on_cloud',
]


def _bare_interpolations() -> set:
    """Normalized `{{ ... }}` expressions emitted without a YAML-safe filter."""
    text = TEMPLATE_PATH.read_text(encoding='utf-8')
    bare = set()
    for expr in re.findall(r'\{\{(.*?)\}\}', text, re.S):
        norm = ' '.join(expr.split())
        if 'sky_yaml_scalar' in norm or 'tojson' in norm:
            continue
        bare.add(norm)
    return bare


def test_no_unreviewed_bare_interpolation() -> None:
    """Every unescaped template interpolation must be classified (GHSA-86j8).

    This is the regression gate: a newly added `{{ ... }}` that is not escaped
    and not in the reviewed inventory fails here, forcing the author to either
    escape a user-controlled value or record why the value is trusted.
    """
    bare = _bare_interpolations()
    new = bare - _REVIEWED_BARE_INTERPOLATIONS
    assert not new, (
        f'New unescaped interpolation(s) in {TEMPLATE_NAME}: {sorted(new)}. '
        'If the value can carry a user-controlled string, add '
        '`| sky_yaml_scalar` (GHSA-86j8). If it is trusted (numeric, a block-'
        'scalar command, or a charset-validated identifier), add it to '
        '_REVIEWED_BARE_INTERPOLATIONS with the reason.')
    stale = _REVIEWED_BARE_INTERPOLATIONS - bare
    assert not stale, (
        f'_REVIEWED_BARE_INTERPOLATIONS lists expressions no longer in '
        f'{TEMPLATE_NAME}: {sorted(stale)}. Remove them so the inventory '
        'cannot rot into a rubber stamp.')


@pytest.mark.parametrize('expr', _USER_CONTROLLED_SCALAR_EXPRS)
def test_user_controlled_value_is_yaml_escaped(expr: str) -> None:
    """A user-controlled value never appears without `| sky_yaml_scalar`."""
    text = TEMPLATE_PATH.read_text(encoding='utf-8')
    bare = re.findall(r'\{\{\s*' + re.escape(expr) + r'\s*\}\}', text)
    assert not bare, (f'{expr} is interpolated without `| sky_yaml_scalar` in '
                      f'{TEMPLATE_NAME} (GHSA-86j8): {bare}')
    escaped = re.findall(
        r'\{\{\s*' + re.escape(expr) + r'\s*\|\s*sky_yaml_scalar\s*\}\}', text)
    assert escaped, (
        f'{expr} no longer appears escaped in {TEMPLATE_NAME}; update '
        '_USER_CONTROLLED_SCALAR_EXPRS if it was intentionally removed.')
