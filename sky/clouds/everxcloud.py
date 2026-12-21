"""EverXCloud."""

import typing
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

from sky import catalog
from sky import clouds
from sky import exceptions
from sky.provision.everxcloud import utils as everxcloud_utils
from sky.utils import registry
from sky.utils import resources_utils
from sky.utils import ux_utils

if typing.TYPE_CHECKING:
    from sky import resources as resources_lib
    from sky.utils import volume as volume_lib


@registry.CLOUD_REGISTRY.register
class EverXCloud(clouds.Cloud):
    """EverXCloud GPU cloud.

    Instances are unprivileged containers (user `ubuntu`, no root, no sudo)
    reached through a regional SSH relay. Each SkyPilot instance type is one
    (GPU model, GPU count) pair; the cheapest matching live offer is picked at
    launch time.
    """
    _REPR = 'EverXCloud'
    _CLOUD_UNSUPPORTED_FEATURES = {
        clouds.CloudImplementationFeatures.STOP:
            ('Stopping instances is not supported on EverXCloud yet; '
             'use `sky down` instead.'),
        clouds.CloudImplementationFeatures.AUTOSTOP:
            ('Autostop is not supported on EverXCloud.'),
        clouds.CloudImplementationFeatures.AUTODOWN:
            ('Autodown is not supported on EverXCloud: the API key is not '
             'copied to the cluster.'),
        clouds.CloudImplementationFeatures.AUTO_TERMINATE:
            ('Auto-termination is not supported on EverXCloud: the API key is '
             'not copied to the cluster.'),
        clouds.CloudImplementationFeatures.MULTI_NODE:
            ('Multi-node clusters are not supported on EverXCloud yet.'),
        clouds.CloudImplementationFeatures.SPOT_INSTANCE:
            ('Spot instances are not supported on EverXCloud yet.'),
        clouds.CloudImplementationFeatures.CLONE_DISK_FROM_CLUSTER:
            ('Disk cloning is not supported on EverXCloud.'),
        clouds.CloudImplementationFeatures.CUSTOM_DISK_TIER:
            ('Custom disk tiers are not supported on EverXCloud.'),
        clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER:
            ('Custom network tiers are not supported on EverXCloud.'),
        clouds.CloudImplementationFeatures.OPEN_PORTS:
            ('EverXCloud only exposes the SSH port (22).'),
        clouds.CloudImplementationFeatures.STORAGE_MOUNTING:
            ('Mounting object stores is not supported on EverXCloud: '
             'instances are unprivileged containers without FUSE. Use '
             '`mode: COPY`.'),
        clouds.CloudImplementationFeatures.HOST_CONTROLLERS:
            ('Hosting controllers is not supported on EverXCloud.'),
        clouds.CloudImplementationFeatures.HIGH_AVAILABILITY_CONTROLLERS:
            ('High availability controllers are not supported on EverXCloud.'),
        clouds.CloudImplementationFeatures.CUSTOM_MULTI_NETWORK:
            ('Customized multiple network interfaces are not supported on '
             'EverXCloud.'),
        clouds.CloudImplementationFeatures.LOCAL_DISK:
            ('Local disk is not supported on EverXCloud.'),
    }
    # The API limits instance names to 60 characters; SkyPilot appends
    # `-head`.
    _MAX_CLUSTER_NAME_LEN_LIMIT = (everxcloud_utils.MAX_INSTANCE_NAME_LENGTH -
                                   len('-head'))
    _regions: List[clouds.Region] = []

    PROVISIONER_VERSION = clouds.ProvisionerVersion.SKYPILOT
    STATUS_VERSION = clouds.StatusVersion.SKYPILOT
    OPEN_PORTS_VERSION = clouds.OpenPortsVersion.LAUNCH_ONLY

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
    def regions_with_offering(
        cls,
        instance_type: str,
        accelerators: Optional[Dict[str, int]],
        use_spot: bool,
        region: Optional[str],
        zone: Optional[str],
        resources: Optional['resources_lib.Resources'] = None,
    ) -> List[clouds.Region]:
        assert zone is None, 'EverXCloud does not support zones.'
        del accelerators, zone, resources  # unused
        regions = catalog.get_region_zones_for_instance_type(
            instance_type, use_spot, 'everxcloud')
        if region is not None:
            regions = [r for r in regions if r.name == region]
        return regions

    @classmethod
    def get_vcpus_mem_from_instance_type(
        cls,
        instance_type: str,
    ) -> Tuple[Optional[float], Optional[float]]:
        return catalog.get_vcpus_mem_from_instance_type(instance_type,
                                                        clouds='everxcloud')

    @classmethod
    def zones_provision_loop(
        cls,
        *,
        region: str,
        num_nodes: int,
        instance_type: str,
        accelerators: Optional[Dict[str, int]] = None,
        use_spot: bool = False,
    ) -> Iterator[None]:
        del num_nodes  # unused
        regions = cls.regions_with_offering(instance_type,
                                            accelerators,
                                            use_spot,
                                            region=region,
                                            zone=None)
        for r in regions:
            assert r.zones is None, r
            yield r.zones

    def instance_type_to_hourly_cost(self,
                                     instance_type: str,
                                     use_spot: bool,
                                     region: Optional[str] = None,
                                     zone: Optional[str] = None) -> float:
        return catalog.get_hourly_cost(instance_type,
                                       use_spot=use_spot,
                                       region=region,
                                       zone=zone,
                                       clouds='everxcloud')

    def accelerators_to_hourly_cost(self,
                                    accelerators: Dict[str, int],
                                    use_spot: bool,
                                    region: Optional[str] = None,
                                    zone: Optional[str] = None) -> float:
        del accelerators, use_spot, region, zone  # unused
        return 0.0  # The accelerators are included in the instance price.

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
            max_hourly_cost: Optional[float] = None) -> Optional[str]:
        return catalog.get_default_instance_type(
            cpus=cpus,
            memory=memory,
            disk_tier=disk_tier,
            local_disk=local_disk,
            region=region,
            zone=zone,
            use_spot=use_spot,
            max_hourly_cost=max_hourly_cost,
            clouds='everxcloud')

    @classmethod
    def get_accelerators_from_instance_type(
            cls, instance_type: str) -> Optional[Dict[str, Union[int, float]]]:
        return catalog.get_accelerators_from_instance_type(instance_type,
                                                           clouds='everxcloud')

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
        del zones, dryrun, cluster_name, num_nodes, volume_mounts  # unused

        resources = resources.assert_launchable()
        acc_dict = self.get_accelerators_from_instance_type(
            resources.instance_type)
        custom_resources = resources_utils.make_ray_custom_resources_str(
            acc_dict)

        # `image_id` is either an EverXCloud template id (e.g. `pytorch`) or
        # `docker:<image>` for a custom image. None selects `ubuntu-cuda`.
        image_id: Optional[str] = None
        docker_image = resources.extract_docker_image()
        if docker_image is not None:
            image_id = f'docker:{docker_image}'
        elif resources.image_id is not None:
            image_id = resources.image_id.get(resources.region,
                                              resources.image_id.get(None))

        # Offers form a live marketplace, so the catalog price used by the
        # optimizer can be stale. The provisioner enforces the user's hourly
        # budget and explicit disk size against the live offer.
        max_hourly_cost_micro = None
        if resources.max_hourly_cost is not None:
            # Round instead of truncating: float error would otherwise put
            # the inclusive limit one microdollar below an exact price
            # (2.01 * 1e6 == 2009999.9999999998).
            max_hourly_cost_micro = round(resources.max_hourly_cost *
                                          1_000_000)
        min_disk_gb = (resources.disk_size
                       if resources.disk_size_specified else None)

        return {
            'instance_type': resources.instance_type,
            'custom_resources': custom_resources,
            'region': region.name,
            'image_id': image_id,
            'max_hourly_cost_micro': max_hourly_cost_micro,
            'min_disk_gb': min_disk_gb,
            'sudo_shim_install_command': everxcloud_utils.SUDO_SHIM_INSTALL_CMD,
        }

    def _get_feasible_launchable_resources(
        self, resources: 'resources_lib.Resources'
    ) -> 'resources_utils.FeasibleResources':
        if resources.instance_type is not None:
            assert resources.is_launchable(), resources
            resources = resources.copy(accelerators=None)
            return resources_utils.FeasibleResources([resources], [], None)

        def _make(instance_list):
            return [
                resources.copy(cloud=EverXCloud(),
                               instance_type=instance_type,
                               accelerators=None,
                               cpus=None,
                               memory=None) for instance_type in instance_list
            ]

        accelerators = resources.accelerators
        if accelerators is None:
            default_instance_type = EverXCloud.get_default_instance_type(
                cpus=resources.cpus,
                memory=resources.memory,
                disk_tier=resources.disk_tier,
                local_disk=resources.local_disk,
                region=resources.region,
                zone=resources.zone,
                use_spot=resources.use_spot,
                max_hourly_cost=resources.max_hourly_cost)
            if default_instance_type is None:
                return resources_utils.FeasibleResources([], [], None)
            return resources_utils.FeasibleResources(
                _make([default_instance_type]), [], None)

        assert len(accelerators) == 1, resources
        acc, acc_count = list(accelerators.items())[0]
        (instance_list,
         fuzzy_candidate_list) = catalog.get_instance_type_for_accelerator(
             acc,
             acc_count,
             use_spot=resources.use_spot,
             cpus=resources.cpus,
             memory=resources.memory,
             local_disk=resources.local_disk,
             region=resources.region,
             zone=resources.zone,
             max_hourly_cost=resources.max_hourly_cost,
             clouds='everxcloud')
        if instance_list is None:
            return resources_utils.FeasibleResources([], fuzzy_candidate_list,
                                                     None)
        return resources_utils.FeasibleResources(_make(instance_list),
                                                 fuzzy_candidate_list, None)

    @classmethod
    def _check_compute_credentials(
            cls) -> Tuple[bool, Optional[Union[str, Dict[str, str]]]]:
        """Checks that an API key exists and is accepted by EverXCloud."""
        api_key = everxcloud_utils.read_api_key()
        if not api_key:
            return False, (
                'EverXCloud API key not found.\n'
                '    Create an API key in the EverXCloud portal, then run:\n'
                '        $ mkdir -p -m 700 ~/.everxcloud\n'
                '        $ (umask 077; echo <your_api_key> > '
                '~/.everxcloud/api_key)\n'
                '    or set the EVERXCLOUD_API_KEY environment variable.\n'
                '    For more information, see https://docs.skypilot.co/en/latest/getting-started/installation.html#everxcloud'  # pylint: disable=line-too-long
            )
        try:
            everxcloud_utils.EverXCloudClient(api_key).verify_credentials()
        except everxcloud_utils.EverXCloudError as e:
            return False, f'EverXCloud rejected the API key: {e}'
        return True, None

    def get_credential_file_mounts(self) -> Dict[str, str]:
        # The API key is deliberately not copied to the cluster.
        return {}

    @classmethod
    def get_user_identities(cls) -> Optional[List[List[str]]]:
        """Returns the EverXCloud organization id behind the API key.

        The organization id is not secret and is stable across key rotation,
        so the cluster owner check detects a switch to another account
        instead of treating the empty instance list as a termination.
        """
        api_key = everxcloud_utils.read_api_key()
        if not api_key:
            return None
        try:
            organization_id = everxcloud_utils.EverXCloudClient(
                api_key).get_organization_id()
        except everxcloud_utils.EverXCloudError as e:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.CloudUserIdentityError(
                    f'Failed to get the EverXCloud organization: {e}') from None
        if not organization_id:
            return None
        return [[organization_id]]

    def instance_type_exists(self, instance_type: str) -> bool:
        return catalog.instance_type_exists(instance_type, 'everxcloud')

    def validate_region_zone(self, region: Optional[str], zone: Optional[str]):
        return catalog.validate_region_zone(region, zone, clouds='everxcloud')

    @classmethod
    def get_image_size(cls, image_id: str, region: Optional[str]) -> float:
        # Not known without pulling the image; 0.0 allows all images.
        return 0.0
