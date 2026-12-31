"""Kubernetes."""
import concurrent.futures
import fnmatch
import math
import os
import re
import subprocess
import sys
import tempfile
import typing
from typing import (Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple,
                    Union)

import colorama

from sky import catalog
from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import kubernetes
from sky.clouds.utils import gcp_utils
from sky.provision import instance_setup
from sky.provision.gcp import constants as gcp_constants
from sky.provision.kubernetes import fuse as kubernetes_fuse
from sky.provision.kubernetes import kai
from sky.provision.kubernetes import network_utils
from sky.provision.kubernetes import oci_nccl
from sky.provision.kubernetes import reads
from sky.provision.kubernetes import registry_secret
from sky.provision.kubernetes import utils as kubernetes_utils
from sky.provision.kubernetes.utils import is_tpu_on_gke
from sky.provision.kubernetes.utils import KubernetesHighPerformanceNetworkType
from sky.provision.kubernetes.utils import normalize_tpu_accelerator
from sky.skylet import constants
from sky.users import permission
from sky.utils import annotations
from sky.utils import common
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import env_options
from sky.utils import kubernetes_enums
from sky.utils import plugin_extensions
from sky.utils import registry
from sky.utils import resources_utils
from sky.utils import schemas
from sky.utils import ux_utils
from sky.utils import volume as volume_lib

if typing.TYPE_CHECKING:
    from sky import resources as resources_lib
    from sky import task as task_lib

logger = sky_logging.init_logger(__name__)

# Namespace for SkyPilot resources shared across multiple tenants on the
# same cluster (even if they might be running in different namespaces).
# E.g., FUSE device manager daemonset is run in this namespace.
_SKYPILOT_SYSTEM_NAMESPACE = 'skypilot-system'

AWS_EFA_RESOURCE_KEY = 'vpc.amazonaws.com/efa'

# InfiniBand resources a Together AI node can advertise, depending on which
# NVIDIA network-operator device plugin the cluster runs:
# - SR-IOV device plugin (older clusters): one exclusive unit per HCA, so a
#   pod requests one per GPU.
# - RDMA shared device plugin (the default for newer clusters): shared units
#   per node (63), and a pod holding any of them sees all of the node's HCAs.
# Pods request one unit per GPU either way.
TOGETHER_SRIOV_IB_RESOURCE_KEY = 'nvidia.com/rdma_ib'
TOGETHER_SHARED_IB_RESOURCE_KEY = 'rdma/infiniband'

# Cluster-autoscaler caps graceful pod termination at this many
# seconds by default (--max-graceful-termination-sec=600). Rendering a
# higher `terminationGracePeriodSeconds` doesn't extend the autoscaler's
# willingness to wait — it just SIGKILLs at 600 anyway. Keep our render
# inside that envelope so a "hooks took longer than expected" failure
# mode falls inside the kubelet's deterministic SIGKILL rather than
# the autoscaler's.
_PREEMPTION_GRACE_CAP_SECONDS = 600


def _compute_preemption_hook_timeout(
        hooks: Optional[List[Dict[str, Any]]]) -> Optional[int]:
    """Sum of timeouts for all preemption-event hooks, capped.

    Returns ``None`` when no hook declares the ``preemption`` event,
    so the caller can omit ``terminationGracePeriodSeconds`` from the
    pod spec entirely (K8s falls back to its 30 s default).

    Why sum rather than max: ``hook_executor.run`` executes matching
    hooks sequentially, so the wall-clock cost is the sum of per-hook
    timeouts. Using max would let kubelet SIGKILL the daemon
    mid-execution after the first hook's timeout expires.

    Why we cap at 600s: cluster-autoscaler's
    ``--max-graceful-termination-sec`` defaults to 600. A render larger
    than that is silently truncated by the autoscaler on scale-down,
    so the daemon would be SIGKILLed mid-hook anyway. We log a stderr
    warning when the raw sum exceeds the cap so users can shrink their
    timeouts (or the operator can raise ``--max-graceful-termination-sec``
    on their cluster). See:
    https://github.com/kubernetes/autoscaler/blob/master/cluster-autoscaler/FAQ.md#does-ca-respect-gracefultermination-in-scale-down
    """
    timeouts = [
        entry.get('timeout', constants.DEFAULT_HOOK_TIMEOUT_SECONDS)
        for entry in (hooks or [])
        if 'preemption' in (entry.get('events') or [])
    ]
    if not timeouts:
        return None
    raw = sum(timeouts)
    if raw > _PREEMPTION_GRACE_CAP_SECONDS:
        cap = _PREEMPTION_GRACE_CAP_SECONDS
        sys.stderr.write(
            f'WARNING: preemption-hook timeouts sum to {raw}s, but '
            f'cluster-autoscaler caps graceful pod termination at '
            f'{cap}s by default. Capping '
            f'terminationGracePeriodSeconds at {cap}s. '
            f'Reduce per-hook timeouts or raise '
            f'--max-graceful-termination-sec on your cluster if longer '
            f'hooks are required.\n')
        return _PREEMPTION_GRACE_CAP_SECONDS
    return raw


def warn_if_preemption_grace_change_requires_relaunch(
    cloud: Optional['clouds.Cloud'],
    prior_hooks: Optional[List[Dict[str, Any]]],
    new_hooks: Optional[List[Dict[str, Any]]],
) -> Optional[str]:
    """Return a warning string if a re-launch would need more K8s grace.

    Pod ``terminationGracePeriodSeconds`` is set at pod-creation time
    and is immutable for the lifetime of the pod. Re-launching an
    existing Kubernetes cluster with a *larger* preemption-hook timeout
    than before means the new timeout would be silently truncated by
    kubelet at SIGTERM — the preemption hook would be SIGKILLed
    mid-run.

    Returns ``None`` when no warning is needed (non-K8s cloud, no new
    preemption hooks, or new timeout ≤ prior timeout).

    Lives here (rather than in the re-launch caller in
    ``cloud_vm_ray_backend``) so the ``_compute_preemption_hook_timeout``
    helper stays a same-module private — see review thread on PR #9064.
    """
    if not isinstance(cloud, Kubernetes):
        return None
    prior_t = _compute_preemption_hook_timeout(prior_hooks)
    new_t = _compute_preemption_hook_timeout(new_hooks)
    if new_t is None:
        return None
    if prior_t is not None and new_t <= prior_t:
        return None
    prior_label = f'{prior_t}s' if prior_t is not None else '~30s (k8s default)'
    return (f'Re-launch increased the preemption-hook grace requirement '
            f'from {prior_label} to {new_t}s, but Kubernetes pod\'s '
            '`terminationGracePeriodSeconds` is fixed at pod creation and '
            'cannot be updated in place. The new preemption hooks will be '
            'SIGKILLed by kubelet once the existing grace expires. To apply '
            'the new grace, run `sky down <cluster>` then `sky launch` to '
            'recreate the pod.')


def cap_preemption_hook_timeouts(
    hooks: Optional[List[Dict[str, Any]]],) -> Optional[List[Dict[str, Any]]]:
    """Cap each preemption-event hook's ``timeout`` to the K8s grace cap.

    On Kubernetes the pod's ``terminationGracePeriodSeconds`` is
    bounded by cluster-autoscaler's ``--max-graceful-termination-sec``
    (default 600). A user-set or default hook ``timeout`` larger than
    that is meaningless — kubelet SIGKILLs at the grace, leaving the
    skylet's stored timeout misleading. Cap the individual timeout on
    send so the stored value matches what kubelet will actually honor,
    and warn the user once per offending hook.

    Only ``preemption``-event entries are affected; ``autostop``/``down``
    hooks don't interact with the pod grace.
    """
    if not hooks:
        return hooks
    out: List[Dict[str, Any]] = []
    for entry in hooks:
        events = list(entry.get('events') or [])
        timeout = entry.get('timeout', constants.DEFAULT_HOOK_TIMEOUT_SECONDS)
        if ('preemption' in events and timeout > _PREEMPTION_GRACE_CAP_SECONDS):
            sys.stderr.write(
                f'WARNING: preemption-hook timeout {timeout}s on '
                f'Kubernetes capped to {_PREEMPTION_GRACE_CAP_SECONDS}s '
                f'(pod terminationGracePeriodSeconds limit; '
                f'cluster-autoscaler --max-graceful-termination-sec). '
                f'Raise the autoscaler flag if longer hooks are needed.\n')
            other_events = [e for e in events if e != 'preemption']
            # Split a multi-event entry so the K8s grace cap only
            # applies to the preemption dispatch. The non-preemption
            # events (stop/down) keep the user's original timeout —
            # kubelet's SIGKILL boundary doesn't apply to idle-timer
            # stops or `sky down` teardowns.
            capped = dict(entry)
            capped['events'] = ['preemption']
            capped['timeout'] = _PREEMPTION_GRACE_CAP_SECONDS
            out.append(capped)
            if other_events:
                uncapped = dict(entry)
                uncapped['events'] = other_events
                out.append(uncapped)
        else:
            out.append(entry)
    return out


def _match_remote_identity(remote_identity: Any,
                           context: Optional[str]) -> Optional[str]:
    """The identity for `context`; a dict maps context patterns (fnmatch)."""
    if isinstance(remote_identity, dict):
        remote_identity = next(
            (sa_name for pattern, sa_name in remote_identity.items()
             if fnmatch.fnmatchcase(context or '', str(pattern))), None)
    remote_identity = schemas.canonical_remote_identity(remote_identity)
    # NONE is case-insensitive: a security setting must not silently become
    # a service account named `none`.
    none = schemas.RemoteIdentityOptions.NONE.value
    if isinstance(remote_identity, str) and remote_identity.upper() == none:
        return none
    return remote_identity


@registry.CLOUD_REGISTRY.register(aliases=['k8s'])
class Kubernetes(clouds.Cloud):
    """Kubernetes."""

    # Limit the length of the cluster name to avoid exceeding the limit of 63
    # characters for Kubernetes resources. We limit to 42 characters (63-21) to
    # allow additional characters for creating ingress services to expose ports.
    # These services are named as {cluster_name_on_cloud}--skypilot-svc--{port},
    # where the suffix is 21 characters long.
    _MAX_CLUSTER_NAME_LEN_LIMIT = 42

    # Limit the length of the volume name to match the label value
    # limit (63 characters)
    _MAX_VOLUME_NAME_LEN_LIMIT = 63

    _SUPPORTS_SERVICE_ACCOUNT_ON_REMOTE = True

    _DEFAULT_NUM_VCPUS = 2
    _DEFAULT_NUM_VCPUS_WITH_GPU = 4
    _DEFAULT_MEMORY_CPU_RATIO = 1
    _DEFAULT_MEMORY_CPU_RATIO_WITH_GPU = 4  # Allocate more memory for GPU tasks
    _REPR = 'Kubernetes'
    _CLOUD_UNSUPPORTED_FEATURES = {
        # TODO(romilb): Stopping might be possible to implement with
        #  container checkpointing introduced in Kubernetes v1.25. See:
        #  https://kubernetes.io/blog/2022/12/05/forensic-container-checkpointing-alpha/ # pylint: disable=line-too-long
        clouds.CloudImplementationFeatures.STOP: 'Kubernetes does not '
                                                 'support stopping VMs.',
        clouds.CloudImplementationFeatures.SPOT_INSTANCE: 'Spot instances are '
                                                          'not supported in '
                                                          'Kubernetes.',
        clouds.CloudImplementationFeatures.CUSTOM_DISK_TIER: 'Custom disk '
                                                             'tiers are not '
                                                             'supported in '
                                                             'Kubernetes.',
        clouds.CloudImplementationFeatures.CUSTOM_MULTI_NETWORK:
            ('Customized multiple network interfaces are not supported in '
             'Kubernetes.'),
        clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER:
            ('Custom network tier is not supported in this Kubernetes '
             'cluster.'),
        clouds.CloudImplementationFeatures.LOCAL_DISK:
            (f'Local disk is not supported on {_REPR}'),
    }

    # Default images. The `-vN` suffix is the *image contract version*: it is
    # resolved to a concrete, immutable image via the service catalog
    # (kubernetes/images.csv), so a given tag always maps to one built image.
    #
    # When to bump `-vN` (e.g. -v1 -> -v2): ONLY for a breaking image change
    # that an older API server cannot use correctly (e.g. removing conda, which
    # older servers assume is present). Bumping keeps the old tag frozen to the
    # old image, so old servers keep working while new servers get the new one.
    #
    # When NOT to bump (most cases): routine / CVE rebuilds that keep the
    # same contract. Do not change this string; instead repoint the same tag to
    # the new image (a new concrete datetag) in the catalog, so existing servers
    # pick up the update.
    IMAGE_CPU = 'skypilot:custom-cpu-ubuntu-2204-v2'
    IMAGE_GPU = 'skypilot:custom-gpu-ubuntu-2204-v2'

    PROVISIONER_VERSION = clouds.ProvisionerVersion.SKYPILOT
    STATUS_VERSION = clouds.StatusVersion.SKYPILOT

    _INDENT_PREFIX = ' ' * 4

    # Set of contexts that has logged as temporarily unreachable
    logged_unreachable_contexts: Set[str] = set()

    @classmethod
    def _server_remote_identity(cls, context: Optional[str]) -> Optional[str]:
        """The identity the server's own config gives this context."""
        value = skypilot_config.get_server_workspace_region_config(
            cloud='kubernetes',
            region=context,
            keys=('remote_identity',),
            default_value=schemas.get_default_remote_identity('kubernetes'))
        return _match_remote_identity(value, context)

    @classmethod
    def task_requests_none(
            cls, context: Optional[str],
            cluster_config_overrides: Optional[Dict[str, Any]]) -> bool:
        """Whether the task's own config asks for `remote_identity: NONE`.

        It beats every config layer, per-context values included: it only
        takes credentials away, so no layer has a reason to keep them.
        """
        value = config_utils.get_cloud_config_value_from_dict(
            dict_config=cluster_config_overrides or {},
            cloud='kubernetes',
            keys=('remote_identity',),
            region=context,
            default_value=None)
        return (_match_remote_identity(
            value, context) == schemas.RemoteIdentityOptions.NONE.value)

    @classmethod
    def remote_identity_is_none(cls, context: Optional[str],
                                resources: 'resources_lib.Resources') -> bool:
        """Whether pods launched for `resources` in `context` get no token."""
        if isinstance(resources.kubernetes_identity, str):
            return False
        # An existing cluster: what its pods got, not what today's config says.
        if isinstance(resources.remote_identity_none_at_launch, bool):
            return resources.remote_identity_none_at_launch
        none = schemas.RemoteIdentityOptions.NONE.value
        if (cls._server_remote_identity(context) == none or
                cls.task_requests_none(context,
                                       resources.cluster_config_overrides)):
            return True
        merged = skypilot_config.get_effective_workspace_region_config(
            cloud='kubernetes',
            region=context,
            keys=('remote_identity',),
            default_value=schemas.get_default_remote_identity('kubernetes'),
            override_configs=resources.cluster_config_overrides)
        return _match_remote_identity(merged, context) == none

    @staticmethod
    def uploads_kubeconfig(excluded_clouds: Iterable[clouds.Cloud]) -> bool:
        """Whether the kubeconfig is uploaded with these clouds excluded.

        Kubernetes and SSH share it. Same membership test as
        sky_check.get_cloud_credential_file_mounts.
        """
        excluded = list(excluded_clouds)
        return not all(
            clouds.cloud_in_iterable(c, excluded)
            for c in (Kubernetes(), clouds.SSH()))

    @classmethod
    def _refuse_loosening_kubeconfig_upload(
            cls, cluster_config_overrides: Optional[Dict[str, Any]]) -> None:
        """Raises if a non-admin's config would upload the API server's
        kubeconfig where the server's own config would not.

        Submit-time counterpart of the launch-time check in
        backend_utils.write_cluster_config, which cannot tell the layers apart
        on a controller.
        """
        lc = schemas.RemoteIdentityOptions.LOCAL_CREDENTIALS.value
        no_upload = schemas.RemoteIdentityOptions.NO_UPLOAD.value

        def server_and_requested(
                cloud: str, context: Optional[str],
                overrides: Optional[Dict[str, Any]]) -> Tuple[Any, Any]:
            default = schemas.get_default_remote_identity(cloud)
            server = skypilot_config.get_server_workspace_region_config(
                cloud=cloud,
                region=context,
                keys=('remote_identity',),
                default_value=default)
            requested = skypilot_config.get_effective_workspace_region_config(
                cloud=cloud,
                region=context,
                keys=('remote_identity',),
                default_value=default,
                override_configs=overrides)
            return (_match_remote_identity(server, context),
                    _match_remote_identity(requested, context))

        # Worded as the launch-time check in backend_utils words it.
        refusal = None
        # Clusters on another cloud get the kubeconfig unless NO_UPLOAD
        # excludes it. As at launch, a task's own overrides do not count here.
        both = {'kubernetes': cls(), 'ssh': clouds.SSH()}
        values = {
            cloud: server_and_requested(cloud, None, None) for cloud in both
        }
        if (not cls.uploads_kubeconfig(obj for cloud, obj in both.items()
                                       if values[cloud][0] == no_upload) and
                cls.uploads_kubeconfig(obj for cloud, obj in both.items()
                                       if values[cloud][1] == no_upload)):
            refusal = ('`remote_identity: NO_UPLOAD` is set for Kubernetes on '
                       'the API server, so its kubeconfig is not uploaded to '
                       'clusters; your config cannot override it.')
        for cloud_cls in (cls, clouds.SSH):
            if refusal is not None:
                break
            cloud = str(cloud_cls()).lower()
            try:
                contexts = cloud_cls.existing_allowed_contexts(silent=True)
            except Exception:  # pylint: disable=broad-except
                continue  # e.g. no kubernetes package: nothing to upload.
            for context in contexts:
                server, requested = server_and_requested(
                    cloud, context, cluster_config_overrides)
                if requested == lc and server != lc:
                    refusal = (
                        '`remote_identity: LOCAL_CREDENTIALS` would upload the '
                        'API server\'s kubeconfig to your clusters on '
                        f'{cloud} ({context}); only an admin can set it, in '
                        'the API server\'s config.')
                    break
        if refusal is not None and not permission.caller_is_admin():
            raise exceptions.InvalidCloudConfigs(refusal)

    @classmethod
    def _refuse_task_fixed_service_account(
            cls, context: Optional[str],
            cluster_config_overrides: Optional[Dict[str, Any]]) -> None:
        """Raises if an untrusted config layer names a fixed ServiceAccount.

        A ``remote_identity`` value that is not one of the
        ``RemoteIdentityOptions`` enums is a literal Kubernetes ServiceAccount
        name, which becomes the pod's ``serviceAccountName``. A task could name
        the API server's own account (e.g. ``skypilot-api-sa``), whose
        ClusterRole holds cluster-wide RBAC, and run the pod under it -- a
        cluster takeover (GHSA-4p22 Sink B).

        Only the trusted server/workspace config may pin a specific account
        (this is the documented minimum-permissions hardening, which sets
        ``remote_identity: <release>-api-sa`` in the API server's own config).
        An untrusted layer -- a task's ``config`` override or a client's
        request config -- may not introduce or change a fixed account; the
        safe enum identities (SERVICE_ACCOUNT / NONE / ...) are unaffected.
        The trust decision is the server-vs-effective comparison, not the
        caller's role, so it holds even where user management (RBAC) is off.

        Checked both at submit time (via
        ``check_{request,task}_keeps_server_identity``) and at launch time (in
        ``make_deploy_resources_variables``): on a controller the task config
        is read as the server config, so the comparison is only meaningful on
        the main API server, where the task config is still an override.

        Raises:
            exceptions.InvalidCloudConfigs: if an untrusted layer names one.
        """
        enum_values = {opt.value for opt in schemas.RemoteIdentityOptions}
        default = schemas.get_default_remote_identity('kubernetes')
        requested = _match_remote_identity(
            skypilot_config.get_effective_workspace_region_config(
                cloud='kubernetes',
                region=context,
                keys=('remote_identity',),
                default_value=default,
                override_configs=cluster_config_overrides), context)
        if requested is None or requested in enum_values:
            # A safe managed identity (SERVICE_ACCOUNT / NONE / ...), not a
            # literal account name.
            return
        if requested == cls._server_remote_identity(context):
            # The trusted server/workspace config pinned this exact account;
            # no untrusted layer introduced or changed it.
            return
        raise exceptions.InvalidCloudConfigs(
            f'`remote_identity: {requested}` names a specific Kubernetes '
            'ServiceAccount, which would run your task pod under that '
            'identity. A ServiceAccount can only be pinned in the API '
            'server config, not in a task or request override.')

    @classmethod
    def check_resources_no_fixed_service_account(
            cls, resources: 'resources_lib.Resources') -> None:
        """Raises if `resources`, pinned to Kubernetes, has a non-admin config
        naming a fixed ServiceAccount (GHSA-4p22 Sink B).

        Submit-time counterpart of the launch-time check, mirroring
        ``check_resources_keep_server_none``.
        """
        cloud = resources.cloud
        if not isinstance(cloud, Kubernetes):
            return
        if isinstance(resources.kubernetes_identity, str):
            # SkyPilot's own fixed identity for a cluster it launches for
            # itself (execution.launch's _kubernetes_identity), never user
            # code.
            return
        if resources.region is not None:
            contexts: List[Optional[str]] = [resources.region]
        else:
            try:
                contexts = list(type(cloud).existing_allowed_contexts())
            except Exception:  # pylint: disable=broad-except
                # e.g. no kubernetes package: the launch reports it. On a
                # controller this submit-time check is the only gate (at
                # launch time there the task config is read as the server
                # config), so make the skip visible rather than silent.
                logger.warning(
                    'Could not list allowed Kubernetes contexts; skipping '
                    'the fixed-ServiceAccount submit-time check for '
                    'resources not pinned to a context. The launch-time '
                    'check still applies on the main API server.')
                return
        for context in contexts:
            cls._refuse_task_fixed_service_account(
                context, resources.cluster_config_overrides)

    @classmethod
    def _refuse_untrusted_enable_docker(
            cls, context: Optional[str],
            cluster_config_overrides: Optional[Dict[str, Any]]) -> None:
        """Raises if an untrusted layer turns on privileged Docker-in-Docker.

        ``kubernetes.enable_docker: true`` (ALL) adds a ``privileged: true``
        DinD sidecar whose socket the main container can use to reach the
        node's root filesystem -- the same node-root outcome as the
        ``privileged`` field rejected in task pod_configs (GHSA-4p22). Only
        the server's own config may enable it (an admin opting a context
        in); every task there may then use it. ``BUILD`` (rootless BuildKit,
        unprivileged) stays available to every task.

        Checked at launch time (the consumption site in
        make_deploy_resources_variables) and at submit time
        (check_request_keeps_server_identity): a task's own override is
        still an override on a controller, but a client config merged into
        the request is read as the server config there, so only the
        submit-time check can tell that layer apart.

        Raises:
            exceptions.InvalidCloudConfigs: if an untrusted layer would turn
                on privileged Docker-in-Docker.
        """
        try:
            server_cfg = kubernetes_utils.normalize_enable_docker_config(
                skypilot_config.get_server_region_config(
                    cloud='kubernetes', keys=('enable_docker',),
                    region=context))
            effective_cfg = kubernetes_utils.normalize_enable_docker_config(
                skypilot_config.get_effective_region_config(
                    cloud='kubernetes',
                    region=context,
                    keys=('enable_docker',),
                    default_value=None,
                    override_configs=cluster_config_overrides))
        except ValueError:
            # Invalid value: the config schema check / the launch's own
            # normalize call reports it with the full context.
            return
        all_mode = kubernetes_utils.DockerMode.ALL
        if (effective_cfg is not None and effective_cfg.mode == all_mode and
            (server_cfg is None or server_cfg.mode != all_mode)):
            raise exceptions.InvalidCloudConfigs(
                '`kubernetes.enable_docker: true` (ALL) adds a privileged '
                'Docker-in-Docker sidecar, which would let the task pod '
                'reach the node as root. Privileged Docker can only be '
                'enabled by an admin, in the API server\'s config. Use '
                '`enable_docker: BUILD` (rootless BuildKit) for docker '
                'builds instead.')

    @classmethod
    def check_request_keeps_server_identity(cls) -> None:
        """Raises if the request's own config loosens a NONE the server's
        config set for an allowed context, or uploads the server's kubeconfig
        where the server's config does not.

        For managed jobs and services, checked when they are submitted: the
        request's config travels with them to their controller, which reads
        it as its server config, so the loosened value would not be refused
        there. Whatever the task's resources are, since that config applies to
        every cluster the controller launches.
        """
        cls._refuse_loosening_kubeconfig_upload(None)
        try:
            contexts = cls.existing_allowed_contexts()
        except Exception:  # pylint: disable=broad-except
            return  # e.g. no kubernetes package: nothing to launch there.
        none = schemas.RemoteIdentityOptions.NONE.value
        for context in contexts:
            # A non-admin request may not name the API server's own
            # ServiceAccount (GHSA-4p22 Sink B).
            cls._refuse_task_fixed_service_account(context, None)
            # Nor add escalation fields to the pod_config through the
            # client config this request merged in: on a controller the
            # request config is read as the server config, so the
            # launch-time diff cannot tell the layers apart there.
            kubernetes_utils.check_request_pod_config_no_escalation(context)
            # Nor turn on privileged Docker-in-Docker (GHSA-4p22).
            cls._refuse_untrusted_enable_docker(context, None)
            if cls._server_remote_identity(context) != none:
                continue
            requested = _match_remote_identity(
                skypilot_config.get_effective_workspace_region_config(
                    cloud='kubernetes',
                    region=context,
                    keys=('remote_identity',),
                    default_value=schemas.get_default_remote_identity(
                        'kubernetes')), context)
            if requested is not None:
                cls._refuse_undoing_none(context, requested, {})

    @classmethod
    def check_task_keeps_server_identity(cls, task: 'task_lib.Task') -> None:
        """Raises if every resource alternative of `task` would loosen a NONE
        the server's config set, or if any would upload the server's
        kubeconfig where the server's config does not.

        For managed jobs and services, checked when they are submitted: their
        cluster launch would be refused anyway, and this fails them before
        they are queued. An alternative that may land elsewhere
        is left to the launch, which fails over to it. The kubeconfig check
        is not: on a controller it is no longer refused at launch.
        """
        for resources in task.resources:
            cls._refuse_loosening_kubeconfig_upload(
                resources.cluster_config_overrides)
        for resources in task.resources:
            cls.check_resources_no_fixed_service_account(resources)
        for resources in task.resources:
            cls._refuse_cross_layer_rw_mounts(resources)
        cls._refuse_restricted_references(task)
        errors = []
        for resources in task.resources:
            try:
                cls.check_resources_keep_server_none(resources)
            except exceptions.InvalidCloudConfigs as e:
                errors.append(e)
                continue
            return
        if errors:
            raise errors[0]

    @classmethod
    def _is_kubernetes_context_cloud(cls, cloud: clouds.Cloud) -> bool:
        """Whether `cloud` is Kubernetes and not SSH node pools."""
        return (isinstance(cloud, Kubernetes) and
                not isinstance(cloud, clouds.SSH))

    @classmethod
    def _refuse_restricted_references(cls, task: 'task_lib.Task') -> None:
        """Raises if every context the task may land on refuses a reference in
        its pod_config (`kubernetes.restrict_task_references`).

        A task that may land on another cloud, or on a context that allows its
        references, is left to the launch, which fails over to it.
        """
        if all(not resources.cluster_config_overrides
               for resources in task.resources):
            return
        error: Optional[exceptions.InvalidCloudConfigs] = None
        enabled = global_user_state.get_cached_enabled_clouds(
            clouds.CloudCapability.COMPUTE,
            skypilot_config.get_active_workspace())
        for resources in task.resources:
            cloud = resources.cloud
            if cloud is None:
                if not enabled or not all(
                        cls._is_kubernetes_context_cloud(c) for c in enabled):
                    return
            elif not cls._is_kubernetes_context_cloud(cloud):
                if enabled and not any(cloud.is_same_cloud(c) for c in enabled):
                    continue  # The optimizer skips a disabled cloud, too.
                return
            if resources.region is not None:
                contexts = [resources.region]
            else:
                try:
                    contexts = list(cls.existing_allowed_contexts())
                except Exception:  # pylint: disable=broad-except
                    return  # The launch reports it.
            for context in contexts:
                pod_config = config_utils.get_cloud_config_value_from_dict(
                    dict_config=resources.cluster_config_overrides,
                    cloud='kubernetes',
                    region=context,
                    keys=('pod_config',),
                    default_value={})
                base_pod_config = skypilot_config.get_effective_region_config(
                    cloud='kubernetes',
                    region=context,
                    keys=('pod_config',),
                    default_value={})
                try:
                    kubernetes_utils.check_task_pod_config_references(
                        pod_config, base_pod_config, 'kubernetes', context)
                except exceptions.InvalidCloudConfigs as e:
                    error = error or e
                    continue
                return
        if error is not None:
            raise error

    @classmethod
    def _refuse_cross_layer_rw_mounts(
            cls, resources: 'resources_lib.Resources') -> None:
        """Raises if the client config and the task override together would
        mount a read-only allowlist prefix read-write, in any context the
        resources may land on (pinned to another cloud: none)."""
        if resources.cloud is not None and not isinstance(
                resources.cloud, Kubernetes):
            return
        if isinstance(resources.cloud, clouds.SSH):
            return
        if resources.region is not None:
            contexts: List[Optional[str]] = [resources.region]
        else:
            try:
                contexts = list(cls.existing_allowed_contexts()) or [None]
            except Exception:  # pylint: disable=broad-except
                return
        kubernetes_utils.check_task_pod_config_no_cross_layer_rw_mounts(
            resources.cluster_config_overrides, contexts)

    @classmethod
    def check_resources_keep_server_none(
            cls, resources: 'resources_lib.Resources') -> None:
        """Raises if `resources`, pinned to Kubernetes, would loosen a NONE
        the server's config set.

        Unpinned resources are not checked: they may land on another cloud.
        Without a context, any allowed context with a server NONE counts, even
        if the launch might first pick one without it.
        """
        cloud = resources.cloud
        if not isinstance(cloud, Kubernetes):
            return
        if isinstance(resources.kubernetes_identity, str):
            return
        if resources.region is not None:
            contexts: List[Optional[str]] = [resources.region]
        else:
            try:
                contexts = list(type(cloud).existing_allowed_contexts())
            except Exception:  # pylint: disable=broad-except
                # e.g. no kubernetes package: the launch reports it.
                return
        none = schemas.RemoteIdentityOptions.NONE.value
        overrides = resources.cluster_config_overrides
        for context in contexts:
            if cls._server_remote_identity(context) != none:
                continue
            if cls.task_requests_none(context, overrides):
                requested: Optional[str] = none
            else:
                requested = _match_remote_identity(
                    skypilot_config.get_effective_workspace_region_config(
                        cloud='kubernetes',
                        region=context,
                        keys=('remote_identity',),
                        default_value=schemas.get_default_remote_identity(
                            'kubernetes'),
                        override_configs=overrides), context)
            if requested is not None:
                cls._refuse_undoing_none(context, requested, overrides)

    @classmethod
    def _refuse_undoing_none(cls, context: Optional[str], requested: str,
                             cluster_config_overrides: Dict[str, Any]) -> None:
        """Raises if anything would hand a NONE pod an identity after all."""
        none = schemas.RemoteIdentityOptions.NONE.value
        prefix = ('`remote_identity: NONE` is set for Kubernetes context '
                  f'{context!r}')
        if requested != none:
            raise exceptions.InvalidCloudConfigs(
                f'{prefix} on the API server; `remote_identity: '
                f'{requested}` from your config or task cannot override it.')
        # The references are checked where they matter: a submit passes if one
        # context allows them, and this runs for the others, too.
        spec = (kubernetes_utils.resolve_effective_pod_config(
            cluster_config_overrides, cls(), context,
            check_references=False).get('spec') or {})
        conflicts = kubernetes_utils.pod_spec_identity_conflicts(spec)
        if conflicts:
            raise exceptions.InvalidCloudConfigs(
                f'{prefix}, so pods get no API credentials, but '
                f'{", ".join(conflicts)} would give them some. Remove it, or '
                'use another remote_identity.')

    @classmethod
    def _unsupported_features_for_resources(
        cls,
        resources: 'resources_lib.Resources',
        region: Optional[str] = None,
    ) -> Dict[clouds.CloudImplementationFeatures, str]:
        # TODO(aylei): features need to be regional (per context) to make
        # multi-kubernetes selection/failover work.
        unsupported_features = cls._CLOUD_UNSUPPORTED_FEATURES.copy()
        context = region if region is not None else resources.region
        if context is None:
            contexts = cls.existing_allowed_contexts()
        else:
            contexts = [context]
        unsupported_features[clouds.CloudImplementationFeatures.STOP] = (
            'Stopping clusters is not supported on Kubernetes.')
        unsupported_features[clouds.CloudImplementationFeatures.AUTOSTOP] = (
            'Auto-stop is not supported on Kubernetes.')
        for context in contexts:
            if cls.remote_identity_is_none(context, resources):
                unsupported_features[
                    clouds.CloudImplementationFeatures.AUTODOWN] = (
                        'Autodown needs the pod to delete itself through the '
                        'Kubernetes API, and `remote_identity: NONE` '
                        f'(context {context!r}) gives it no credentials. '
                        'Tear the cluster down with `sky down`, or use another '
                        'remote_identity.')
            # Allow spot instances if supported by the cluster
            try:
                # Run spot label check and network type detection concurrently
                # as they are independent operations
                with concurrent.futures.ThreadPoolExecutor(
                        max_workers=2) as executor:
                    spot_future = executor.submit(
                        kubernetes_utils.get_spot_label, context)
                    network_future = executor.submit(cls._detect_network_type,
                                                     context,
                                                     resources.network_tier)

                    spot_label_key, _ = spot_future.result()
                    if spot_label_key is not None:
                        unsupported_features.pop(
                            clouds.CloudImplementationFeatures.SPOT_INSTANCE,
                            None)

                    # Allow custom network tier if supported by the cluster
                    # (e.g., Nebius clusters with high performance networking)
                    network_type, _ = network_future.result()
                    if network_type.supports_high_performance_networking():
                        unsupported_features.pop(
                            clouds.CloudImplementationFeatures.
                            CUSTOM_NETWORK_TIER, None)
            except exceptions.KubeAPIUnreachableError as e:
                cls._log_unreachable_context(context, str(e))
                # Unknown is not unsupported: the node-fit check in
                # regions_with_offering() reports the context as unreachable,
                # and provisioning checks the features again.
                unsupported_features.pop(
                    clouds.CloudImplementationFeatures.SPOT_INSTANCE, None)
                unsupported_features.pop(
                    clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER,
                    None)
        return unsupported_features

    @classmethod
    def max_cluster_name_length(cls) -> Optional[int]:
        return cls._MAX_CLUSTER_NAME_LEN_LIMIT

    @classmethod
    @annotations.lru_cache(scope='global', maxsize=1)
    def _log_skipped_contexts_once(cls, skipped_contexts: Tuple[str,
                                                                ...]) -> None:
        """Log skipped contexts for only once.

        We don't directly cache the result of _filter_existing_allowed_contexts
        as the admin policy may update the allowed contexts.
        """
        if skipped_contexts:
            logger.warning(
                f'Kubernetes contexts {set(skipped_contexts)!r} specified in '
                '"allowed_contexts" not found in kubeconfig. '
                'Ignoring these contexts.')

    @classmethod
    def existing_allowed_contexts(cls, silent: bool = False) -> List[str]:
        """Get existing allowed contexts.

        If None is returned in the list, it means that we are running in a pod
        with in-cluster auth. In this case, we specify None context, which will
        use the service account mounted in the pod.
        """
        all_contexts = kubernetes_utils.get_all_kube_context_names()
        if not all_contexts:
            return []
        # Dedupe in kubeconfig order: the in-cluster name can repeat a
        # kubeconfig context.
        all_contexts = list(dict.fromkeys(all_contexts))

        # Allowed_contexts specified for workspace should take precedence over
        # the global allowed_contexts.
        allowed_contexts = skypilot_config.get_workspace_cloud(
            'kubernetes').get('allowed_contexts', None)
        if allowed_contexts is None:
            allowed_contexts = skypilot_config.get_effective_region_config(
                cloud='kubernetes',
                region=None,
                keys=('allowed_contexts',),
                default_value=None)

        # Whether the user explicitly pinned the contexts to a list, as
        # opposed to leaving them to be derived (`'all'`, the allow-all env
        # var, or the in-cluster fallback below). The in-cluster exclusion at
        # the end of this method only applies to the derived case; an explicit
        # list is a deliberate choice and is honored as-is.
        contexts_explicitly_set = (allowed_contexts is not None and
                                   allowed_contexts != 'all')

        # Exclude contexts starting with `ssh-`
        # TODO(romilb): Remove when SSH Node Pools use a separate kubeconfig.
        all_contexts = [
            ctx for ctx in all_contexts if not ctx.startswith('ssh-')
        ]

        allow_all_contexts = allowed_contexts == 'all' or (
            allowed_contexts is None and
            env_options.Options.ALLOW_ALL_KUBERNETES_CONTEXTS.get())
        if allow_all_contexts:
            allowed_contexts = all_contexts

        if allowed_contexts is None:
            # Try kubeconfig if present
            current_context = (
                kubernetes_utils.get_current_kube_config_context_name())
            if ((current_context is None or current_context.startswith('ssh-'))
                    and kubernetes_utils.is_incluster_config_available()):
                # If no kubeconfig contexts found, use in-cluster if available
                current_context = kubernetes.in_cluster_context_name()
            allowed_contexts = []
            if current_context is not None:
                allowed_contexts = [current_context]

        existing_contexts = []
        skipped_contexts = []
        for context in allowed_contexts:
            if context in all_contexts:
                existing_contexts.append(context)
            else:
                # Skip SSH Node Pool contexts
                if context.startswith('ssh-'):
                    continue
                skipped_contexts.append(context)

        # `SKYPILOT_ALL_KUBERNETES_CONTEXTS_INCLUDES_IN_CLUSTER=false` keeps the
        # API server's own in-cluster context from being surfaced as a
        # user-facing compute target. Applied to the final result so it holds
        # regardless of how the contexts were derived -- the `allowed_contexts:
        # all` expansion, the allow-all env var, or the in-cluster fallback
        # above. An explicitly configured list is honored as-is. Default is to
        # include in-cluster (backward compatible).
        if (not contexts_explicitly_set and not env_options.Options.
                ALL_KUBERNETES_CONTEXTS_INCLUDES_IN_CLUSTER.get()):
            in_cluster_name = kubernetes.in_cluster_context_name()
            existing_contexts = [
                c for c in existing_contexts if c != in_cluster_name
            ]

        if not silent:
            cls._log_skipped_contexts_once(tuple(skipped_contexts))
        return existing_contexts

    @classmethod
    def _log_unreachable_context(cls,
                                 context: str,
                                 reason: Optional[str] = None) -> None:
        """Logs a Kubernetes context as unreachable.

        Args:
            context: The Kubernetes context to mark as unreachable.
            reason: Optional reason for marking the context as unreachable.
            silent: Whether to suppress the log message.
        """
        # Skip if this context has already been logged as unreachable
        if context in cls.logged_unreachable_contexts:
            return

        cls.logged_unreachable_contexts.add(context)
        msg = f'Excluding Kubernetes context {context}'
        if reason is not None:
            msg += f': {reason}'
        logger.info(msg)

        # Check if all existing allowed contexts are now unreachable
        existing_contexts = cls.existing_allowed_contexts()
        if existing_contexts and all(ctx in cls.logged_unreachable_contexts
                                     for ctx in existing_contexts):
            logger.warning(
                'All Kubernetes contexts are unreachable. '
                'Retry if it is a transient error, or run sky check to '
                'refresh Kubernetes availability if permanent.')

    @classmethod
    def regions_with_offering(
        cls,
        instance_type: Optional[str],
        accelerators: Optional[Dict[str, int]],
        use_spot: bool,
        region: Optional[str],
        zone: Optional[str],
        resources: Optional['resources_lib.Resources'] = None,
        *,
        unreachable_errors: Optional[List[Exception]] = None,
    ) -> List[clouds.Region]:
        """See Cloud.regions_with_offering.

        Args:
            unreachable_errors: If given, gets one KubeAPIUnreachableError for
                each context that was skipped because of a failure that may
                pass (connection error, timeout, 429 or 5xx). A context that
                fails for any other reason, e.g. it rejects the credentials or
                its kubeconfig entry is invalid, is not included.
        """
        del accelerators, zone, use_spot  # unused
        existing_contexts = cls.existing_allowed_contexts()

        regions = []
        for context in existing_contexts:
            regions.append(clouds.Region(context))

        if region is not None:
            regions = [r for r in regions if r.name == region]
        # An image map with no default launches only in its contexts (see
        # get_valid_regions_for_launchable). Skip the others before probing
        # them, so their outages are not reported as reasons to wait.
        if (resources is not None and resources.image_id is not None and
                None not in resources.image_id):
            regions = [r for r in regions if r.name in resources.image_id]
        if resources is not None:
            filtered_regions = []
            resources_required_features = resources.get_required_cloud_features(
            )
            for r in regions:
                try:
                    cls.check_features_are_supported(
                        resources, resources_required_features, r.name)
                    filtered_regions.append(r)
                except exceptions.NotSupportedError as e:
                    logger.info(f'Filter out context: {r.name}, reason: {e}')
                    continue
            regions = filtered_regions

        tpu_multi_host_shape = None
        if resources is not None and resources.accelerators and len(
                resources.accelerators) == 1:
            acc, acc_count = next(iter(resources.accelerators.items()))
            tpu_multi_host_shape = kubernetes_utils.get_tpu_multi_host_shape(
                acc, acc_count,
                kubernetes_utils.multi_host_requested(
                    resources.accelerator_args))

        # Check if requested instance type will fit in the cluster.
        # TODO(zhwu,romilb): autoscaler type needs to be regional (per
        # kubernetes cluster/context).
        if instance_type is None:
            return regions

        k8s_instance_type = (kubernetes_utils.KubernetesInstanceType.
                             from_instance_type(instance_type))
        regions_to_return = []
        for r in regions:
            context = r.name
            try:
                # On Kubernetes, disk_size maps to ephemeral-storage requests,
                # but only when the user explicitly set it (see
                # `make_deploy_resources_variables`). Only then do we check
                # that a node can fit the requested ephemeral storage.
                ephemeral_storage_gb = (resources.disk_size
                                        if resources is not None and
                                        resources.disk_size_specified else None)
                fit_kwargs = ({
                    'tpu_multi_host_shape': tpu_multi_host_shape
                } if tpu_multi_host_shape is not None else {})
                fits, reason = kubernetes_utils.check_instance_fits(
                    context,
                    instance_type,
                    ephemeral_storage_gb=ephemeral_storage_gb,
                    **fit_kwargs)
            except exceptions.KubeAPIUnreachableError as e:
                cls._log_unreachable_context(context, str(e))
                if (unreachable_errors is not None and
                        kubernetes_utils.is_transient_api_error(e.__cause__)):
                    unreachable_errors.append(
                        exceptions.KubeAPIUnreachableError(
                            f'Kubernetes context {context!r} is unreachable: '
                            f'{e}'))
                continue
            if fits:
                regions_to_return.append(r)
                continue
            logger.debug(f'Instance type {instance_type} does '
                         'not fit in the existing Kubernetes cluster '
                         'with context: '
                         f'{context}. Reason: {reason}')
            # An autoscaler adds whole accelerators, not the ones only an
            # AcceleratorSource lists.
            if (k8s_instance_type.accelerator_type is not None and
                    k8s_instance_type.accelerator_count is not None and
                    kubernetes_utils.is_unserved_request(
                        context, k8s_instance_type.accelerator_type,
                        k8s_instance_type.accelerator_count)):
                continue

            autoscaler_type = skypilot_config.get_effective_region_config(
                cloud=cls._REPR.lower(),
                region=context,
                keys=('autoscaler',),
                default_value=None)
            if (autoscaler_type is not None and
                    not kubernetes_utils.get_autoscaler(
                        kubernetes_enums.KubernetesAutoscalerType(
                            autoscaler_type)).can_query_backend):
                # Unsupported autoscaler type. Rely on the autoscaler to
                # provision the right instance type without running checks.
                # Worst case, if autoscaling fails, the pod will be stuck in
                # pending state until provision_timeout, after which failover
                # will be triggered.
                #
                # Removing this if statement produces the same behavior,
                # because can_create_new_instance_of_type() always returns True
                # for unsupported autoscaler types.
                # This check is here as a performance optimization to avoid
                # further code executions that is known to return this result.
                regions_to_return.append(r)
                continue

            if autoscaler_type is None:
                continue
            autoscaler = kubernetes_utils.get_autoscaler(
                kubernetes_enums.KubernetesAutoscalerType(autoscaler_type))
            logger.debug(f'{context} has autoscaler of type: {autoscaler_type}')
            if autoscaler.can_create_new_instance_of_type(
                    context, instance_type,
                    *((tpu_multi_host_shape,)
                      if tpu_multi_host_shape is not None else ())):
                logger.debug(f'Kubernetes cluster {context} can be '
                             'autoscaled to create instance type '
                             f'{instance_type}. Including {context} '
                             'in the list of regions to return.')
                regions_to_return.append(r)
        return regions_to_return

    def instance_type_to_hourly_cost(self,
                                     instance_type: str,
                                     use_spot: bool,
                                     region: Optional[str] = None,
                                     zone: Optional[str] = None) -> float:
        # pylint: disable=import-outside-toplevel
        from sky.catalog import kubernetes_catalog
        return kubernetes_catalog.get_hourly_cost(instance_type, use_spot,
                                                  region, zone)

    def accelerators_to_hourly_cost(self,
                                    accelerators: Dict[str, int],
                                    use_spot: bool,
                                    region: Optional[str] = None,
                                    zone: Optional[str] = None) -> float:
        del accelerators, use_spot, region, zone  # unused
        return 0.0

    def get_egress_cost(self, num_gigabytes: float) -> float:
        return 0.0

    def __repr__(self):
        return self._REPR

    @classmethod
    def _accelerator_share(cls, acc_type: str,
                           acc_count: Union[int, float]) -> Union[int, float]:
        """Returns the number of whole accelerators acc_type:acc_count
        amounts to in the first allowed context an AcceleratorSource
        resolves it in, e.g. 0.5 for two parts that are each a quarter of
        an accelerator, or acc_count if no source resolves it."""
        if not plugin_extensions.AcceleratorSource.is_registered():
            return acc_count
        for context in cls.existing_allowed_contexts(silent=True):
            try:
                request = kubernetes_utils.resolve_accelerator_request(
                    context, acc_type, acc_count)
            except exceptions.KubeAPIUnreachableError:
                continue
            if request is not None:
                return request.share
        return acc_count

    @classmethod
    def get_default_instance_type(
        cls,
        cpus: Optional[str] = None,
        memory: Optional[str] = None,
        disk_tier: Optional['resources_utils.DiskTier'] = None,
        local_disk: Optional[str] = None,
        region: Optional[str] = None,
        zone: Optional[str] = None,
        use_spot: bool = False,
        max_hourly_cost: Optional[float] = None,
    ) -> str:
        # TODO(romilb): In the future, we may want to move the instance type
        #  selection + availability checking to a kubernetes_catalog module.
        del disk_tier, region, zone, local_disk, use_spot  # Unused.
        del max_hourly_cost  # Unused.
        # We strip '+' from resource requests since Kubernetes can provision
        # exactly the requested resources.
        instance_cpus = float(
            cpus.strip('+')) if cpus is not None else cls._DEFAULT_NUM_VCPUS
        if memory is not None:
            if memory.endswith('+'):
                instance_mem = float(memory[:-1])
            elif memory.endswith('x'):
                instance_mem = float(memory[:-1]) * instance_cpus
            else:
                instance_mem = float(memory)
        else:
            instance_mem = instance_cpus * cls._DEFAULT_MEMORY_CPU_RATIO
        virtual_instance_type = kubernetes_utils.KubernetesInstanceType(
            instance_cpus, instance_mem).name
        return virtual_instance_type

    @classmethod
    def get_accelerators_from_instance_type(
        cls,
        instance_type: str,
    ) -> Optional[Dict[str, Union[int, float]]]:
        inst = kubernetes_utils.KubernetesInstanceType.from_instance_type(
            instance_type)
        return {
            inst.accelerator_type: inst.accelerator_count
        } if (inst.accelerator_count is not None and
              inst.accelerator_type is not None) else None

    @classmethod
    def get_vcpus_mem_from_instance_type(
            cls, instance_type: str) -> Tuple[Optional[float], Optional[float]]:
        """Returns the #vCPUs and memory that the instance type offers."""
        try:
            k = kubernetes_utils.KubernetesInstanceType.from_instance_type(
                instance_type)
        except ValueError:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'Invalid Kubernetes instance type: {instance_type!r}. '
                    'Kubernetes instance types use the format '
                    '"<cpus>CPU--<mem>GB" or '
                    '"<cpus>CPU--<mem>GB--<accelerator>:<count>" '
                    '(e.g. "4CPU--16GB", "4CPU--16GB--H100:1").') from None
        return k.cpus, k.memory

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
        # Always yield None for zones, since Kubernetes does not have zones, and
        # we should allow any region get to this point.
        yield None

    @classmethod
    def get_zone_shell_cmd(cls) -> Optional[str]:
        return None

    @classmethod
    def get_image_size(cls, image_id: str, region: Optional[str]) -> int:
        del image_id, region  # Unused.
        # We don't limit the image by its size compared to the disk size, as
        # we don't have a notion of disk size in Kubernetes.
        return 0

    @staticmethod
    def _calculate_provision_timeout(
        num_nodes: int,
        volume_mounts: Optional[List['volume_lib.VolumeMount']],
        enable_flex_start: bool,
        is_using_queueing: bool,
        auto_mounts: Optional[List['volume_lib.AutoMount']] = None,
    ) -> int:
        """Calculate provision timeout based on number of nodes.

        The timeout scales linearly with the number of nodes to account for
        scheduling overhead, but is capped to avoid excessive waiting.

        Args:
            num_nodes: Number of nodes being provisioned
            volume_mounts: Volume mounts for the pod
            enable_flex_start: Whether flex start is enabled
            auto_mounts: Volumes this launch will mount from the auto_mounts
                config. They are not in volume_mounts, which only holds the
                volumes declared on the task.

        Returns:
            Timeout in seconds
        """
        if is_using_queueing:
            # Queued (e.g. Kueue) workloads wait for quota admission before
            # they can schedule. The scheduling wait loop separately pauses
            # the provisioning clock while pods are held by scheduling gates
            # (see provision/kubernetes/instance.py), so this large default
            # keeps the post-admission scheduling wait generous for
            # deployments that have not set provision_timeout explicitly.
            return 24 * 60 * 60  # 24 hours

        base_timeout = 10  # Base timeout for single node
        per_node_timeout = 0.2  # Additional seconds per node
        max_timeout = 60  # Cap at 1 minute
        if enable_flex_start:
            # Flex start takes longer to provision.
            base_timeout = 1200
            per_node_timeout = 10
            max_timeout = 2400
        else:
            slow_volume = any(
                volume_lib.mount_is_read_write_many_pvc(volume_mount)
                for volume_mount in (volume_mounts or [])) or any(
                    volume_lib.is_read_write_many_pvc(auto_mount.volume_config)
                    for auto_mount in (auto_mounts or []))
            if slow_volume:
                # Creating the network filesystem behind a READ_WRITE_MANY PV
                # takes minutes: a 1 TiB GKE Filestore instance on the
                # enterprise tier measured ~7 minutes end to end. The previous
                # 180-240s could not cover that, so such a launch timed out
                # while its volume was being created normally.
                #
                # Waiting this long is only reasonable because a volume that
                # will not bind no longer needs the timeout to report it -- the
                # scheduling wait loop fails on what the storage backend says
                # (see _PendingVolumeProbe), whatever the timeout is.
                base_timeout = 600
                max_timeout = 900

        return int(
            min(base_timeout + (per_node_timeout * (num_nodes - 1)),
                max_timeout))

    def make_deploy_resources_variables(
        self,
        resources: 'resources_lib.Resources',
        cluster_name: 'resources_utils.ClusterName',
        region: Optional['clouds.Region'],
        zones: Optional[List['clouds.Zone']],
        num_nodes: int,
        dryrun: bool = False,
        volume_mounts: Optional[List['volume_lib.VolumeMount']] = None,
    ) -> Dict[str, Optional[str]]:
        del zones  # Unused.
        if region is None:
            context = kubernetes_utils.get_current_kube_config_context_name()
        else:
            context = region.name
        assert context is not None, 'No context found in kubeconfig'

        resources = resources.assert_launchable()
        acc_dict = self.get_accelerators_from_instance_type(
            resources.instance_type)
        custom_resources = resources_utils.make_ray_custom_resources_str(
            acc_dict)

        # resources.memory and cpus are None if they are not explicitly set.
        # We fetch the default values for the instance type in that case.
        k = kubernetes_utils.KubernetesInstanceType.from_instance_type(
            resources.instance_type)
        cpus = k.cpus
        mem = k.memory
        # Optionally populate accelerator information.
        acc_type = k.accelerator_type
        acc_count = k.accelerator_count
        tpu_multi_host_shape = None
        if acc_type is not None and is_tpu_on_gke(acc_type):
            tpu_multi_host_shape = kubernetes_utils.get_tpu_multi_host_shape(
                acc_type, acc_count,
                kubernetes_utils.multi_host_requested(
                    resources.accelerator_args))
            acc_type, acc_count = normalize_tpu_accelerator(acc_type, acc_count)
            if tpu_multi_host_shape is not None:
                # One pod per VM of the slice, each taking all of its VM's
                # chips; the cluster has one pod per VM per slice (see
                # kubernetes_utils.tpu_vms_per_slice()).
                acc_count = tpu_multi_host_shape.chips_per_vm
        else:
            acc_count = acc_count or 0
        # A fractional count is served by a part of the accelerator that an
        # AcceleratorSource lists, or else rounded up.
        accelerator_request = None
        if (tpu_multi_host_shape is None and acc_type is not None and
                acc_count > 0):
            accelerator_request = kubernetes_utils.resolve_accelerator_request(
                context, acc_type, acc_count)
        if accelerator_request is not None:
            acc_count = accelerator_request.count
        else:
            acc_count = math.ceil(acc_count)
        # Clamp resource requests to node allocatable capacity so that
        # pods can schedule even when the request matches a node's total
        # capacity (which exceeds allocatable due to system overhead). The
        # accelerator request is passed so that only nodes the pod can
        # actually land on take part in the clamping decision; on a
        # heterogeneous cluster, larger nodes without the requested
        # accelerator must not bypass the clamp.
        cpus, mem = kubernetes_utils.adjust_resources_to_allocatable(
            cpus,
            mem,
            context,
            dryrun=dryrun,
            accelerator_type=k.accelerator_type,
            accelerator_count=k.accelerator_count,
            tpu_multi_host_shape=tpu_multi_host_shape)

        def _get_image_id(resources: 'resources_lib.Resources') -> str:
            image_id_dict = resources.image_id
            docker_image = resources.extract_docker_image()
            if image_id_dict is None and docker_image is not None:
                # Given under the `docker` key of image_id.
                image_id = docker_image
            elif image_id_dict is not None:
                # Use custom image specified in resources
                if None in image_id_dict:
                    image_id = image_id_dict[None]
                else:
                    assert resources.region in image_id_dict, image_id_dict
                    image_id = image_id_dict[resources.region]
                if image_id.startswith('docker:'):
                    image_id = image_id[len('docker:'):]
            else:
                # Select image based on whether we are using GPUs or not.
                image_id = self.IMAGE_GPU if acc_count > 0 else self.IMAGE_CPU
                # Get the container image ID from the service catalog.
                image_id = catalog.get_image_id_from_tag(image_id,
                                                         clouds='kubernetes')
            return image_id

        image_id = _get_image_id(resources)
        if (resources.docker_login_config is not None and
                resources.extract_docker_image() is not None):
            # Same as on VM clouds: the image may be given without its
            # registry when SKYPILOT_DOCKER_SERVER names it.
            image_id = registry_secret.format_image(
                image_id, resources.docker_login_config.server)

        # Set environment variables for the pod. Note that SkyPilot env vars
        # are set separately when the task is run. These env vars are
        # independent of the SkyPilot task to be run.
        k8s_env_vars = {kubernetes.IN_CLUSTER_CONTEXT_NAME_ENV_VAR: context}

        # Setup GPU/TPU labels and resource keys.
        k8s_acc_label_key = None
        k8s_acc_label_values = None
        k8s_topology_label_key = None
        k8s_topology_label_value = None
        k8s_resource_key = None
        tpu_requested = False
        avoid_label_keys = None

        # If GPU/TPUs are requested, set node label to match the GPU/TPU type.
        tpu_chips_per_vm = None
        if tpu_multi_host_shape is not None:
            # A multi-host slice is selected by its type, its whole-slice
            # topology and the chips on each VM.
            k8s_acc_label_key = kubernetes_utils.GKELabelFormatter.TPU_LABEL_KEY
            k8s_acc_label_values = [tpu_multi_host_shape.accelerator]
            k8s_topology_label_key = (
                kubernetes_utils.GKELabelFormatter.TPU_TOPOLOGY_LABEL_KEY)
            k8s_topology_label_value = tpu_multi_host_shape.topology
            tpu_chips_per_vm = tpu_multi_host_shape.chips_per_vm
            tpu_requested = True
            k8s_resource_key = kubernetes_utils.TPU_RESOURCE_KEY
        elif accelerator_request is not None:
            k8s_acc_label_key = accelerator_request.label_key
            k8s_acc_label_values = accelerator_request.label_values
            k8s_resource_key = accelerator_request.resource_key
        elif acc_count > 0 and acc_type is not None:
            (k8s_acc_label_key, k8s_acc_label_values, k8s_topology_label_key,
             k8s_topology_label_value) = (
                 kubernetes_utils.get_accelerator_label_key_values(
                     context, acc_type, acc_count))
            if (k8s_acc_label_key ==
                    kubernetes_utils.GKELabelFormatter.TPU_LABEL_KEY):
                tpu_requested = True
                k8s_resource_key = kubernetes_utils.TPU_RESOURCE_KEY
            elif kubernetes_utils.is_neuron_accelerator(acc_type):
                # AWS Neuron (Trainium/Inferentia) uses its own resource key;
                # the pod requests aws.amazon.com/neuron instead of a GPU key.
                k8s_resource_key = kubernetes_utils.NEURON_RESOURCE_KEY
            else:
                k8s_resource_key = kubernetes_utils.get_gpu_resource_key(
                    context)
        else:
            # If no GPUs are requested, we set NVIDIA_VISIBLE_DEVICES=none to
            # maintain GPU isolation. This is to override the default behavior
            # of Nvidia device plugin which would expose all GPUs to the pod
            # when no GPUs are requested.
            # Note that NVIDIA_VISIBLE_DEVICES is different from
            # CUDA_VISIBLE_DEVICES - the latter is used to control which GPUs
            # are visible to the application and is set inside the pod, while
            # the former is used to control which GPUs are visible to the pod
            # through the nvidia runtime.
            # See: https://github.com/NVIDIA/k8s-device-plugin/issues/61
            k8s_env_vars['NVIDIA_VISIBLE_DEVICES'] = 'none'
            avoid_label_keys = kubernetes_utils.get_accelerator_label_keys(
                context)
            if len(avoid_label_keys) == 0:
                avoid_label_keys = None
        port_mode = network_utils.get_port_mode(None, context)

        remote_identity = skypilot_config.get_effective_workspace_region_config(
            # TODO(kyuds): Support SSH node pools as well.
            cloud='kubernetes',
            region=context,
            keys=('remote_identity',),
            default_value=schemas.get_default_remote_identity('kubernetes'),
            override_configs=resources.cluster_config_overrides)

        lc = schemas.RemoteIdentityOptions.LOCAL_CREDENTIALS.value
        sa = schemas.RemoteIdentityOptions.SERVICE_ACCOUNT.value
        no_upload = schemas.RemoteIdentityOptions.NO_UPLOAD.value
        none = schemas.RemoteIdentityOptions.NONE.value

        if self.task_requests_none(context, resources.cluster_config_overrides):
            # A per-context value would otherwise beat the task's NONE.
            k8s_service_account_name: Optional[str] = none
        else:
            k8s_service_account_name = _match_remote_identity(
                remote_identity, context)
        if k8s_service_account_name is None:
            err_msg = (f'Context {context!r} not found in '
                       'remote identities from config.yaml')
            raise ValueError(err_msg)

        # A controller cluster provisions other clusters, so its pod needs
        # cluster-scoped permissions no pod running user code should hold.
        # Match on the *display* name: name_on_cloud is transformed and never
        # carries the controller prefixes.
        #
        # This makes check_cluster_name_not_controller() (controller_utils)
        # load-bearing for a permission boundary: it is what stops a user
        # launching `sky-jobs-controller-mine` to be handed this identity.
        # Relaxing that guard, or letting a request skip it
        # (`_disable_controller_check` is in-process only), would turn into
        # privilege escalation -- see test_kubernetes_ray_template_snapshot.py
        # and test_payloads.py under tests/unit_tests/test_sky/.
        is_controller = common.is_controller_name(cluster_name.display_name)

        # NONE set by the server holds even when the requester's layer says
        # otherwise; the check below refuses that rather than obeying it.
        identity_none = (k8s_service_account_name == none or
                         self._server_remote_identity(context) == none)
        if isinstance(resources.kubernetes_identity, str):
            # A cluster SkyPilot launches for itself with a fixed account
            # (execution.launch's _kubernetes_identity), never user code.
            k8s_service_account_name = resources.kubernetes_identity
            identity_none = False
            is_controller = False
        elif identity_none and is_controller:
            # A controller provisions clusters and needs its identity; NONE
            # still reaches the clusters it launches, through the user's config.
            logger.info(f'Ignoring `remote_identity: NONE` (context '
                        f'{context!r}) for controller '
                        f'{cluster_name.display_name!r}: it needs an identity '
                        'to provision clusters.')
            identity_none = False
            k8s_service_account_name = (
                kubernetes_utils.CONTROLLER_SERVICE_ACCOUNT_NAME)
        elif identity_none:
            self._refuse_undoing_none(context, k8s_service_account_name,
                                      resources.cluster_config_overrides)
            # Same account name as SERVICE_ACCOUNT, so imagePullSecrets on it
            # keep working; it gets no token and no roles.
            k8s_service_account_name = (
                kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME)
        elif k8s_service_account_name in (lc, sa, no_upload):
            # Use the default service account if remote identity is not set.
            # For LOCAL_CREDENTIALS, this is for in-cluster authentication
            # which needs a serviceaccount (specifically for SSH node pools
            # which uses in-cluster authentication internally, and we would
            # like to support exec-auth when the user is also using SSH infra)
            # For NO_UPLOAD, we don't upload credentials but still need a
            # service account for pod creation.
            k8s_service_account_name = (
                kubernetes_utils.CONTROLLER_SERVICE_ACCOUNT_NAME
                if is_controller else
                kubernetes_utils.DEFAULT_SERVICE_ACCOUNT_NAME)
        else:
            # A fixed, literal ServiceAccount name. Verify it came from the
            # trusted server config, not an untrusted task override naming an
            # arbitrary account such as the API server's own skypilot-api-sa
            # (GHSA-4p22 Sink B). No-op for a server/workspace-pinned account.
            self._refuse_task_fixed_service_account(
                context, resources.cluster_config_overrides)
            # An operator-supplied account owns its own permissions; SkyPilot
            # creates and reconciles nothing for it, controller or not.
            is_controller = False

        fuse_device_required = bool(resources.requires_fuse)

        # Configure spot labels, if requested and supported
        spot_label_key, spot_label_value = None, None
        if resources.use_spot:
            # Pass the provisioning context so get_spot_label() can resolve the
            # autoscaler type per-context. Without it, only a global
            # kubernetes.autoscaler setting is honored, and per-context configs
            # (context_configs.<ctx>.autoscaler) never inject the spot label.
            spot_label_key, spot_label_value = kubernetes_utils.get_spot_label(
                context)

        network_type, metadata = self._detect_network_type(
            context, resources.network_tier, k8s_acc_label_key,
            k8s_resource_key, acc_count, acc_type, k8s_acc_label_values)
        oci_roce_enabled = (
            network_type == KubernetesHighPerformanceNetworkType.OCI_ROCE)
        # The NCCL profile picked below depends on it: a pod holding SR-IOV
        # VFs cannot see the host's physical functions, so the HCA list has
        # to change with the delivery model.
        rdma_mode = self._resolve_rdma_mode(context, oci_roce_enabled)
        sriov_mode = (rdma_mode == kubernetes_enums.KubernetesRdmaMode.SRIOV)

        k8s_efa_count = None
        if network_type == KubernetesHighPerformanceNetworkType.AWS_EFA:
            if metadata and 'efa_count' in metadata:
                k8s_efa_count = metadata['efa_count']
            else:
                logger.warning(
                    f'No EFA interfaces detected on AWS nodes with '
                    f'accelerator {k8s_acc_label_key}, skipping enabling EFA.')

        # InfiniBand resource Together AI pods request, one unit per GPU:
        # nvidia.com/rdma_ib (SR-IOV device plugin) or rdma/infiniband (RDMA
        # shared device plugin), whichever the nodes advertise.
        k8s_together_ib_resource_key = None
        if network_type == KubernetesHighPerformanceNetworkType.TOGETHER:
            k8s_together_ib_resource_key = ((metadata or
                                             {}).get('ib_resource_key') or
                                            TOGETHER_SRIOV_IB_RESOURCE_KEY)

        # Multi-node EFA jobs must co-locate every replica in a single AZ: an
        # AWS EFA placement group is single-AZ, so pods that scatter across AZs
        # cannot form the fabric (NCCL degrades or fails to init). SkyPilot
        # schedules each pod independently with no cross-pod topology
        # constraint, so on a multi-AZ cluster they can scatter. For a
        # multi-node network_tier: best job on AWS EFA, tell the template to
        # inject a required same-zone podAffinity keyed on the per-job label so
        # every replica follows the first into whatever AZ it lands in (the user
        # names no zone). network_type is only AWS_EFA when network_tier is
        # BEST, so this stays off for every other tier and cloud.
        k8s_efa_same_az = (num_nodes > 1 and network_type
                           == KubernetesHighPerformanceNetworkType.AWS_EFA)

        # We specify object-store-memory to be 500MB to avoid taking up too
        # much memory on the head node. 'num-cpus' should be set to limit
        # the CPU usage on the head pod, otherwise the ray cluster will use the
        # CPU resources on the node instead within the pod.
        custom_ray_options = {
            'object-store-memory': 500000000,
            # 'num-cpus' must be an integer, but we should not set it to 0 if
            # cpus is <1.
            'num-cpus': str(max(int(cpus), 1)),
        }

        # Get the storage class name for high availability controller's PVC
        k8s_ha_storage_class_name = (
            skypilot_config.get_effective_region_config(
                cloud='kubernetes',
                region=context,
                keys=('high_availability', 'storage_class_name'),
                default_value=None))

        k8s_kueue_local_queue_name = (
            skypilot_config.get_effective_queue_name(
                # TODO(kyuds): Support SSH node pools as well.
                cloud='kubernetes',
                region=context,
                override_configs=resources.cluster_config_overrides))
        k8s_kai_queue_name = skypilot_config.get_effective_kai_value(
            'queue',
            region=context,
            override_configs=resources.cluster_config_overrides)
        k8s_kai_preemptibility = skypilot_config.get_effective_kai_value(
            'preemptibility',
            region=context,
            override_configs=resources.cluster_config_overrides)
        if k8s_kai_queue_name is not None and (k8s_kueue_local_queue_name
                                               is not None):
            raise ValueError(f'Context {context} sets both a KAI queue '
                             f'({k8s_kai_queue_name!r}) and a Kueue queue '
                             f'({k8s_kueue_local_queue_name!r}); set only one.')
        if k8s_kai_preemptibility is not None and k8s_kai_queue_name is None:
            raise ValueError(
                f'kubernetes.kai.preemptibility is set for context {context} '
                'without kubernetes.kai.queue.')
        k8s_kai_topology = skypilot_config.get_effective_kai_value(
            'topology',
            region=context,
            override_configs=resources.cluster_config_overrides)
        k8s_kai_required_level = skypilot_config.get_effective_kai_value(
            'required_topology_level',
            region=context,
            override_configs=resources.cluster_config_overrides)
        k8s_kai_preferred_level = skypilot_config.get_effective_kai_value(
            'preferred_topology_level',
            region=context,
            override_configs=resources.cluster_config_overrides)
        has_topology_level = (k8s_kai_required_level is not None or
                              k8s_kai_preferred_level is not None)
        if k8s_kai_topology is not None and k8s_kai_queue_name is None:
            raise ValueError(
                f'kubernetes.kai.topology is set for context {context} '
                'without kubernetes.kai.queue.')
        if (k8s_kai_topology is not None) != has_topology_level:
            raise ValueError(
                f'Context {context} must set kubernetes.kai.topology together '
                'with kubernetes.kai.required_topology_level or '
                'kubernetes.kai.preferred_topology_level.')

        # Check DWS configuration for GKE.
        (enable_flex_start, enable_flex_start_queued_provisioning,
         max_run_duration_seconds) = gcp_utils.get_dws_config(
             context, k8s_kueue_local_queue_name,
             resources.cluster_config_overrides)
        if enable_flex_start_queued_provisioning or enable_flex_start:
            # DWS is only supported in GKE, check the autoscaler type.
            autoscaler_type = skypilot_config.get_effective_region_config(
                # TODO(kyuds): Support SSH node pools as well.
                cloud=self._REPR.lower(),
                region=context,
                keys=('autoscaler',),
                default_value=None)
            if (autoscaler_type !=
                    kubernetes_enums.KubernetesAutoscalerType.GKE.value):
                raise ValueError(
                    f'DWS is only supported in GKE, but the autoscaler type '
                    f'for context {context} is {autoscaler_type}')

        # Timeout for resource provisioning. This timeout determines how long to
        # wait for pod to be in pending status before giving up.
        # Larger timeout may be required for autoscaling clusters, since
        # autoscaler may take some time to provision new nodes.
        # Note that this timeout includes time taken by the Kubernetes scheduler
        # itself, which can be upto 2-3 seconds, and up to 10-15 seconds when
        # scheduling 100s of pods.
        # We use a linear scaling formula to determine the timeout based on the
        # number of nodes.
        is_using_queueing = (k8s_kueue_local_queue_name is not None or
                             k8s_kai_queue_name is not None)
        # auto_mounts volumes are injected later, in write_cluster_config(), so
        # they never reach volume_mounts. Resolve them here as well, or an
        # auto-mounted ReadWriteMany volume would be held to the base timeout
        # while the same volume declared on the task gets the extended one.
        auto_mounts = volume_lib.resolve_auto_mounts(context).mounted
        timeout = self._calculate_provision_timeout(
            num_nodes,
            volume_mounts,
            enable_flex_start or enable_flex_start_queued_provisioning,
            is_using_queueing,
            auto_mounts=auto_mounts)

        # Use _REPR, instead of directly using 'kubernetes' as the config key,
        # because it could be SSH node pool as well.
        cloud_config_str = self._REPR.lower()
        # Resolved here, with the task's config overrides and the workspace
        # scope, and passed to the provisioner through the cluster YAML so an
        # explicit `kueue.admission_timeout` at any scope is honored while
        # pods wait for queue admission. None leaves the provisioner default.
        k8s_kueue_admission_timeout = (
            skypilot_config.get_effective_queue_admission_timeout(
                cloud=cloud_config_str,
                region=context,
                override_configs=resources.cluster_config_overrides))
        timeout = skypilot_config.get_effective_region_config(
            cloud=cloud_config_str,
            region=context,
            keys=('provision_timeout',),
            default_value=timeout,
            override_configs=resources.cluster_config_overrides)

        namespace = kubernetes_utils.get_namespace(
            context=context,
            override_configs=resources.cluster_config_overrides,
            cloud=cloud_config_str,
        )

        # A control or line-break character in the context or namespace would,
        # once interpolated into the cluster-config template, break out of its
        # YAML scalar (or its comment) and inject sibling keys into the provider
        # block. Both can come from config (kubernetes.namespace, resolved by
        # get_namespace, and the context name), so validate them here, where
        # they enter the template variables (GHSA-86j8). A real context or
        # namespace never carries these characters.
        for field_name, field_value in (('context', context), ('namespace',
                                                               namespace)):
            if isinstance(field_value, str) and (
                    common_utils.contains_control_or_line_break(field_value)):
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        f'Invalid Kubernetes {field_name} {field_value!r}: it '
                        'contains a control or line-break character.')

        # Detect hostNetwork before the template is rendered so the probe
        # env vars can be wired into deploy_vars. Two independent paths put
        # a pod on the host network namespace, and both need the probe:
        #   1. The user sets spec.hostNetwork in pod_config. Resolved through
        #      the same helper combine_pod_config_fields() uses, so this
        #      agrees with the pod_config folded into the rendered YAML.
        #   2. OCI OKE RoCE defaults to host networking. Without the probe,
        #      the pod's sshd can't bind host:22 (the K8s node's own sshd owns
        #      it) and inter-node Ray ports collide.
        # An explicit pod_config value wins over the OCI RoCE default, so a
        # cluster whose RDMA arrives through a device plugin rather than the
        # host namespace can opt out with `hostNetwork: false`. This value is
        # also what gates `hostNetwork` in kubernetes-ray.yml.j2, so the pod
        # and the probe can no longer disagree about which mode it is in.
        merged_pod_config = kubernetes_utils.resolve_effective_pod_config(
            resources.cluster_config_overrides, self, context)

        # Check if this cluster supports high performance networking and
        # configure appropriate settings for different cluster types
        if (resources.network_tier is not None and
                resources.network_tier == resources_utils.NetworkTier.BEST):
            # Only proceed if CUSTOM_NETWORK_TIER is supported by this cluster
            unsupported_features = self._unsupported_features_for_resources(
                resources)
            if clouds.CloudImplementationFeatures.CUSTOM_NETWORK_TIER \
                    not in unsupported_features:
                # Add high-performance networking environment variables for
                # clusters with high performance networking.
                if oci_roce_enabled:
                    # OCI tunes NCCL per instance shape, so read it off the
                    # nodes this pod can land on.
                    shapes = oci_nccl.candidate_shapes(
                        context, k8s_acc_label_key, k8s_acc_label_values,
                        merged_pod_config.get('spec', {}).get('nodeSelector'))
                    network_env_vars = oci_nccl.get_env_vars(
                        context, namespace, shapes, pod_local_rdma=sriov_mode)
                elif (network_type
                      == KubernetesHighPerformanceNetworkType.AWS_EFA and
                      k8s_efa_count is None):
                    network_env_vars = {}
                else:
                    network_env_vars = network_type.get_network_env_vars()
                k8s_env_vars.update(network_env_vars)

        # Precedence: a task's pod_config is more specific than an admin's
        # per-context mode, which in turn is more specific than what the
        # detected network type implies.
        pod_config_host_network = merged_pod_config.get('spec',
                                                        {}).get('hostNetwork')
        # The one combination with no coherent meaning. Host networking puts
        # the pod in the node's network namespace, where the VF attachments
        # resolve to nothing -- the pod would schedule, run, and quietly move
        # its traffic over TCP. Every other failure here is loud, so this one
        # is too. Gated on the accelerator request for the same reason the VF
        # injection below is: with no VFs requested there is nothing to be
        # unreachable, and a CPU-only task may want host networking for
        # unrelated reasons (host ports) on a context an admin marked sriov.
        if pod_config_host_network and sriov_mode and acc_count:
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'pod_config sets hostNetwork: true, but context '
                    f'{context!r} declares kubernetes.rdma.mode: '
                    f'{kubernetes_enums.KubernetesRdmaMode.SRIOV.value!r}. '
                    'The two describe different ways of reaching the RDMA '
                    'fabric and cannot be combined: in the host network '
                    'namespace the pod\'s virtual functions are unreachable, '
                    'so it would run without RDMA. Drop the hostNetwork '
                    'override, or unset rdma.mode to use host networking.')
        if pod_config_host_network is not None:
            k8s_host_network = bool(pod_config_host_network)
        elif sriov_mode:
            k8s_host_network = False
        else:
            k8s_host_network = oci_roce_enabled

        # Reaching the RDMA devices through a /dev/infiniband hostPath needs a
        # privileged container, and is only how the bare-metal model works. An
        # SR-IOV device plugin configured with isRdma injects the character
        # devices itself, so mounting the host directory there would both
        # shadow what the kubelet injected and hand the pod every device on the
        # node instead of its own VFs. Not keyed on k8s_host_network: an
        # explicit pod_config `hostNetwork: false` alone keeps today's device
        # access, so only declaring a mode changes it.
        if sriov_mode:
            k8s_rdma_host_device_access = False
        else:
            k8s_rdma_host_device_access = oci_roce_enabled
        # SR-IOV mode also needs the VF extended resource on the container and
        # a Multus attachment per VF. Both names are chosen by whoever
        # configured the device plugin on this cluster, so they are declared
        # rather than guessed; the count is derived, since it follows from the
        # node and the GPUs requested.
        #
        # Only when the task asks for accelerators. OCI RoCE is detected from
        # node labels alone, so a CPU-only task can reach here on an SR-IOV
        # context; it has no GPUs to size VFs against and no use for them.
        # Skipping just this part rather than the whole block is deliberate --
        # the mode still turns host networking off, which is what makes such a
        # pod an ordinary one on a pod-networked cluster.
        k8s_rdma_nic_resource = None
        k8s_rdma_nic_count = None
        k8s_rdma_networks = None
        if sriov_mode and acc_count:
            k8s_rdma_nic_resource = skypilot_config.get_effective_region_config(
                cloud=cloud_config_str,
                region=context,
                keys=('rdma', 'resource'),
                default_value=None)
            k8s_rdma_networks = skypilot_config.get_effective_region_config(
                cloud=cloud_config_str,
                region=context,
                keys=('rdma', 'networks'),
                default_value=None)
            if not k8s_rdma_nic_resource or not k8s_rdma_networks:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        f'kubernetes.rdma.mode is '
                        f'{kubernetes_enums.KubernetesRdmaMode.SRIOV.value!r} '
                        f'for context {context!r}, but rdma.resource and/or '
                        'rdma.networks are not set. Both name cluster-specific '
                        'objects that SkyPilot cannot infer: the extended '
                        'resource advertised by the RDMA device plugin (e.g. '
                        '"nvidia.com/rdma-vf") and the '
                        'NetworkAttachmentDefinition to attach (e.g. '
                        '"default/rdma-vf").')
            # One attachment, repeated below once per VF. A value that is
            # already a list would be repeated too, leaving more attachments
            # than the resource request -- which fails at CNI time, far from
            # the config that caused it.
            if ',' in k8s_rdma_networks:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        f'kubernetes.rdma.networks for context {context!r} is '
                        f'{k8s_rdma_networks!r}, but it names a single '
                        'NetworkAttachmentDefinition, not a list. SkyPilot '
                        'repeats it once per virtual function it requests.')
            k8s_rdma_nic_count = self._derive_rdma_nic_count(
                context, k8s_rdma_nic_resource, k8s_acc_label_key,
                k8s_acc_label_values, k8s_resource_key, acc_count)
            if k8s_rdma_nic_count is None:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        f'Could not determine how many '
                        f'{k8s_rdma_nic_resource!r} to request on context '
                        f'{context!r}: no node advertises it while also being '
                        'able to host this request. Check that the RDMA device '
                        'plugin is running and that rdma.resource names the '
                        'resource it advertises.')
            # One attachment per VF, matching the resource count.
            k8s_rdma_networks = ','.join([k8s_rdma_networks] *
                                         k8s_rdma_nic_count)

        if k8s_host_network:
            # The port values themselves are written into the pod spec per pod
            # (host_network_ports), not templated here: they are assigned once
            # the existing pods are known, which this render cannot see.
            k8s_env_vars['SKYPILOT_HOST_NETWORK'] = '1'

        deploy_vars = {
            'instance_type': resources.instance_type,
            'custom_resources': custom_resources,
            'cpus': str(cpus),
            'memory': str(mem),
            'accelerator_count': str(acc_count),
            'timeout': str(timeout),
            'k8s_efa_count': str(k8s_efa_count)
                             if k8s_efa_count is not None else None,
            'k8s_efa_same_az': k8s_efa_same_az,
            'k8s_port_mode': port_mode.value,
            'k8s_acc_label_key': k8s_acc_label_key,
            'k8s_acc_label_values': k8s_acc_label_values,
            # Merged into the rendered pod by write_cluster_config().
            'pod_fields': kubernetes_utils.get_pod_fields(
                acc_label_key=k8s_acc_label_key,
                acc_label_values=k8s_acc_label_values,
                avoid_label_keys=avoid_label_keys,
                topology_label_key=k8s_topology_label_key,
                topology_label_value=k8s_topology_label_value,
                spot_label_key=spot_label_key,
                spot_label_value=spot_label_value,
                enable_flex_start=enable_flex_start,
                tpu_chips_per_vm=tpu_chips_per_vm),
            'k8s_service_account_name': k8s_service_account_name,
            # Gates the provisioner-only roles: only a controller pod
            # provisions, and only in non-consolidation deployments --
            # under consolidation the controllers are API-server
            # processes and no pod needs them at all.
            'k8s_is_controller': is_controller,
            'k8s_automount_sa_token': 'false' if identity_none else 'true',
            'k8s_remote_identity_none': identity_none,
            'k8s_fuse_device_required': fuse_device_required,
            'k8s_kueue_local_queue_name': k8s_kueue_local_queue_name,
            'k8s_kueue_admission_timeout': k8s_kueue_admission_timeout,
            'k8s_kai_queue_name': k8s_kai_queue_name,
            'k8s_kai_preemptibility': k8s_kai_preemptibility,
            'k8s_kai_topology': k8s_kai_topology,
            'k8s_kai_required_topology_level': k8s_kai_required_level,
            'k8s_kai_preferred_topology_level': k8s_kai_preferred_level,
            'k8s_kai_scheduler_name': kai.SCHEDULER_NAME,
            # Namespace to run the fusermount-server daemonset in
            'k8s_skypilot_system_namespace': _SKYPILOT_SYSTEM_NAMESPACE,
            'k8s_fusermount_shared_dir': kubernetes_fuse.FUSERMOUNT_SHARED_DIR,
            'k8s_fusermount_setup_command':
                kubernetes_fuse.get_fusermount_shim_setup_command(
                    sudo_cmd='$(prefix_cmd)',
                    shared_dir=kubernetes_fuse.FUSERMOUNT_SHARED_DIR),
            'tpu_requested': tpu_requested,
            'k8s_resource_key': k8s_resource_key,
            'k8s_env_vars': k8s_env_vars,
            'image_id': image_id,
            # 'ray_installation_commands' and 'ray_patches_cmd' are filled in by
            # backend_utils.write_cluster_config: both depend on the Ray version
            # this particular cluster is pinned to, which is not known here.
            'ray_head_start_command': instance_setup.ray_head_start_command(
                custom_resources, custom_ray_options),
            'skypilot_ray_port': constants.SKY_REMOTE_RAY_PORT,
            'ray_worker_start_command': instance_setup.ray_worker_start_command(
                custom_resources, custom_ray_options, no_restart=False),
            'k8s_high_availability_deployment_volume_mount_name':
                (kubernetes_utils.HIGH_AVAILABILITY_DEPLOYMENT_VOLUME_MOUNT_NAME
                ),
            'k8s_high_availability_deployment_volume_mount_path':
                (kubernetes_utils.HIGH_AVAILABILITY_DEPLOYMENT_VOLUME_MOUNT_PATH
                ),
            'k8s_high_availability_deployment_setup_script_path':
                (constants.PERSISTENT_SETUP_SCRIPT_PATH),
            'k8s_high_availability_deployment_run_script_dir':
                (constants.PERSISTENT_RUN_SCRIPT_DIR),
            'k8s_high_availability_restarting_signal_file':
                (constants.PERSISTENT_RUN_RESTARTING_SIGNAL_FILE),
            'ha_recovery_log_path':
                constants.HA_PERSISTENT_RECOVERY_LOG_PATH.format(''),
            'sky_python_cmd': constants.SKY_PYTHON_CMD,
            'sky_unset_pythonpath_and_set_cwd':
                constants.SKY_UNSET_PYTHONPATH_AND_SET_CWD,
            'k8s_high_availability_storage_class_name':
                (k8s_ha_storage_class_name),
            'k8s_max_run_duration_seconds': max_run_duration_seconds,
            'k8s_network_type': network_type.value,
            'k8s_together_ib_resource_key': k8s_together_ib_resource_key,
            'k8s_context': context,
            # Uncached: a context can be re-pointed without a kubeconfig change.
            'k8s_cluster_uid':
                (None if dryrun else kubernetes_utils.get_cluster_uid(
                    context, use_cache=False)),
            'k8s_namespace': namespace,
            'k8s_host_network': k8s_host_network,
            'k8s_rdma_host_device_access': k8s_rdma_host_device_access,
            'k8s_rdma_nic_resource': k8s_rdma_nic_resource,
            'k8s_rdma_nic_count': k8s_rdma_nic_count,
            'k8s_rdma_networks': k8s_rdma_networks,
        }

        # Pod-level terminationGracePeriodSeconds rendered from any
        # preemption hooks the resources declare (see
        # `_compute_preemption_hook_timeout`).  Autostop and `sky down`
        # paths control their own timing so they don't need a
        # grace-period override — hook-free pods stay on the K8s
        # default (30s).
        preemption_timeout = _compute_preemption_hook_timeout(resources.hooks)
        if preemption_timeout is not None:
            deploy_vars['preemption_hook_timeout'] = preemption_timeout

        # On Kubernetes, disk_size maps to ephemeral-storage requests.
        disk_size = resources.disk_size
        if resources.disk_size_specified:
            deploy_vars['k8s_ephemeral_storage'] = str(disk_size)

        # Calculate CPU/memory limits if set_pod_resource_limits is configured.
        # Convert config: False -> no limits, True -> multiplier 1.0,
        # number -> that multiplier. Limits are calculated with unclamped
        # values for maximum burst as intended.
        set_pod_resource_limits_config = (
            skypilot_config.get_effective_workspace_region_config(
                cloud='kubernetes',
                region=context,
                keys=('set_pod_resource_limits',),
                default_value=False,
                override_configs=resources.cluster_config_overrides))
        if set_pod_resource_limits_config is not False:
            if set_pod_resource_limits_config is True:
                mul = 1.0
            else:
                mul = float(set_pod_resource_limits_config)
            if mul == 1.0:
                # For QoS purposes, we set the limit to match the request.
                deploy_vars['k8s_cpu_limit'] = round(cpus, 3)
                deploy_vars['k8s_memory_limit'] = round(mem, 3)
            else:
                deploy_vars['k8s_cpu_limit'] = round(k.cpus * mul, 3)
                deploy_vars['k8s_memory_limit'] = round(k.memory * mul, 3)
            if resources.disk_size_specified:
                deploy_vars['k8s_ephemeral_storage_limit'] = round(
                    disk_size * mul, 3)

        # Add backward compatibility template variables for GPUDirect variants
        deploy_vars['k8s_enable_gpudirect_tcpx'] = (
            network_type == KubernetesHighPerformanceNetworkType.GCP_TCPX)
        deploy_vars['k8s_enable_gpudirect_tcpxo'] = (
            network_type == KubernetesHighPerformanceNetworkType.GCP_TCPXO)
        rdma_enabled = (network_type ==
                        KubernetesHighPerformanceNetworkType.GCP_GPUDIRECT_RDMA)
        deploy_vars['k8s_enable_gpudirect_rdma'] = rdma_enabled
        if (rdma_enabled and metadata and 'instance_type' in metadata and
                metadata['instance_type'].startswith('a4')):
            deploy_vars['k8s_enable_gpudirect_rdma_a4'] = True
        else:
            deploy_vars['k8s_enable_gpudirect_rdma_a4'] = False

        deploy_vars['k8s_ipc_lock_capability'] = (
            network_type.requires_ipc_lock_capability())

        # Superseded by k8s_rdma_host_device_access, which is what the
        # template now gates the privileged container and the /dev/infiniband
        # hostPath on. Still published because it answers a different question
        # -- whether this is an OCI RoCE cluster at all, rather than how its
        # NICs are delivered -- which consumers outside this repo may read.
        deploy_vars['k8s_enable_oci_roce'] = oci_roce_enabled

        # User-specified APT mirror candidates for pod package installs.
        # None means unset (template uses built-in defaults); an empty list
        # explicitly disables fallback mirrors.
        deploy_vars['k8s_apt_mirrors'] = (
            skypilot_config.get_effective_region_config(
                cloud='kubernetes',
                region=context,
                keys=('apt_mirrors',),
                default_value=None,
                override_configs=resources.cluster_config_overrides))

        # Docker sidecar (DinD / BuildKit) support. Privileged
        # Docker-in-Docker (ALL) is admin-only (GHSA-4p22); BUILD (rootless
        # BuildKit) stays available to every task.
        self._refuse_untrusted_enable_docker(context,
                                             resources.cluster_config_overrides)
        raw_docker_cfg = skypilot_config.get_effective_region_config(
            cloud='kubernetes',
            region=context,
            keys=('enable_docker',),
            default_value=None,
            override_configs=resources.cluster_config_overrides)
        docker_cfg = kubernetes_utils.normalize_enable_docker_config(
            raw_docker_cfg)
        if docker_cfg is not None:
            docker_mode = docker_cfg.mode
            dind_defaults = kubernetes_utils.DOCKER_SIDECAR_DEFAULTS[
                kubernetes_utils.DockerMode.ALL]
            build_defaults = kubernetes_utils.DOCKER_SIDECAR_DEFAULTS[
                kubernetes_utils.DockerMode.BUILD]
            deploy_vars['k8s_enable_docker_all'] = (
                docker_mode == kubernetes_utils.DockerMode.ALL)
            deploy_vars['k8s_enable_docker_build'] = (
                docker_mode == kubernetes_utils.DockerMode.BUILD)
            deploy_vars['k8s_docker_dind_image'] = dind_defaults.image
            deploy_vars['k8s_docker_buildkit_image'] = build_defaults.image
            deploy_vars['k8s_docker_config_dict'] = docker_cfg.to_dict()
        else:
            deploy_vars['k8s_enable_docker_all'] = False
            deploy_vars['k8s_enable_docker_build'] = False
            deploy_vars['k8s_docker_config_dict'] = None

        return deploy_vars

    @staticmethod
    def _warn_on_disk_tier(resources: 'resources_lib.Resources'):
        if resources.disk_tier is not None:
            logger.info(f'{colorama.Style.DIM}Disk tier {resources.disk_tier} '
                        'is not supported by Kubernetes. '
                        'To add additional disk, use volumes.'
                        f'{colorama.Style.RESET_ALL}')

    def _get_feasible_launchable_resources(
        self, resources: 'resources_lib.Resources'
    ) -> 'resources_utils.FeasibleResources':
        # TODO(zhwu): This needs to be updated to return the correct region
        # (context) that has enough resources.
        self._warn_on_disk_tier(resources)
        fuzzy_candidate_list: List[str] = []
        unreachable_errors: List[Exception] = []
        if resources.instance_type is not None:
            assert resources.is_launchable(), resources
            regions = self.regions_with_offering(
                resources.instance_type,
                accelerators=resources.accelerators,
                use_spot=resources.use_spot,
                region=resources.region,
                zone=resources.zone,
                resources=resources,
                unreachable_errors=unreachable_errors)
            if not regions:
                return resources_utils.FeasibleResources(
                    [], [], None, unreachable_errors=unreachable_errors)
            resources = resources.copy(accelerators=None)
            # Unreachable contexts are kept even when another one fits: if
            # that one is blocked later, they may still fit.
            return resources_utils.FeasibleResources(
                [resources],
                fuzzy_candidate_list,
                None,
                unreachable_errors=unreachable_errors)

        def _make(instance_list):
            resource_list = []
            for instance_type in instance_list:
                r = resources.copy(
                    cloud=self.__class__(),
                    instance_type=instance_type,
                    accelerators=None,
                )
                resource_list.append(r)
            return resource_list

        # Currently, handle a filter on accelerators only.
        accelerators = resources.accelerators

        default_instance_type = Kubernetes.get_default_instance_type(
            cpus=resources.cpus,
            memory=resources.memory,
            disk_tier=resources.disk_tier,
            local_disk=resources.local_disk,
            region=resources.region,
            zone=resources.zone,
            use_spot=resources.use_spot,
            max_hourly_cost=resources.max_hourly_cost)

        if accelerators is None:
            # For CPU only clusters, need no special handling
            chosen_instance_type = default_instance_type
        else:
            assert len(accelerators) == 1, resources
            # GPUs requested - build instance type.
            acc_type, acc_count = list(accelerators.items())[0]
            # If acc_type contains spaces, return empty list since Kubernetes
            # does not support spaces in label values
            if ' ' in acc_type:
                return resources_utils.FeasibleResources([], [], None)

            # Parse into KubernetesInstanceType
            k8s_instance_type = (kubernetes_utils.KubernetesInstanceType.
                                 from_instance_type(default_instance_type))

            gpu_task_cpus = k8s_instance_type.cpus
            per_pod_acc_count = acc_count
            if kubernetes_utils.is_tpu_on_gke(acc_type):
                normalized, chips = kubernetes_utils.normalize_tpu_accelerator(
                    acc_type, acc_count)
                if normalized != acc_type and acc_count > 1:
                    # tpu-v6e-16 names one 16-chip slice; a count after it
                    # is ambiguous (use num_nodes for several slices).
                    return resources_utils.FeasibleResources(
                        [], [], f'{acc_type}:{acc_count} is not supported on '
                        f'Kubernetes: {acc_type} already names a slice of '
                        f'{chips} chips. Use num_nodes to request several '
                        'slices.')
                shape = kubernetes_utils.get_tpu_multi_host_shape(
                    acc_type, acc_count,
                    kubernetes_utils.multi_host_requested(
                        resources.accelerator_args))
                if shape is not None:
                    # A multi-host slice runs one pod per VM; size each pod
                    # for its VM's chips.
                    per_pod_acc_count = shape.chips_per_vm
            if resources.cpus is None:
                gpu_task_cpus = (
                    self._DEFAULT_NUM_VCPUS_WITH_GPU *
                    self._accelerator_share(acc_type, per_pod_acc_count))
            # Special handling to bump up memory multiplier for GPU instances
            gpu_task_memory = (float(resources.memory.strip('+')) if
                               resources.memory is not None else gpu_task_cpus *
                               self._DEFAULT_MEMORY_CPU_RATIO_WITH_GPU)
            chosen_instance_type = (
                kubernetes_utils.KubernetesInstanceType.from_resources(
                    gpu_task_cpus, gpu_task_memory, acc_count, acc_type).name)
        # Check the availability of the specified instance type in all contexts.
        available_regions = self.regions_with_offering(
            chosen_instance_type,
            accelerators=None,
            use_spot=resources.use_spot,
            region=resources.region,
            zone=resources.zone,
            resources=resources,
            unreachable_errors=unreachable_errors)
        if not available_regions:
            return resources_utils.FeasibleResources(
                [], [], None, unreachable_errors=unreachable_errors)
        # No fuzzy lists for Kubernetes
        # We don't set the resources returned with regions, because the
        # optimizer will further find the valid region (context) for the
        # resources.
        return resources_utils.FeasibleResources(
            _make([chosen_instance_type]), [],
            None,
            unreachable_errors=unreachable_errors)

    @classmethod
    def _check_single_context(cls, context: str) -> Tuple[bool, str]:
        """Check if the user has access credentials to a single SSH context."""

        def _red_color(str_to_format: str) -> str:
            return (f'{colorama.Fore.LIGHTRED_EX}'
                    f'{str_to_format}'
                    f'{colorama.Style.RESET_ALL}')

        def _dim_color(str_to_format: str) -> str:
            return (f'{colorama.Style.DIM}'
                    f'{str_to_format}'
                    f'{colorama.Style.RESET_ALL}')

        def _bright_green_color(str_to_format: str) -> str:
            return (f'{colorama.Fore.GREEN}'
                    f'{str_to_format}'
                    f'{colorama.Style.RESET_ALL}')

        try:
            check_result = kubernetes_utils.check_credentials(
                context, run_optional_checks=True, cloud=cls._REPR.lower())
            if check_result[0]:
                if check_result[1] is not None:
                    return True, (_bright_green_color('enabled.') +
                                  _dim_color(f' Note: {check_result[1]}'))
                else:
                    return True, _bright_green_color('enabled.')
            else:
                assert check_result[1] is not None
                return False, (_red_color('disabled.') +
                               _dim_color(f' Reason: {check_result[1]}'))
        except Exception as e:  # pylint: disable=broad-except
            return False, _red_color(str(e))

    @classmethod
    def _check_compute_credentials(
            cls) -> Tuple[bool, Optional[Union[str, Dict[str, str]]]]:
        """Checks if the user has access credentials to
        Kubernetes."""
        return cls.check_contexts_compute_credentials(None)

    @classmethod
    def check_contexts_compute_credentials(
        cls, contexts: Optional[List[str]]
    ) -> Tuple[bool, Optional[Union[str, Dict[str, str]]]]:
        """Checks compute access to `contexts`, or to every allowed context.

        Returns whether any checked context is usable, and a dict mapping each
        checked context to its status, or a string reason when the check
        cannot run. An empty `contexts` checks no context.
        """
        # Check for port forward dependencies
        logger.debug(f'Checking compute credentials for {cls.canonical_name()}')
        reasons = kubernetes_utils.check_port_forward_mode_dependencies(False)
        if reasons is not None:
            formatted = '\n'.join(
                [reasons[0]] +
                [f'{cls._INDENT_PREFIX}' + r for r in reasons[1:]])
            return (False, formatted)

        if contexts is None:
            # Test using python API
            try:
                contexts = cls.existing_allowed_contexts()
            except ImportError as e:
                return (False,
                        f'{common_utils.format_exception(e, use_bracket=True)}')
            if not contexts:
                if skypilot_config.loaded_config_path() is None:
                    check_skypilot_config_msg = ''
                else:
                    check_skypilot_config_msg = (
                        ' and check "allowed_contexts" in your '
                        f'{skypilot_config.loaded_config_path()} file.')
                return (False, 'No available context found in kubeconfig. '
                        'Check if you have a valid kubeconfig file' +
                        check_skypilot_config_msg)

        ctx2text = {}
        success = False
        for context in contexts:
            suc, text = cls._check_single_context(context)
            success = success or suc
            ctx2text[context] = text

        return success, ctx2text

    @classmethod
    def _format_credential_check_results(cls, hints: List[str],
                                         reasons: List[str]) -> str:
        """Format credential check results with hints and reasons.

        Args:
            hints: List of successful context check messages.
            reasons: List of failed context check reasons.

        Returns:
            A formatted string containing hints and by failure reasons.
        """
        message_parts = []
        if len(hints) == 1 and not reasons:
            return hints[0]
        if hints:
            message_parts.append(f'\n{cls._INDENT_PREFIX}  ' +
                                 f'\n{cls._INDENT_PREFIX}  '.join(hints))
        if reasons:
            if hints:
                message_parts.append('\n')
            message_parts.append(
                f'\n{cls._INDENT_PREFIX}Unavailable contexts (remove from '
                '"allowed_contexts" config if permanently unavailable): '
                f'\n{cls._INDENT_PREFIX}  ' +
                f'\n{cls._INDENT_PREFIX}  '.join(reasons))
        return ''.join(message_parts)

    def get_credential_file_mounts(self) -> Dict[str, str]:
        credential_paths = kubernetes_utils.get_kubeconfig_paths()
        if credential_paths:
            # For single kubeconfig path, keep the original path.
            kubeconfig_file = credential_paths[0]
            if len(credential_paths) > 1:
                # For multiple kubeconfig paths, merge them into a single file.
                # TODO(aylei): GC merged kubeconfig files.
                kubeconfig_file = tempfile.NamedTemporaryFile(
                    prefix='merged-kubeconfig-', suffix='.yaml',
                    delete=False).name
                subprocess.run(
                    'kubectl config view --flatten '
                    f'> {kubeconfig_file}',
                    shell=True,
                    check=True)
            if os.path.exists(kubeconfig_file):
                # convert auth plugin paths (e.g.: gke-gcloud-auth-plugin)
                kubeconfig_file = kubernetes_utils.format_kubeconfig_exec_auth_with_cache(kubeconfig_file)  # pylint: disable=line-too-long

            # Upload kubeconfig to the default path to avoid having to set
            # KUBECONFIG in the environment.
            return {kubernetes.DEFAULT_KUBECONFIG_PATH: kubeconfig_file}
        else:
            return {}

    def instance_type_exists(self, instance_type: str) -> bool:
        return kubernetes_utils.KubernetesInstanceType.is_valid_instance_type(
            instance_type)

    @classmethod
    def resolve_context(cls, name: str) -> str:
        """Resolves a context name or a display name to a context name.

        Returns `name` unchanged if it is a context name, or if it is not the
        display name of an allowed context. A name that is already a context
        name costs one read of the kubeconfig, so resolving a name twice
        (e.g. on the API server, then in the request's worker) is harmless.

        Raises:
            kubernetes_utils.AmbiguousContextDisplayNameError: a ValueError,
                if `name` is the display name of several allowed contexts.
        """
        context = kubernetes_utils.resolve_context_name(
            name, kubernetes_utils.get_all_kube_context_names(),
            lambda: Kubernetes.existing_allowed_contexts(silent=True))
        return name if context is None else context

    def validate_region_zone(self, region: Optional[str], zone: Optional[str]):
        if region == kubernetes.in_cluster_context_name():
            # If running incluster, we set region to IN_CLUSTER_REGION
            # since there is no context name available.
            return region, zone

        if region:
            # The region may be a display name set with
            # kubernetes.context_configs.<context>.display_name. Resolve it
            # here, so that only context names are stored.
            context = kubernetes_utils.resolve_context_name(
                region, kubernetes_utils.get_all_kube_context_names(),
                lambda: self.existing_allowed_contexts(silent=True))
            if context is None:
                allowed_contexts = self.existing_allowed_contexts(silent=True)
                display_names = kubernetes_utils.get_context_display_names()
                allowed_display_names = sorted({
                    display_names[ctx]
                    for ctx in allowed_contexts
                    if ctx in display_names
                })
                display_names_hint = ''
                if allowed_display_names:
                    display_names_hint = (
                        f'. Available display names: {allowed_display_names}')
                # List only the contexts this caller may use, not the whole
                # kubeconfig.
                raise ValueError(
                    f'Context {region} not found in kubeconfig. Kubernetes '
                    'only supports context names as regions. Available '
                    f'contexts: {allowed_contexts}{display_names_hint}')
            region = context
        if zone is not None:
            raise ValueError('Kubernetes support does not support setting zone.'
                             ' Cluster used is determined by the kubeconfig.')
        return region, zone

    @staticmethod
    def get_identity_from_context(context):
        # TODO (kyuds): remove `namespace` from the identity formation. The
        # issue with namespace is that it represents the default namespace of
        # the cluster, not necessarily the actual namespace the cluster was
        # launched on. We store the namespace in the provider config too
        # anyways. Therefore, if users launch a SkyPilot cluster on one
        # namespace and switches, then the a CloudUserIdentityError will
        # be raised. Currently, this is difficult as there is no good
        # forward compatibility mechanism (upgrade -> downgrade).
        if 'namespace' in context['context']:
            namespace = context['context']['namespace']
        else:
            namespace = kubernetes_utils.DEFAULT_NAMESPACE
        user = context['context']['user']
        cluster = context['context']['cluster']
        identity_str = f'{cluster}_{user}_{namespace}'
        return identity_str

    @classmethod
    def get_identity_from_context_name(cls,
                                       context: str) -> Optional[List[str]]:
        """Returns the user identity for a specific Kubernetes context.

        Args:
            context: The name of the Kubernetes context to get the
                identity for.

        Returns:
            None if the kubeconfig is not available, otherwise
            the identity for the given context.

        Raises:
            CloudUserIdentityError: If the context is not found in kubeconfig.
        """
        k8s = kubernetes.kubernetes
        err = f'Kubernetes context {context!r} not found in kubeconfig.'
        if context == kubernetes.in_cluster_context_name():
            if kubernetes_utils.is_incluster_config_available():
                return kubernetes.in_cluster_identity()
            raise exceptions.CloudUserIdentityError(err)
        try:
            all_contexts, _ = kubernetes.list_kube_config_contexts()
        except k8s.config.config_exception.ConfigException:
            raise exceptions.CloudUserIdentityError(err) from None
        context_map = {ctx['name']: ctx for ctx in all_contexts}
        if context not in context_map:
            raise exceptions.CloudUserIdentityError(err)
        return [cls.get_identity_from_context(context_map[context])]

    @classmethod
    def get_user_identities(cls) -> Optional[List[List[str]]]:
        identities = []
        k8s = kubernetes.kubernetes
        try:
            all_contexts, current_context = (
                kubernetes.list_kube_config_contexts())
        except k8s.config.config_exception.ConfigException:
            all_contexts = []
            current_context = None
        if current_context:
            # Add current context at the head of the list
            current_identity = [cls.get_identity_from_context(current_context)]
            identities.append(current_identity)
        for context in all_contexts:
            identity = [cls.get_identity_from_context(context)]
            identities.append(identity)
        if kubernetes_utils.is_incluster_config_available():
            identities.append(kubernetes.in_cluster_identity())
        return identities if identities else None

    @classmethod
    def is_volume_name_valid(cls,
                             volume_name: str) -> Tuple[bool, Optional[str]]:
        """Validates that the volume name is valid for this cloud.

        Follows Kubernetes DNS-1123 subdomain rules, with a shorter length
        cap: the name is also used as a pod spec.volumes[].name, which is an
        RFC 1123 *label*.
        - must be <= 63 characters (_MAX_VOLUME_NAME_LEN_LIMIT)
        - must match: '[a-z0-9]([-a-z0-9]*[a-z0-9])?(.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*' # pylint: disable=line-too-long
        """
        # Max length per DNS-1123 subdomain
        if len(volume_name) > cls._MAX_VOLUME_NAME_LEN_LIMIT:
            return (False, f'Volume name exceeds the maximum length of '
                    f'{cls._MAX_VOLUME_NAME_LEN_LIMIT} characters '
                    '(DNS-1123 subdomain).')

        # DNS-1123 label: [a-z0-9]([-a-z0-9]*[a-z0-9])?
        label = r'[a-z0-9]([-a-z0-9]*[a-z0-9])?'
        # DNS-1123 subdomain: label(\.-separated label)*
        subdomain_pattern = rf'^{label}(\.{label})*$'
        if re.fullmatch(subdomain_pattern, volume_name) is None:
            return (False, 'Volume name must be a valid DNS-1123 subdomain: '
                    'lowercase alphanumeric, "-", and "."; start/end with '
                    'alphanumeric.')
        return True, None

    @classmethod
    def is_label_valid(cls, label_key: str,
                       label_value: str) -> Tuple[bool, Optional[str]]:
        # Kubernetes labels can be of the format <domain>/<key>: <value>
        key_regex = re.compile(
            # Look-ahead to ensure proper domain formatting up to a slash
            r'^(?:(?=[a-z0-9]([-a-z0-9.]*[a-z0-9])?\/)'
            # Match domain: starts and ends with alphanum up to 253 chars
            # including a slash in the domain.
            r'[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?\/)?'
            # Match key: starts and ends with alphanum, upto to 63 chars.
            r'[a-z0-9]([-a-z0-9_.]{0,61}[a-z0-9])?$')
        value_regex = re.compile(
            r'^([a-zA-Z0-9]([-a-zA-Z0-9_.]{0,61}[a-zA-Z0-9])?)?$')
        key_valid = bool(key_regex.match(label_key))
        value_valid = bool(value_regex.match(label_value))
        error_msg = None
        condition_msg = ('Value must consist of alphanumeric characters or '
                         '\'-\', \'_\', \'.\', and must be no more than 63 '
                         'characters in length.')
        if not key_valid:
            error_msg = (f'Invalid label key {label_key} for Kubernetes. '
                         f'{condition_msg}')
        if not value_valid:
            error_msg = (f'Invalid label value {label_value} for Kubernetes. '
                         f'{condition_msg}')
        if not key_valid or not value_valid:
            return False, error_msg
        return True, None

    @classmethod
    def expand_infras(cls) -> List[str]:
        return [
            f'{cls.canonical_name()}/{c}'
            for c in cls.existing_allowed_contexts(silent=True)
        ]

    @classmethod
    def _resolve_rdma_mode(
        cls, context: str, oci_roce_enabled: bool
    ) -> Optional[kubernetes_enums.KubernetesRdmaMode]:
        """How RDMA NICs reach pods on this context, or None for the default.

        Unset keeps the historical behavior, so this is additive: only a
        context that declares a mode sees any change.

        Scoped to the one network type whose NIC delivery it describes,
        matching how every other per-cloud NIC injection is gated (AWS EFA,
        CoreWeave and Together). A tenant-wide ``kubernetes.rdma`` therefore
        applies only where it is meaningful instead of failing launches on the
        rest of a mixed fleet -- and silently, since a fleet-wide default
        landing on a cluster it does not describe is the intended case, not a
        problem to report on every launch. The mechanism itself -- an SR-IOV
        device plugin plus Multus -- is not OCI-specific, so widening this is
        moving the check below.
        """
        if not oci_roce_enabled:
            return None
        mode = skypilot_config.get_effective_region_config(
            cloud=cls._REPR.lower(),
            region=context,
            keys=('rdma', 'mode'),
            default_value=None)
        if mode is None:
            return None
        return kubernetes_enums.KubernetesRdmaMode(mode.lower())

    @staticmethod
    def _derive_rdma_nic_count(context: str, resource: str,
                               k8s_acc_label_key: Optional[str],
                               k8s_acc_label_values: Optional[List[str]],
                               k8s_resource_key: Optional[str],
                               acc_count: Optional[int]) -> Optional[int]:
        """How many RDMA NICs to request, proportional to the GPUs requested.

        Read off a node that both advertises ``resource`` and could host the
        request, rather than whichever node happened to match the network-type
        label first -- a drained node advertises neither. Matching the
        accelerator label *value*, not just its key, matters on a cluster where
        several GPU shapes share a key: the VF-per-GPU ratio differs per shape,
        so reading it off a shape the pod's node affinity excludes would
        under-request VFs and silently lose bandwidth. The values are raw node
        label strings, not canonical accelerator names, which is what makes
        comparing them against a node's own label correct. Returns None when no
        such node exists, leaving the caller to fail with an actionable error
        instead of guessing a count: over-requesting merely leaves the pod
        unschedulable, but under-requesting yields a pod that runs with fewer
        NICs than intended and silently loses bandwidth.

        Proportional rather than 1:1 because the ratio is a property of the
        shape: dual-port shapes advertise two VFs per GPU.
        """
        if not acc_count or not k8s_acc_label_key or not k8s_resource_key:
            return None
        # Deliberately not swallowing a failure to list nodes: the caller
        # reports None as "no node advertises this resource", which would be a
        # misleading diagnosis for an API or permission error.
        nodes = kubernetes_utils.get_kubernetes_nodes(context=context,
                                                      consistency=reads.CACHED)
        for node in nodes:
            allocatable = node.status.allocatable or {}
            labels = node.metadata.labels or {}
            if (k8s_acc_label_key not in labels or
                    k8s_resource_key not in allocatable or
                    resource not in allocatable):
                continue
            # Same node set the pod's affinity pins to.
            if (k8s_acc_label_values is not None and
                    labels[k8s_acc_label_key] not in k8s_acc_label_values):
                continue
            try:
                node_gpu_count = int(allocatable[k8s_resource_key])
                node_nic_count = int(allocatable[resource])
            except (TypeError, ValueError):
                continue
            if node_gpu_count < acc_count or node_nic_count <= 0:
                continue
            return max(
                1,
                min(math.floor(acc_count / node_gpu_count * node_nic_count),
                    node_nic_count))
        return None

    @staticmethod
    def _derive_efa_count_from_catalog(acc_type: str,
                                       acc_count: int) -> Optional[int]:
        """EFA interfaces to request for ``acc_type:acc_count``, or None.

        Delegates to the AWS instance-type catalog, which sizes from the lowest
        EFA-per-accelerator ratio among the variants that can host the request
        -- so the count is satisfiable on whatever variant a cold cluster's
        autoscaler provisions and never strands GPUs. Returns None -- leaving
        EFA unset, i.e. today's behavior -- whenever the catalog can't answer
        (no MaximumEfaInterfaces column yet, or no hosting-capable variant).
        Generic and autoscaler-agnostic.
        """
        # Local import: keeps the AWS-specific catalog off non-AWS import paths.
        # pylint: disable-next=import-outside-toplevel
        from sky.catalog import aws_catalog
        try:
            return aws_catalog.get_efa_count_for_accelerator(
                acc_type, acc_count)
        except (ValueError, KeyError, ImportError):
            # Any catalog miss/parse issue -> degrade to no EFA (today's path).
            return None

    @staticmethod
    def _detect_together_ib_resource_key(nodes: List[Any]) -> str:
        """InfiniBand resource the Together AI nodes advertise.

        A Together cluster runs either the SR-IOV device plugin
        (``nvidia.com/rdma_ib``) or the RDMA shared device plugin
        (``rdma/infiniband``); clusters created since the shared plugin became
        the default advertise only the latter, so a hard-coded
        ``nvidia.com/rdma_ib`` request leaves the pod Pending. Prefers the
        SR-IOV resource whenever a node advertises it, which keeps today's
        request on existing clusters, and falls back to it when no node
        advertises either (e.g. no GPU node is up yet).
        """
        saw_shared = False
        for node in nodes:
            allocatable = getattr(node.status, 'allocatable', None) or {}
            if TOGETHER_SRIOV_IB_RESOURCE_KEY in allocatable:
                return TOGETHER_SRIOV_IB_RESOURCE_KEY
            if TOGETHER_SHARED_IB_RESOURCE_KEY in allocatable:
                saw_shared = True
        if saw_shared:
            return TOGETHER_SHARED_IB_RESOURCE_KEY
        return TOGETHER_SRIOV_IB_RESOURCE_KEY

    @classmethod
    def _detect_network_type(
        cls,
        context: str,
        network_tier: Optional['resources_utils.NetworkTier'] = None,
        k8s_acc_label_key: Optional[str] = None,
        k8s_resource_key: Optional[str] = None,
        acc_count: Optional[int] = None,
        acc_type: Optional[str] = None,
        k8s_acc_label_values: Optional[List[str]] = None,
    ) -> Tuple[KubernetesHighPerformanceNetworkType, Optional[Dict[str, Any]]]:
        """Detect the type of Kubernetes network based on node labels.

        Args:
            context: The Kubernetes context to check.
            network_tier: The network tier requested. If None or not BEST,
                         returns NONE (no high-performance networking).
            k8s_acc_label_key: The key of the Kubernetes accelerator label.
            k8s_resource_key: The key of the Kubernetes resource.
            acc_count: The number of accelerators requested.
            acc_type: The accelerator type requested (e.g. 'H100'). Used to
                derive the EFA interface count on AWS scale-from-zero clusters
                where no GPU+EFA node is running to scan.
            k8s_acc_label_values: The accelerator label values the pod's
                required node affinity pins to. A warm node whose label value
                is not one of them can never host the pod, so it is not used
                to size EFA.

        Returns:
            A tuple of (network_type, metadata).
            - network_type: The detected high-performance network type
            - metadata: Optional dict with cloud-specific info
              (e.g., {'instance_type': str, 'efa_count': int}, or
              {'ib_resource_key': str} for Together AI)
        """
        # If network_tier is None or not BEST, return NONE
        if (network_tier is None or
                network_tier != resources_utils.NetworkTier.BEST):
            return KubernetesHighPerformanceNetworkType.NONE, None

        # Whether we saw at least one AWS node (even a non-GPU system node).
        # AWS EKS nodes always carry the cloud-provider/topology labels below,
        # so this stays True on a scale-from-zero cluster where only system
        # nodes are up -- letting the fallback below still derive an EFA count.
        saw_aws_efa_node = False

        try:
            nodes = kubernetes_utils.get_kubernetes_nodes(
                context=context, consistency=reads.CACHED)
            for node in nodes:
                if node.metadata.labels:
                    # Check for Nebius clusters
                    for label_key, _ in node.metadata.labels.items():
                        if label_key.startswith('nebius.com/'):
                            return (KubernetesHighPerformanceNetworkType.NEBIUS,
                                    None)
                        if label_key.startswith('ib.coreweave.cloud/'):
                            return (
                                KubernetesHighPerformanceNetworkType.COREWEAVE,
                                None)
                        if label_key.startswith('node-role.together.ai/'):
                            return (
                                KubernetesHighPerformanceNetworkType.TOGETHER, {
                                    'ib_resource_key':
                                        cls._detect_together_ib_resource_key(
                                            nodes)
                                })
                        # OCI OKE bare-metal GPU nodes provisioned in a
                        # dedicated RDMA capacity pool. The `rdma.*` label
                        # family is only set on RoCE-capable nodes; matching
                        # broader `oci.oraclecloud.com/` would false-positive
                        # on non-RDMA OCI nodes.
                        if label_key.startswith('oci.oraclecloud.com/rdma.'):
                            return (
                                KubernetesHighPerformanceNetworkType.OCI_ROCE,
                                None)
                        if label_key.startswith(
                            ('k8s.io/cloud-provider-aws', 'topology.k8s.aws',
                             'topology.ebs.csi.aws.com')):
                            network_type = (
                                KubernetesHighPerformanceNetworkType.AWS_EFA)
                            saw_aws_efa_node = True
                            metadata: Optional[Dict[str, Any]] = None
                            # Only check for AWS EFA count if GPU is specified
                            if (not k8s_acc_label_key or not k8s_resource_key or
                                    not acc_count):
                                return (network_type, metadata)
                            if (k8s_acc_label_key not in node.metadata.labels or
                                    k8s_resource_key
                                    not in node.status.allocatable or
                                    int(node.status.
                                        allocatable[k8s_resource_key]) <
                                    acc_count):
                                continue
                            # Same node set the pod's affinity pins to: the
                            # label key alone doesn't mean the node runs the
                            # requested accelerator, so an L4:8 request with a
                            # warm p5 would otherwise derive 32 EFA interfaces
                            # for a pod that can never land there.
                            if (k8s_acc_label_values is not None and
                                    node.metadata.labels[k8s_acc_label_key]
                                    not in k8s_acc_label_values):
                                continue
                            # Calculate EFA count proportionally
                            if AWS_EFA_RESOURCE_KEY in node.status.allocatable:
                                node_gpu_count = int(
                                    node.status.allocatable[k8s_resource_key])
                                node_efa_count = int(
                                    node.status.
                                    allocatable[AWS_EFA_RESOURCE_KEY])
                                if node_efa_count > 0:
                                    # Proportional allocation:
                                    # user_gpu / node_gpu * node_efa
                                    calculated_efa = math.floor(acc_count /
                                                                node_gpu_count *
                                                                node_efa_count)
                                    efa_count = max(
                                        1, min(calculated_efa, node_efa_count))
                                    metadata = {'efa_count': efa_count}
                                    return (network_type, metadata)
                            # No EFA available, but it's an AWS node
                            return (network_type, metadata)

                    # Check for GKE clusters with specific GPUDirect variants
                    machine_family = node.metadata.labels.get(
                        'cloud.google.com/machine-family', '')
                    instance_type = node.metadata.labels.get(
                        'node.kubernetes.io/instance-type', '')
                    gke_accelerator = node.metadata.labels.get(
                        'cloud.google.com/gke-accelerator', '')

                    # Check if this is a GKE cluster with A3/A4 machine family
                    if machine_family in ['a3', 'a4']:
                        # Check instance type to determine specific GPUDirect
                        # variant
                        if 'a3-highgpu-8g' in instance_type:
                            return (
                                KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                                    'instance_type': 'a3-highgpu-8g'
                                })
                        elif 'a3-edgegpu-8g' in instance_type:
                            return (
                                KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                                    'instance_type': 'a3-edgegpu-8g'
                                })
                        elif 'a3-megagpu-8g' in instance_type:
                            return (
                                KubernetesHighPerformanceNetworkType.GCP_TCPXO,
                                {
                                    'instance_type': 'a3-megagpu-8g'
                                })
                        elif 'a4-highgpu-8g' in instance_type:
                            return (KubernetesHighPerformanceNetworkType.
                                    GCP_GPUDIRECT_RDMA, {
                                        'instance_type': 'a4-highgpu-8g'
                                    })
                        elif 'a3-ultragpu-8g' in instance_type:
                            return (KubernetesHighPerformanceNetworkType.
                                    GCP_GPUDIRECT_RDMA, {
                                        'instance_type': 'a3-ultragpu-8g'
                                    })
                        # Generic A3/A4 detection as fallback
                        elif machine_family == 'a4':
                            return (KubernetesHighPerformanceNetworkType.
                                    GCP_GPUDIRECT_RDMA, {
                                        'instance_type': 'a4'
                                    })

                    # Fallback: Check for GPU Direct TCPX capable instance
                    # types with high-perf GPUs
                    is_gpu_direct_tcpx_instance = (
                        instance_type
                        in gcp_constants.GPU_DIRECT_TCPX_INSTANCE_TYPES)
                    has_high_perf_gpu = ('nvidia-h100' in gke_accelerator or
                                         'nvidia-h200' in gke_accelerator or
                                         'nvidia-b200' in gke_accelerator)

                    if is_gpu_direct_tcpx_instance and has_high_perf_gpu:
                        # Default to TCPX if we can't determine the specific
                        # variant
                        return (KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                            'instance_type': instance_type
                        })

        except exceptions.KubeAPIUnreachableError:
            # If we can't reach the cluster, assume no high perf networking
            pass

        # Autoscaler configured for this context (karpenter/generic/gke), or
        # None on a static cluster. Both cold-start fallbacks below require it:
        # on a cluster that can't scale up a GPU node, deriving a count would
        # request a fabric for a pod that can never be scheduled -- it would
        # just pend to provision_timeout.
        autoscaler_type = skypilot_config.get_effective_region_config(
            cloud=cls._REPR.lower(),
            region=context,
            keys=('autoscaler',),
            default_value=None)

        # AWS EFA scale-from-zero fallback: the node scan above can only read an
        # EFA count off an already-running GPU+EFA node. On a cold cluster
        # (Karpenter / cluster-autoscaler at min=0) it finds none, so derive the
        # count from the requested accelerator via the instance-type catalog --
        # otherwise network_tier: best omits the EFA request and NCCL silently
        # falls back to TCP. Mirrors the GKE machine-type fallback below. Gated
        # on having seen an AWS node (any EKS node carries the cloud-provider
        # labels, even a system node) and on an autoscaler being configured, so
        # it never fires on non-AWS or static clusters. Degrades to today's
        # behavior (no EFA metadata) whenever the catalog can't answer -- e.g. a
        # hosted catalog predating the MaximumEfaInterfaces column, or an
        # accelerator/instance it can't resolve -- rather than reporting an EFA
        # fabric it can't size.
        if (saw_aws_efa_node and autoscaler_type is not None and
                acc_type is not None and acc_count):
            derived_efa = cls._derive_efa_count_from_catalog(
                acc_type, acc_count)
            if derived_efa is not None:
                return (KubernetesHighPerformanceNetworkType.AWS_EFA, {
                    'efa_count': derived_efa
                })

        # GKE machine-type cold-start fallback: check autoscaling node pools for
        # high-perf-networking machine types.
        if (autoscaler_type !=
                kubernetes_enums.KubernetesAutoscalerType.GKE.value):
            return KubernetesHighPerformanceNetworkType.NONE, None
        autoscaler = kubernetes_utils.get_autoscaler(
            kubernetes_enums.KubernetesAutoscalerType(autoscaler_type))
        logger.debug(f'{context} has autoscaler of type: {autoscaler_type}')
        machine_types = autoscaler.get_available_machine_types(context)
        # Check if any machine type supports high perf networking for GKE.
        if 'a3-highgpu-8g' in machine_types:
            return (KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-highgpu-8g'
            })
        elif 'a3-edgegpu-8g' in machine_types:
            return (KubernetesHighPerformanceNetworkType.GCP_TCPX, {
                'instance_type': 'a3-edgegpu-8g'
            })
        elif 'a3-megagpu-8g' in machine_types:
            return (KubernetesHighPerformanceNetworkType.GCP_TCPXO, {
                'instance_type': 'a3-megagpu-8g'
            })
        elif 'a4-highgpu-8g' in machine_types:
            return (KubernetesHighPerformanceNetworkType.GCP_GPUDIRECT_RDMA, {
                'instance_type': 'a4-highgpu-8g'
            })
        elif 'a3-ultragpu-8g' in machine_types:
            return (KubernetesHighPerformanceNetworkType.GCP_GPUDIRECT_RDMA, {
                'instance_type': 'a3-ultragpu-8g'
            })

        return KubernetesHighPerformanceNetworkType.NONE, None
