"""NVIDIA Run:ai.

A region is a Run:ai project and a zone is one of its node pools. Each node is
a workspace workload created through the Run:ai REST API.
"""
import os
import shlex
import sys
import typing
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

import requests

from sky import clouds
from sky.provision.runai import utils as runai_utils
from sky.provision.slurm import utils as slurm_utils
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import registry
from sky.utils import resources_utils

if typing.TYPE_CHECKING:
    from sky import resources as resources_lib
    from sky.utils import volume as volume_lib

_DEFAULT_IMAGE = 'ubuntu:22.04'
_DEFAULT_CPUS = 2
_DEFAULT_CPUS_PER_GPU = 4
_DEFAULT_MEMORY_CPU_RATIO = 4
_API_ERRORS = (OSError, requests.RequestException, runai_utils.RunaiError)


@registry.CLOUD_REGISTRY.register
class RunAI(clouds.Cloud):
    """NVIDIA Run:ai."""
    _REPR = 'RunAI'
    _CLOUD_UNSUPPORTED_FEATURES = {
        clouds.CloudImplementationFeatures.AUTODOWN:
            ('Run:ai credentials stay on the API server. Use sky down '
             'from the client instead of a workspace timer.'),
        clouds.CloudImplementationFeatures.AUTOSTOP:
            ('Run:ai workspaces cannot stop themselves.'),
        clouds.CloudImplementationFeatures.STOP:
            ('A stopped Run:ai workload loses its container state.'),
        clouds.CloudImplementationFeatures.IMAGE_ID:
            ('Only docker images are supported: use '
             '`image_id: docker:<image>`.'),
        clouds.CloudImplementationFeatures.CLONE_DISK_FROM_CLUSTER:
            ('Cloning disks is not supported on Run:ai.'),
        clouds.CloudImplementationFeatures.CUSTOM_DISK_TIER:
            ('Custom disk tiers are not supported on Run:ai.'),
        clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER:
            ('Custom network tiers are not supported on Run:ai.'),
        clouds.CloudImplementationFeatures.OPEN_PORTS:
            ('Opening ports is not supported yet on Run:ai.'),
        clouds.CloudImplementationFeatures.STORAGE_MOUNTING:
            ('Mounting object stores is not supported on Run:ai. Use '
             '`mode: COPY` instead.'),
        clouds.CloudImplementationFeatures.HOST_CONTROLLERS:
            ('Hosting controllers is not supported yet on Run:ai.'),
        clouds.CloudImplementationFeatures.HIGH_AVAILABILITY_CONTROLLERS:
            ('High availability controllers are not supported on Run:ai.'),
        clouds.CloudImplementationFeatures.CUSTOM_MULTI_NETWORK:
            ('Multiple network interfaces are not supported on Run:ai.'),
        clouds.CloudImplementationFeatures.LOCAL_DISK:
            ('Local disks are not supported on Run:ai.'),
    }
    # The workload name adds a suffix such as `-worker-12`, and Run:ai puts
    # the project and workload name in one DNS label of the connect URL.
    _MAX_CLUSTER_NAME_LEN_LIMIT = 35

    PROVISIONER_VERSION = clouds.ProvisionerVersion.SKYPILOT
    STATUS_VERSION = clouds.StatusVersion.SKYPILOT

    @classmethod
    def _unsupported_features_for_resources(
        cls,
        resources: 'resources_lib.Resources',
        region: Optional[str] = None,
    ) -> Dict[clouds.CloudImplementationFeatures, str]:
        del resources, region  # unused
        return cls._CLOUD_UNSUPPORTED_FEATURES

    @classmethod
    def _max_cluster_name_length(cls) -> Optional[int]:
        return cls._MAX_CLUSTER_NAME_LEN_LIMIT

    @classmethod
    @annotations.lru_cache(scope='request', maxsize=1)
    def _node_pools(cls) -> Dict[str, List[str]]:
        """Returns the node pools of each project the credentials can see."""
        return {
            project['name']: [
                r['nodePool']['name']
                for r in project.get('resources') or []
                if r.get('nodePool')
            ] for project in runai_utils.list_projects()
        }

    @classmethod
    def regions_with_offering(
        cls,
        instance_type: str,
        accelerators: Optional[Dict[str, int]],
        use_spot: bool,
        region: Optional[str],
        zone: Optional[str],
        resources: Optional['resources_lib.Resources'] = None,
    ) -> List[clouds.Region]:
        del instance_type, accelerators, use_spot, resources  # unused
        try:
            projects = cls._node_pools()
        except _API_ERRORS:
            # Unreachable or unconfigured: offer nothing rather than fail the
            # optimizer for every other cloud.
            return []
        return [
            clouds.Region(project)
            for project, node_pools in projects.items()
            if region in (None,
                          project) and (zone is None or zone in node_pools)
        ]

    @classmethod
    def zones_provision_loop(
        cls,
        *,
        region: str,
        num_nodes: int,
        instance_type: str,
        accelerators: Optional[Dict[str, int]] = None,
        use_spot: bool = False,
    ) -> Iterator[Optional[List[clouds.Zone]]]:
        del region, num_nodes, instance_type, accelerators, use_spot  # unused
        # Without a requested node pool, Run:ai picks one from the project's
        # own priority order.
        yield None

    @classmethod
    def get_vcpus_mem_from_instance_type(
        cls,
        instance_type: str,
    ) -> Tuple[Optional[float], Optional[float]]:
        inst = slurm_utils.SlurmInstanceType.from_instance_type(instance_type)
        return inst.cpus, inst.memory

    @classmethod
    def get_accelerators_from_instance_type(
            cls, instance_type: str) -> Optional[Dict[str, Union[int, float]]]:
        inst = slurm_utils.SlurmInstanceType.from_instance_type(instance_type)
        if not inst.accelerator_count:
            return None
        assert inst.accelerator_type is not None, instance_type
        return {inst.accelerator_type: inst.accelerator_count}

    def instance_type_to_hourly_cost(self,
                                     instance_type: str,
                                     use_spot: bool,
                                     region: Optional[str] = None,
                                     zone: Optional[str] = None) -> float:
        return 0.0

    def accelerators_to_hourly_cost(self,
                                    accelerators: Dict[str, int],
                                    use_spot: bool,
                                    region: Optional[str] = None,
                                    zone: Optional[str] = None) -> float:
        return 0.0

    def get_egress_cost(self, num_gigabytes: float) -> float:
        return 0.0

    @classmethod
    def get_default_instance_type(
        cls,
        cpus: Optional[str] = None,
        memory: Optional[str] = None,
        disk_tier: Optional[resources_utils.DiskTier] = None,
        local_disk: Optional[str] = None,
        region: Optional[str] = None,
        zone: Optional[str] = None,
        use_spot: bool = False,
        max_hourly_cost: Optional[float] = None,
    ) -> Optional[str]:
        del disk_tier, local_disk, region, zone, use_spot, max_hourly_cost
        num_cpus = float(cpus.strip('+')) if cpus else _DEFAULT_CPUS
        mem = num_cpus * _DEFAULT_MEMORY_CPU_RATIO
        if memory:
            mem = float(memory.strip('+x'))
            if memory.endswith('x'):
                mem *= num_cpus
        return slurm_utils.SlurmInstanceType(num_cpus, mem).name

    @classmethod
    def get_zone_shell_cmd(cls) -> Optional[str]:
        return None

    def make_deploy_resources_variables(
        self,
        resources: 'resources_lib.Resources',
        cluster_name: resources_utils.ClusterName,
        region: 'clouds.Region',
        zones: Optional[List['clouds.Zone']],
        num_nodes: int,
        dryrun: bool = False,
        volume_mounts: Optional[List['volume_lib.VolumeMount']] = None,
    ) -> Dict[str, Any]:
        del cluster_name, zones, num_nodes, dryrun, volume_mounts  # unused
        resources = resources.assert_launchable()
        acc_dict = self.get_accelerators_from_instance_type(
            resources.instance_type)
        return {
            'instance_type': resources.instance_type,
            'custom_resources':
                resources_utils.make_ray_custom_resources_str(acc_dict),
            'region': region.name,
            'node_pool': resources.zone,
            'image_id': resources.extract_docker_image() or _DEFAULT_IMAGE,
            'use_spot': resources.use_spot,
            # ssh replaces %h with the workload name.
            'runai_ssh_proxy_command': shlex.join([
                sys.executable,
                os.path.abspath(runai_utils.__file__), region.name
            ]) + ' %h',
        }

    def _get_feasible_launchable_resources(
        self, resources: 'resources_lib.Resources'
    ) -> 'resources_utils.FeasibleResources':
        if resources.instance_type is not None:
            assert resources.is_launchable(), resources
            return resources_utils.FeasibleResources(
                [resources.copy(accelerators=None)], [], None)

        cpus = resources.cpus
        if resources.accelerators is not None:
            assert len(resources.accelerators) == 1, resources
            acc_type, acc_count = list(resources.accelerators.items())[0]
            if resources.cloud is None:
                # Run:ai requests GPUs by count only; the model comes from the
                # node pool, so it must not win a GPU request by default.
                return resources_utils.FeasibleResources(
                    [], [], 'Run:ai does not check GPU models; set '
                    '`infra: runai` to use it.')
            if cpus is None:
                cpus = str(_DEFAULT_CPUS_PER_GPU * acc_count)
        instance_type = self.get_default_instance_type(cpus=cpus,
                                                       memory=resources.memory)
        assert instance_type is not None
        if resources.accelerators is not None:
            inst = slurm_utils.SlurmInstanceType.from_instance_type(
                instance_type)
            instance_type = slurm_utils.SlurmInstanceType.from_resources(
                inst.cpus, inst.memory, acc_count, acc_type).name
        return resources_utils.FeasibleResources([
            resources.copy(
                cloud=RunAI(), instance_type=instance_type, accelerators=None)
        ], [], None)

    @classmethod
    def _check_compute_credentials(
            cls) -> Tuple[bool, Optional[Union[str, Dict[str, str]]]]:
        hint = (f'Create {runai_utils.CONFIG_PATH} with `base_url`, '
                '`client_id` and `client_secret` of a Run:ai application.')
        if not os.path.exists(os.path.expanduser(runai_utils.CONFIG_PATH)):
            return False, f'{runai_utils.CONFIG_PATH} does not exist. {hint}'
        try:
            projects = runai_utils.list_projects()
        except Exception as e:  # pylint: disable=broad-except
            return False, (f'{common_utils.format_exception(e)}\n    {hint}')
        if not projects:
            return False, 'The Run:ai application has no access to a project.'
        return True, None

    def get_credential_file_mounts(self) -> Dict[str, str]:
        # The API server owns the application credential. Training nodes
        # must never inherit access to unrelated projects.
        return {}

    @classmethod
    def get_user_identities(cls) -> Optional[List[List[str]]]:
        return None

    def instance_type_exists(self, instance_type: str) -> bool:
        return slurm_utils.SlurmInstanceType.is_valid_instance_type(
            instance_type)

    def validate_region_zone(self, region: Optional[str], zone: Optional[str]):
        try:
            node_pools = self._node_pools()
        except _API_ERRORS as e:
            raise ValueError(f'Failed to list Run:ai projects: {e}') from e
        if region is not None and region not in node_pools:
            raise ValueError(f'Run:ai project {region!r} not found. '
                             f'Available projects: {list(node_pools)}')
        if zone is not None:
            if region is None:
                raise ValueError('A Run:ai node pool (zone) needs a project '
                                 '(region).')
            if zone not in node_pools[region]:
                raise ValueError(
                    f'Node pool {zone!r} not found in Run:ai project '
                    f'{region!r}. Available node pools: {node_pools[region]}')
        return region, zone

    @classmethod
    def get_image_size(cls, image_id: str, region: Optional[str]) -> float:
        return 0.0
