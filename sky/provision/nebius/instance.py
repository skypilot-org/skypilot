"""Nebius instance provisioning."""
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from sky import exceptions
from sky import sky_logging
from sky.provision import common
from sky.provision.nebius import constants as nebius_constants
from sky.provision.nebius import utils
from sky.utils import common_utils
from sky.utils import resources_utils
from sky.utils import status_lib
from sky.utils import subprocess_utils
from sky.utils import ux_utils

PENDING_STATUS = ['STARTING', 'DELETING', 'STOPPING']

# Polls (utils.POLL_INTERVAL seconds apart) to wait for a cluster's pending
# instances without any of them leaving the pending states. The count resets
# whenever one does, so a large cluster whose nodes come up one by one is not
# cut off while it is still making progress.
MAX_RETRIES_TO_LAUNCH = 120

# Poll attempts (utils.POLL_INTERVAL seconds apart) to wait for a cluster's
# instances to disappear from the provider after DeleteInstance is issued,
# before deleting the cluster's security group. 60 * 5s = 5 minutes, which
# covers typical Nebius instance reap times.
_TERMINATION_POLL_ATTEMPTS = 60
# Attempts to list instances in cleanup_ports before giving up.
_CLEANUP_LIST_ATTEMPTS = 3

logger = sky_logging.init_logger(__name__)


def _filter_instances(region: str,
                      cluster_name_on_cloud: str,
                      status_filters: Optional[List[str]],
                      head_only: bool = False,
                      project_id: Optional[str] = None) -> Dict[str, Any]:
    if project_id is None:
        project_id = utils.get_project_by_region(region)
    instances = utils.list_instances(project_id)
    filtered_instances = {}
    for instance_id, instance in instances.items():
        if (status_filters is not None and
                instance['status'] not in status_filters):
            continue

        if instance['name'] and instance['name'].startswith(
                f'{cluster_name_on_cloud}-'):
            if head_only and instance['name'].endswith('-worker'):
                continue
            else:
                filtered_instances[instance_id] = instance
    return filtered_instances


def _get_head_instance_id(instances: Dict[str, Any]) -> Optional[str]:
    head_instance_id = None
    for inst_id, inst in instances.items():
        if inst['name'].endswith('-head'):
            head_instance_id = inst_id
            break
    return head_instance_id


def _wait_until_no_pending(region: str, cluster_name_on_cloud: str,
                           project_id: str) -> None:
    """Waits until none of the cluster's instances is in a pending state.

    Times out after MAX_RETRIES_TO_LAUNCH polls in a row in which no pending
    instance left the pending states, not after a fixed total.
    """
    retry_count = 0
    prev_pending: Set[str] = set()
    while retry_count < MAX_RETRIES_TO_LAUNCH:
        instances = _filter_instances(region,
                                      cluster_name_on_cloud,
                                      PENDING_STATUS,
                                      project_id=project_id)
        if not instances:
            return
        pending = set(instances)
        if prev_pending - pending:
            retry_count = 0
        prev_pending = pending
        logger.info(f'Waiting for {len(instances)} instances to leave '
                    f'{"/".join(PENDING_STATUS)} '
                    f'(Attempt {retry_count + 1}/{MAX_RETRIES_TO_LAUNCH} '
                    'since one last did).')
        time.sleep(utils.POLL_INTERVAL)
        retry_count += 1

    raise TimeoutError(
        f'No instance left {"/".join(PENDING_STATUS)} for '
        f'{MAX_RETRIES_TO_LAUNCH * utils.POLL_INTERVAL} seconds; '
        f'still waiting on {len(prev_pending)} instances.')


def run_instances(region: str, cluster_name: str, cluster_name_on_cloud: str,
                  config: common.ProvisionConfig) -> common.ProvisionRecord:
    """Runs instances for the given cluster."""
    del cluster_name  # unused
    project_id = config.provider_config.get('project_id')
    if project_id is None:
        project_id = utils.get_project_by_region(region)
    _wait_until_no_pending(region, cluster_name_on_cloud, project_id=project_id)
    running_instances = _filter_instances(region,
                                          cluster_name_on_cloud, ['RUNNING'],
                                          project_id=project_id)
    head_instance_id = _get_head_instance_id(running_instances)
    to_start_count = config.count - len(running_instances)
    if to_start_count < 0:
        raise RuntimeError(
            f'Cluster {cluster_name_on_cloud} already has '
            f'{len(running_instances)} nodes, but {config.count} are required.')
    if to_start_count == 0:
        if head_instance_id is None:
            raise RuntimeError(
                f'Cluster {cluster_name_on_cloud} has no head node.')
        logger.info(f'Cluster {cluster_name_on_cloud} already has '
                    f'{len(running_instances)} nodes, no need to start more.')
        return common.ProvisionRecord(provider_name='nebius',
                                      cluster_name=cluster_name_on_cloud,
                                      region=region,
                                      zone=None,
                                      head_instance_id=head_instance_id,
                                      resumed_instance_ids=[],
                                      created_instance_ids=[])

    created_instance_ids = []
    resumed_instance_ids = []
    stopped_instances = _filter_instances(region,
                                          cluster_name_on_cloud, ['STOPPED'],
                                          project_id=project_id)
    if config.resume_stopped_nodes and len(stopped_instances) > to_start_count:

        raise RuntimeError(
            'The number of running/stopped/stopping instances combined '
            f'({len(stopped_instances) + len(running_instances)}) in '
            f'cluster "{cluster_name_on_cloud}" is greater than the '
            f'number requested by the user ({config.count}). '
            'This is likely a resource leak. '
            'Use "sky down" to terminate the cluster.')

    platform, preset = config.node_config['InstanceType'].split('_')
    pricing_rule = config.node_config.get('spot_pricing', 'price_taker')
    if (to_start_count > len(stopped_instances) and
            config.node_config['use_spot'] and pricing_rule == 'skip'):
        raise exceptions.ResourcesUnavailableError(
            f'Nebius spot pricing is set to skip for {platform} in {region}.')

    for stopped_instance_id, _ in stopped_instances.items():
        if to_start_count > 0:
            try:
                utils.start(stopped_instance_id, region)
                resumed_instance_ids.append(stopped_instance_id)
                to_start_count -= 1
                if stopped_instances[stopped_instance_id]['name'].endswith(
                        '-head'):
                    head_instance_id = stopped_instance_id
            except Exception as e:  # pylint: disable=broad-except
                logger.warning(f'Start instance error: {e}')
                raise
            time.sleep(utils.POLL_INTERVAL)  # to avoid fake STOPPED status
            logger.info(f'Started instance {stopped_instance_id}.')

    # Launch new VMs in parallel. Each utils.launch issues an independent
    # CreateInstance gRPC and then polls until the instance reaches STARTING;
    # those calls don't share state, so a thread pool gives us ~N× speedup
    # for multi-node clusters. Mirrors Azure (sky/provision/azure/instance.py)
    # and Kubernetes (sky/provision/kubernetes/instance.py).
    new_head_idx = 0 if head_instance_id is None else None

    def _launch_one(idx: int) -> str:
        node_type = 'head' if idx == new_head_idx else 'worker'
        return utils.launch(
            cluster_name_on_cloud=cluster_name_on_cloud,
            node_type=node_type,
            platform=platform,
            preset=preset,
            region=region,
            image_id_or_family=config.node_config['ImageId'],
            disk_size=config.node_config['DiskSize'],
            user_data=config.node_config['UserData'],
            use_spot=config.node_config['use_spot'],
            spot_pricing_policy_id=(None if pricing_rule == 'price_taker' else
                                    pricing_rule),
            associate_public_ip_address=(
                not config.provider_config['use_internal_ips']),
            disk_tier=config.node_config['disk_tier'],
            disk_encrypted=config.node_config.get('disk_encrypted', False),
            use_static_ip_address=config.provider_config.get(
                'use_static_ip_address', False),
            filesystems=config.node_config.get('filesystems', []),
            network_tier=config.node_config.get('network_tier'),
            security_group_ids=config.node_config.get('SecurityGroupIds'))

    # When we're creating a brand-new head, launch it synchronously first.
    # utils.launch calls get_or_create_gpu_cluster for InfiniBand presets —
    # that get-then-create has a TOCTOU window, so parallel launches racing
    # to create the same GPU cluster would have all but one fail with
    # "already exists". Workers in a scale-up don't race because the GPU
    # cluster already exists from the original head launch.
    try:
        if new_head_idx is not None and to_start_count > 0:
            new_instance_ids = [_launch_one(0)]
            new_instance_ids.extend(
                subprocess_utils.run_in_parallel(_launch_one,
                                                 list(range(1,
                                                            to_start_count))))
        else:
            new_instance_ids = subprocess_utils.run_in_parallel(
                _launch_one, list(range(to_start_count)))
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'run_instances error: {e}')
        raise
    for instance_id in new_instance_ids:
        logger.info(f'Launched instance {instance_id}.')
    created_instance_ids.extend(new_instance_ids)
    if head_instance_id is None and new_instance_ids:
        head_instance_id = new_instance_ids[0]
    assert head_instance_id is not None, 'head_instance_id should not be None'
    return common.ProvisionRecord(provider_name='nebius',
                                  cluster_name=cluster_name_on_cloud,
                                  region=region,
                                  zone=None,
                                  head_instance_id=head_instance_id,
                                  resumed_instance_ids=resumed_instance_ids,
                                  created_instance_ids=created_instance_ids)


def wait_instances(region: str, cluster_name_on_cloud: str,
                   state: Optional[status_lib.ClusterStatus]) -> None:
    project_id = utils.get_project_by_region(region)
    _wait_until_no_pending(region, cluster_name_on_cloud, project_id=project_id)
    if state is not None:
        if state == status_lib.ClusterStatus.UP:
            stopped_instances = _filter_instances(region,
                                                  cluster_name_on_cloud,
                                                  ['STOPPED'],
                                                  project_id=project_id)
            if stopped_instances:
                raise RuntimeError(
                    f'Cluster {cluster_name_on_cloud} is in UP state, but '
                    f'{len(stopped_instances)} instances are stopped.')
        if state == status_lib.ClusterStatus.STOPPED:
            running_instances = _filter_instances(region,
                                                  cluster_name_on_cloud,
                                                  ['RUNNING'],
                                                  project_id=project_id)

            if running_instances:
                raise RuntimeError(
                    f'Cluster {cluster_name_on_cloud} is in STOPPED state, but '
                    f'{len(running_instances)} instances are running.')


def stop_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    assert provider_config is not None
    exist_instances = _filter_instances(
        provider_config['region'],
        cluster_name_on_cloud, ['RUNNING'],
        project_id=provider_config.get('project_id'))
    for instance_id, instance in exist_instances.items():
        if worker_only and instance['name'].endswith('-head'):
            continue
        utils.stop(instance_id)


def _wait_for_instances_terminated(region: str,
                                   cluster_name_on_cloud: str,
                                   project_id: str,
                                   worker_only: bool = False) -> bool:
    """Waits until the cluster has no instances left at the provider.

    Nebius instance deletion is async: `utils.remove` returns once the
    DeleteInstance request is accepted, not when the instance (and its
    NIC's security group attachment) is actually gone. Returns True once
    the cluster's instance list is empty (ignoring the head node when
    `worker_only`); False on timeout.
    """
    for attempt in range(_TERMINATION_POLL_ATTEMPTS):
        instances = _filter_instances(region,
                                      cluster_name_on_cloud,
                                      status_filters=None,
                                      project_id=project_id)
        if worker_only:
            instances = {
                inst_id: inst
                for inst_id, inst in instances.items()
                if not inst['name'].endswith('-head')
            }
        if not instances:
            return True
        logger.debug(f'Waiting for {len(instances)} instance(s) of '
                     f'{cluster_name_on_cloud} to finish terminating '
                     f'(attempt {attempt + 1}/{_TERMINATION_POLL_ATTEMPTS}).')
        time.sleep(utils.POLL_INTERVAL)
    logger.warning(f'Instances of {cluster_name_on_cloud} still present after '
                   f'{_TERMINATION_POLL_ATTEMPTS * utils.POLL_INTERVAL}s.')
    return False


def _cleanup_security_group(cluster_name_on_cloud: str,
                            provider_config: Dict[str, Any],
                            project_id: str,
                            wait_for_instances: bool = True) -> None:
    """Best-effort deletion of the cluster's SkyPilot-managed SG.

    Skips deletion when the user supplied a BYO SG (ManagedBySkyPilot=
    False). Mirrors the `ManagedBySkyPilot` guard in
    `sky.provision.aws.instance.cleanup_ports`. The flag flows through the
    rendered Ray YAML's `provider.security_group` block from
    `make_deploy_resources_variables`.

    Never raises: this can run from a `finally` while an instance
    termination error is propagating, and an orphaned SG is preferable to
    masking that error (or failing an otherwise-clean teardown).
    """
    sg_block = provider_config.get('security_group') or {}
    managed = bool(sg_block.get('ManagedBySkyPilot', True))
    if not managed:
        return
    sg_name = sg_block.get(
        'GroupName',
        nebius_constants.SECURITY_GROUP_TEMPLATE.format(cluster_name_on_cloud))
    try:
        sg_id = utils.get_security_group_by_name(project_id, sg_name)
        if sg_id is None:
            return
        if wait_for_instances:
            # Nebius will not delete an SG that is still referenced by an
            # instance NIC, and instance deletion is async. Wait for the
            # cluster's instances to be fully reaped before deleting the
            # SG, mirroring the wait_until_terminated loop in
            # `sky.provision.aws.instance.cleanup_ports` (Case 4). Without
            # this, the SG delete's bounded retry often expires while VMs
            # still hold the SG, leaking one SG per cluster until the
            # per-network SG quota is exhausted. On timeout, still attempt
            # the SG delete: its internal retry may catch a late detach.
            _wait_for_instances_terminated(provider_config['region'],
                                           cluster_name_on_cloud, project_id)
        utils.delete_security_group(sg_id)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(
            f'Failed to clean up security group {sg_name!r} for cluster '
            f'{cluster_name_on_cloud!r}: '
            f'{common_utils.format_exception(e, use_bracket=False)}')


def terminate_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    """See sky/provision/__init__.py"""

    assert provider_config is not None
    project_id = provider_config.get('project_id')
    if project_id is None:
        project_id = utils.get_project_by_region(provider_config['region'])
    instances = _filter_instances(provider_config['region'],
                                  cluster_name_on_cloud,
                                  status_filters=None,
                                  project_id=project_id)
    terminated_ok = False
    try:
        # Send a delete request to every instance before reporting failures,
        # so one instance that fails to delete (e.g. a stuck worker) cannot
        # keep the others, in particular the head, from being deleted.
        failures: List[str] = []
        for inst_id, inst in instances.items():
            logger.debug(f'Terminating instance {inst_id}: {inst}')
            if worker_only and inst['name'].endswith('-head'):
                continue
            try:
                utils.remove(inst_id)
            except Exception as e:  # pylint: disable=broad-except
                failures.append(
                    f'{inst_id}: '
                    f'{common_utils.format_exception(e, use_bracket=False)}')
        if failures:
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError('Failed to terminate instance(s) '
                                   f'{"; ".join(failures)}')
        if worker_only:
            # Wait for the workers to be gone before returning. A resize
            # scale-down re-provisions right after this call; while the
            # deleted workers are still listed as RUNNING, `run_instances`
            # counts them against the requested node count and fails, and
            # the failure cleanup then tries to stop VMs that are already
            # being deleted. Raise on timeout so the caller does not proceed
            # while termination is unconfirmed.
            if not _wait_for_instances_terminated(provider_config['region'],
                                                  cluster_name_on_cloud,
                                                  project_id,
                                                  worker_only=True):
                with ux_utils.print_exception_no_traceback():
                    raise RuntimeError(
                        f'Timed out waiting for the worker instances of '
                        f'{cluster_name_on_cloud} to terminate.')
        else:
            # Wait for all instances to be gone before deleting the GPU
            # cluster. Instance deletion is async, and Nebius refuses to
            # delete a GPU cluster while instances are still attached;
            # delete_cluster logs that refusal only at debug level, so
            # deleting right away silently leaks the cluster (and its
            # fabric is then reused unchecked by later launches). Raise on
            # timeout, as the worker_only path does, so the caller does
            # not treat the teardown as complete while the GPU cluster
            # may still exist.
            try:
                instances_terminated = _wait_for_instances_terminated(
                    provider_config['region'], cluster_name_on_cloud,
                    project_id)
            except Exception as e:  # pylint: disable=broad-except
                # The wait could not confirm termination (e.g. the
                # instance-listing RPC failed). Fall through to the
                # delete attempt anyway, as the code did before this
                # wait existed: skipping it can orphan a GPU cluster
                # whose instances are already gone (a later status
                # refresh may drop the cluster record, leaving no
                # teardown path for the GPU cluster). The attempt is
                # safe to make unconfirmed because delete_cluster now
                # raises when Nebius rejects the delete (instances
                # still attached), so this path cannot silently report
                # success with the GPU cluster left behind either.
                logger.warning(
                    f'Could not confirm that the instances of '
                    f'{cluster_name_on_cloud} terminated: '
                    f'{common_utils.format_exception(e, use_bracket=False)} '
                    f'Attempting to delete the GPU cluster anyway.')
                instances_terminated = True
            if not instances_terminated:
                with ux_utils.print_exception_no_traceback():
                    raise RuntimeError(
                        f'Timed out waiting for the instances of '
                        f'{cluster_name_on_cloud} to terminate.')
            utils.delete_cluster(cluster_name_on_cloud,
                                 provider_config['region'],
                                 project_id=project_id)
        terminated_ok = True
    finally:
        # Delete the cluster's SkyPilot-managed security group. Only when
        # fully tearing down (worker_only=False): partial scale-downs leave
        # the SG in place since the head still uses it. Runs in a `finally`
        # so a failed instance termination doesn't leak the SG; the cleanup
        # is best-effort and never masks an in-flight exception. When the
        # termination loop failed, skip the wait-for-termination poll (the
        # instances are known to still exist) and just take a best-effort
        # shot at the SG delete.
        if not worker_only:
            _cleanup_security_group(cluster_name_on_cloud,
                                    provider_config,
                                    project_id,
                                    wait_for_instances=terminated_ok)


def get_cluster_info(
        region: str,
        cluster_name_on_cloud: str,
        provider_config: Optional[Dict[str, Any]] = None) -> common.ClusterInfo:
    project_id = (provider_config or {}).get('project_id')
    if project_id is None:
        project_id = utils.get_project_by_region(region)
    _wait_until_no_pending(region, cluster_name_on_cloud, project_id=project_id)
    running_instances = _filter_instances(region,
                                          cluster_name_on_cloud, ['RUNNING'],
                                          project_id=project_id)
    instances: Dict[str, List[common.InstanceInfo]] = {}
    head_instance_id = None
    for instance_id, instance_info in running_instances.items():
        instances[instance_id] = [
            common.InstanceInfo(
                instance_id=instance_id,
                internal_ip=instance_info['internal_ip'],
                external_ip=instance_info['external_ip'],
                tags={},
                node_name=instance_id,
            )
        ]
        if instance_info['name'].endswith('-head'):
            head_instance_id = instance_id
    assert head_instance_id is not None
    return common.ClusterInfo(
        instances=instances,
        head_instance_id=head_instance_id,
        provider_name='nebius',
        provider_config=provider_config,
    )


def query_instances(
    cluster_name: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    non_terminated_only: bool = True,
    retry_if_missing: bool = False,
) -> Dict[str, Tuple[Optional['status_lib.ClusterStatus'], Optional[str]]]:
    """See sky/provision/__init__.py"""
    del cluster_name, retry_if_missing  # unused
    assert provider_config is not None, (cluster_name_on_cloud, provider_config)
    instances = _filter_instances(provider_config['region'],
                                  cluster_name_on_cloud,
                                  None,
                                  project_id=provider_config.get('project_id'))

    status_map = {
        'STARTING': status_lib.ClusterStatus.INIT,
        'RUNNING': status_lib.ClusterStatus.UP,
        'STOPPED': status_lib.ClusterStatus.STOPPED,
        'STOPPING': status_lib.ClusterStatus.STOPPED,
        'DELETING': status_lib.ClusterStatus.STOPPED,
    }
    statuses: Dict[str, Tuple[Optional['status_lib.ClusterStatus'],
                              Optional[str]]] = {}
    for inst_id, inst in instances.items():
        status = status_map[inst['status']]
        if non_terminated_only and status is None:
            continue
        statuses[inst_id] = (status, None)
    return statuses


def open_ports(
    cluster_name_on_cloud: str,
    ports: List[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> None:
    """See sky/provision/__init__.py"""
    assert provider_config is not None
    sg_block = provider_config.get('security_group') or {}
    managed = bool(sg_block.get('ManagedBySkyPilot', True))
    if not managed:
        # BYO SG: the user owns the rule set. We already warned at
        # `make_deploy_resources_variables` time when ports were declared
        # alongside `nebius.security_group_name`. Don't silently mutate
        # the user's SG.
        logger.info(
            f'Skipping open_ports for cluster {cluster_name_on_cloud!r}: '
            f'a user-managed (BYO) security group is configured. Add the '
            f'ingress rules for {ports} to the security group manually.')
        return
    project_id = provider_config.get('project_id')
    if project_id is None:
        project_id = utils.get_project_by_region(provider_config['region'])
    # Read the SG name from provider_config (set by bootstrap_instances).
    # Fall back to the template for legacy clusters whose Ray YAML
    # predates this PR — they may not have the security_group block.
    sg_name = sg_block.get(
        'GroupName',
        nebius_constants.SECURITY_GROUP_TEMPLATE.format(cluster_name_on_cloud))
    sg_id = utils.get_security_group_by_name(project_id, sg_name)
    if sg_id is None:
        # Pre-SG (legacy) cluster — no SG was created at provisioning time.
        # Log and skip rather than create one for a cluster whose VMs cannot
        # consume it (Nebius does not allow mutating a live NIC's SGs).
        logger.warning(
            f'Cannot open ports {ports}: SkyPilot security group '
            f'{sg_name!r} not found. The cluster may predate network-level '
            f'firewalling. Recreate it (`sky down` + `sky launch`) to '
            f'enable port management.')
        return
    port_set = resources_utils.port_ranges_to_set(ports)
    utils.add_ingress_tcp_ports(sg_id, port_set)


def cleanup_ports(
    cluster_name_on_cloud: str,
    ports: List[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> None:
    """See sky/provision/__init__.py"""
    # The cluster-specific security group is owned by the VM lifecycle, not
    # the port lifecycle: it's created in `bootstrap_instances` and normally
    # deleted in `terminate_instances` (when `worker_only=False`). That
    # delete never runs on autodown, though: skylet calls
    # `terminate_instances` on the head node itself, and the head VM is gone
    # before the SG cleanup gets its turn. `post_teardown_cleanup` calls us
    # from the API server once the cluster is known to be terminated, so
    # this is the backstop that reaps the SG in that case.
    #
    # Only delete once the cluster has no instances left: deleting the SG
    # under a live VM would tear down its SSH and intra-cluster ingress, and
    # Nebius rejects the delete anyway while a NIC still holds the SG.
    del ports
    assert provider_config is not None
    # A user-managed (BYO) SG is never deleted by SkyPilot, so there is
    # nothing to do and no reason to list instances (a listing failure would
    # otherwise block an already completed teardown).
    sg_block = provider_config.get('security_group') or {}
    if not bool(sg_block.get('ManagedBySkyPilot', True)):
        return
    # Retry the listing a few times so a transient API error does not fail
    # the teardown (or a provisioning failover, which also calls us).
    for attempt in range(_CLEANUP_LIST_ATTEMPTS):
        try:
            project_id = provider_config.get('project_id')
            if project_id is None:
                project_id = utils.get_project_by_region(
                    provider_config['region'])
            instances = _filter_instances(provider_config['region'],
                                          cluster_name_on_cloud,
                                          status_filters=None,
                                          project_id=project_id)
            break
        except Exception as e:  # pylint: disable=broad-except
            if attempt + 1 < _CLEANUP_LIST_ATTEMPTS:
                logger.debug(f'Failed to list instances of '
                             f'{cluster_name_on_cloud} (attempt '
                             f'{attempt + 1}/{_CLEANUP_LIST_ATTEMPTS}): {e}')
                time.sleep(utils.POLL_INTERVAL)
                continue
            # Raise rather than skip: returning normally would let
            # `post_teardown_cleanup` drop the cluster record and config,
            # leaving no later pass to reap the SG. Raising keeps both, so the
            # next status refresh retries (a status refresh shows the cluster
            # as UNKNOWN meanwhile), and `sky down --purge` still proceeds
            # since it skips cleanup_ports failures. A provisioning failover
            # stops here as it already does when the same listing fails in
            # its non-terminated-node check, rather than moving on while this
            # cluster's instances and SG are in an unknown state.
            raise exceptions.ClusterStatusFetchingError(
                f'Failed to list instances of {cluster_name_on_cloud!r} to '
                'clean up its security group: '
                f'{common_utils.format_exception(e, use_bracket=False)}') from e
    assert project_id is not None
    if instances:
        logger.debug(f'{len(instances)} instance(s) of '
                     f'{cluster_name_on_cloud} still present; leaving the '
                     'security group in place.')
        return
    _cleanup_security_group(cluster_name_on_cloud,
                            provider_config,
                            project_id,
                            wait_for_instances=False)
