"""Kubernetes utilities for SkyPilot."""
import collections
import copy
import dataclasses
import datetime
import enum
import functools
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import typing
from typing import (Any, Callable, Dict, FrozenSet, Iterable, Iterator, List,
                    Literal, Optional, Set, Tuple, Union)

from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import common as adaptors_common
from sky.adaptors import gcp
from sky.adaptors import kubernetes
from sky.provision import constants as provision_constants
from sky.provision.kubernetes import api_errors
from sky.provision.kubernetes import constants as kubernetes_constants
from sky.provision.kubernetes import network_utils
from sky.provision.kubernetes import reads
from sky.skylet import constants
from sky.utils import annotations
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import env_options
from sky.utils import gpu_names
from sky.utils import infra_utils
from sky.utils import kubernetes_enums
from sky.utils import plugin_extensions
from sky.utils import schemas
from sky.utils import status_lib
from sky.utils import timeline
from sky.utils import ux_utils
from sky.utils import yaml_utils

if typing.TYPE_CHECKING:
    from dateutil import parser as dateutil_parser
    import jinja2
    from kubernetes.client import models as kubernetes_models
    import yaml

    from sky import backends
    from sky import resources as resources_lib
else:
    jinja2 = adaptors_common.LazyImport('jinja2')
    yaml = adaptors_common.LazyImport('yaml')
    dateutil_parser = adaptors_common.LazyImport('dateutil.parser')
    kubernetes_models = adaptors_common.LazyImport('kubernetes.client.models')

# Please be careful when changing this.
# When mounting, Kubernetes changes the ownership of the parent directory
# to root:root.
# See https://stackoverflow.com/questions/50818029/mounted-folder-created-as-root-instead-of-current-user-in-docker/50820023#50820023.  # pylint: disable=line-too-long
HIGH_AVAILABILITY_DEPLOYMENT_VOLUME_MOUNT_NAME = 'sky-data'
DEFAULT_HOME_DIRECTORY = '/home/sky'
# Path where the persistent volume for HA controller is mounted.
# TODO(andy): Consider using dedicated path like `/var/skypilot`
# and store all data that needs to be persisted in future.
HIGH_AVAILABILITY_DEPLOYMENT_VOLUME_MOUNT_PATH = DEFAULT_HOME_DIRECTORY


class KubernetesHighPerformanceNetworkType(enum.Enum):
    """Enum for different Kubernetes cluster types with high performance
    network configurations.

    This enum defines cluster types that support optimized networking for
    distributed ML workloads:
    - GCP_TCPX: GKE clusters with GPUDirect-TCPX support
      (A3 High instances: a3-highgpu-8g)
    - GCP_TCPXO: GKE clusters with GPUDirect-TCPXO support
      (A3 Mega instances: a3-megagpu-8g)
    - GCP_GPUDIRECT_RDMA: GKE clusters with GPUDirect-RDMA support
      (A4/A3 Ultra instances)
    - NEBIUS: Nebius clusters with InfiniBand support for high-throughput,
      low-latency networking
    - COREWEAVE: CoreWeave clusters with InfiniBand support.
    - TOGETHER: Together AI clusters with InfiniBand support for
      high-throughput, low-latency networking
    - AWS_EFA: AWS EKS/HyperPod clusters with Elastic Fabric Adapter (EFA)
      support for high-performance inter-node communication
    - OCI_ROCE: Oracle OKE clusters on bare-metal GPU shapes
      (BM.GPU.*.8) with RoCEv2 over Mellanox ConnectX, provisioned via
      dedicated RDMA capacity pools
    - NONE: Standard clusters without specialized networking optimizations

    The network configurations align with corresponding VM-based
    implementations:
    - GCP settings match
      sky.provision.gcp.constants.GPU_DIRECT_TCPX_SPECIFIC_OPTIONS
    - Nebius settings match the InfiniBand configuration used in Nebius VMs
    - AWS EFA settings match the EFA configuration used in AWS VMs
    - OCI settings match the RoCE configuration used in OCI bare-metal
      GPU shapes (per oracle-quickstart/oci-hpc-oke reference manifests)
    """

    GCP_TCPX = 'gcp_tcpx'
    GCP_TCPXO = 'gcp_tcpxo'
    GCP_GPUDIRECT_RDMA = 'gcp_gpudirect_rdma'
    NEBIUS = 'nebius'
    COREWEAVE = 'coreweave'
    TOGETHER = 'together'
    AWS_EFA = 'aws_efa'
    OCI_ROCE = 'oci_roce'
    NONE = 'none'

    def get_network_env_vars(self) -> Dict[str, str]:
        """Get network environment variables for this cluster type.

        For OCI this is the generic RoCE profile; `oci_nccl.get_env_vars`
        replaces its NCCL keys with the node shape's own set when it knows one.
        """
        if self == KubernetesHighPerformanceNetworkType.NEBIUS:
            # Nebius cluster with InfiniBand - use InfiniBand optimizations
            return {
                'NCCL_IB_HCA': 'mlx5',
                'UCX_NET_DEVICES': ('mlx5_0:1,mlx5_1:1,mlx5_2:1,mlx5_3:1,'
                                    'mlx5_4:1,mlx5_5:1,mlx5_6:1,mlx5_7:1')
            }
        elif self == KubernetesHighPerformanceNetworkType.TOGETHER:
            # Together AI cluster with InfiniBand - use InfiniBand optimizations
            return {
                'NCCL_IB_HCA': 'mlx5',
                'UCX_NET_DEVICES': ('mlx5_0:1,mlx5_1:1,mlx5_2:1,mlx5_3:1,'
                                    'mlx5_4:1,mlx5_5:1,mlx5_6:1,mlx5_7:1')
            }
        elif self == KubernetesHighPerformanceNetworkType.COREWEAVE:
            return {
                'NCCL_SOCKET_IFNAME': 'eth0',
                'NCCL_IB_HCA': 'ibp',
                # Restrict UCX to TCP to avoid unneccsary errors. NCCL doesn't use UCX
                'UCX_TLS': 'tcp',
                'UCX_NET_DEVICES': 'eth0',
            }
        elif self == KubernetesHighPerformanceNetworkType.AWS_EFA:
            return {
                'FI_PROVIDER': 'efa',
            }
        elif self == KubernetesHighPerformanceNetworkType.OCI_ROCE:
            # Generic RoCEv2 profile for OCI bare-metal GPU shapes, used when
            # the node shape is unknown or has no Oracle parameter set.
            return {
                # Prefix match: every mlx5 device on the node.
                'NCCL_IB_HCA': 'mlx5',
                # RoCEv2 GID index. Fixed on OCI's bare-metal GPU images.
                'NCCL_IB_GID_INDEX': '3',
                # DSCP for OCI's lossless RoCE fabric (PFC class).
                'NCCL_IB_TC': '41',
                # OCI BM.GPU shapes use legacy eth* naming; primary NIC
                # is eth0 even under hostNetwork: true.
                'NCCL_SOCKET_IFNAME': 'eth0',
                # UCX only, not NCCL: keeps an mpirun launcher's MPI traffic
                # (`-mca pml ucx`) on TCP over the primary NIC, as Oracle's
                # NCCL-test manifests do. UCX data paths such as NIXL should
                # override these through task `envs:`.
                'UCX_TLS': 'tcp',
                'UCX_NET_DEVICES': 'eth0',
            }
        else:
            # GCP clusters and generic clusters - environment variables are
            # handled directly in the template
            return {}

    def supports_high_performance_networking(self) -> bool:
        """Check if this cluster type supports high performance networking."""
        return self is not KubernetesHighPerformanceNetworkType.NONE

    def supports_gpu_direct(self) -> bool:
        """Check if this cluster type supports GPUDirect networking."""
        return self in (KubernetesHighPerformanceNetworkType.GCP_TCPX,
                        KubernetesHighPerformanceNetworkType.GCP_TCPXO,
                        KubernetesHighPerformanceNetworkType.GCP_GPUDIRECT_RDMA)

    def requires_ipc_lock_capability(self) -> bool:
        """Check if this cluster type requires IPC_LOCK capability."""
        return self.supports_high_performance_networking()

    def requires_tcpxo_daemon(self) -> bool:
        """Check if this cluster type requires TCPXO daemon."""
        return self == KubernetesHighPerformanceNetworkType.GCP_TCPXO


# TODO(romilb): Move constants to constants.py
DEFAULT_NAMESPACE = 'default'

DEFAULT_SERVICE_ACCOUNT_NAME = 'skypilot-service-account'
# Controller clusters provision other clusters, so they need permissions no
# pod running user code should hold. They get their own account; the name
# above stays with workload pods, because operator-written policy (quotas,
# admission rules, their own RoleBindings) references it by string.
CONTROLLER_SERVICE_ACCOUNT_NAME = 'skypilot-controller-service-account'
# Service accounts SkyPilot creates and reconciles itself.
MANAGED_SERVICE_ACCOUNT_NAMES = (DEFAULT_SERVICE_ACCOUNT_NAME,
                                 CONTROLLER_SERVICE_ACCOUNT_NAME)

MEMORY_SIZE_UNITS = {
    'm': 0.001,
    'B': 1,
    'K': 2**10,
    'M': 2**20,
    'G': 2**30,
    'T': 2**40,
    'P': 2**50,
}

# The resource keys used by Kubernetes to track NVIDIA GPUs and Google TPUs on
# nodes. These keys are typically used in the node's status.allocatable
# or status.capacity fields to indicate the available resources on the node.
SUPPORTED_GPU_RESOURCE_KEYS = {'amd': 'amd.com/gpu', 'nvidia': 'nvidia.com/gpu'}
TPU_RESOURCE_KEY = 'google.com/tpu'
# AWS Neuron (Trainium/Inferentia) is advertised by the Neuron k8s device
# plugin under this resource key.
NEURON_RESOURCE_KEY = 'aws.amazon.com/neuron'
# AWS Neuron accelerator names, lowercased for case-insensitive matching
# (see is_neuron_accelerator).
NEURON_ACCELERATORS = {'trainium', 'trainium2', 'inferentia', 'inferentia2'}

NO_ACCELERATOR_HELP_MESSAGE = (
    'If your cluster contains GPUs or TPUs, make sure '
    f'one of {SUPPORTED_GPU_RESOURCE_KEYS["amd"]}, '
    f'{SUPPORTED_GPU_RESOURCE_KEYS["nvidia"]} or '
    f'{TPU_RESOURCE_KEY} resource is available '
    'on the nodes and the node labels for identifying GPUs/TPUs '
    '(e.g., skypilot.co/accelerator) are setup correctly. ')

KUBERNETES_AUTOSCALER_NOTE = (
    'Note: Kubernetes cluster autoscaling is enabled. '
    'All GPUs that can be provisioned may not be listed '
    'here. Refer to your autoscaler\'s node pool '
    'configuration to see the list of supported GPUs.')

# TODO(romilb): Add links to docs for configuration instructions when ready.
ENDPOINTS_DEBUG_MESSAGE = ('Additionally, make sure your {endpoint_type} '
                           'is configured correctly. '
                           '\nTo debug, run: {debug_cmd}')

KIND_CONTEXT_NAME = 'kind-skypilot'  # Context name used by sky local up

# Port-forward proxy command constants
PORT_FORWARD_PROXY_CMD_TEMPLATE = 'kubernetes-port-forward-proxy-command.sh'
# We add a version suffix to the port-forward proxy command to ensure backward
# compatibility and avoid overwriting the older version.
#
# v4 reads a hostNetwork pod's sshd port off the pod spec instead of the
# cluster's ray-ports ConfigMap. The bump is load-bearing, not cosmetic: this
# script lives at ONE path per user and is re-copied on every auth setup, so
# without it, upgrading and launching any Kubernetes cluster would replace the
# script that every *pre-existing* hostNetwork cluster's stored
# ssh_proxy_command points at. Those clusters' pods declare no ports, so the
# new lookup finds nothing and SSH would fall back to 22 -- the node's own
# sshd. Keeping v3 on disk leaves them on the script that still reads the
# ConfigMap they did publish to.
#
# INVARIANT, new as of v4: versions may now read *different sources* for the
# same value. Earlier bumps changed the script while every version still read
# the same place, so re-deriving an existing cluster's proxy command with
# current code was harmless. It is not any more -- handing an existing
# cluster a v4 script points it at a pod spec that declares no ports. A
# stored ssh_proxy_command must never be re-derived for a cluster that
# already exists; it is written once, at provisioning.
PORT_FORWARD_PROXY_CMD_VERSION = 4
PORT_FORWARD_PROXY_CMD_PATH = ('~/.sky/kubernetes-port-forward-proxy-command-'
                               f'v{PORT_FORWARD_PROXY_CMD_VERSION}.sh')

# Mapping used to get generation for TPU accelerator name.
# https://cloud.google.com/kubernetes-engine/docs/how-to/tpus#run
GKE_TPU_ACCELERATOR_TO_GENERATION = {
    'tpu-v4-podslice': 'v4',
    # Only Single-host v5e TPU configurations are allowed.
    'tpu-v5-lite-device': 'v5e',
    # Multi-host compatible v5e TPU configurations allowed.
    'tpu-v5-lite-podslice': 'v5e',
    'tpu-v5p-slice': 'v5p',
    'tpu-v6e-slice': 'v6e',
    # Ironwood. Requested as `tpu7x:<chips>`; there is no `tpu7x-<N>` name,
    # because Google's own `tpu7x-<N>` names count TensorCores (two per chip).
    'tpu7x': 'v7x',
}

POD_STATUSES = {
    'Pending', 'Running', 'Succeeded', 'Failed', 'Unknown', 'Terminating'
}
# Phases of the pods whose requests count as allocated on their node.
_ALLOCATING_POD_PHASES = ('Running', 'Pending')
AUTODOWN_ANNOTATION_KEY = 'skypilot.co/autodown'
IDLE_MINUTES_TO_AUTOSTOP_ANNOTATION_KEY = (
    'skypilot.co/idle_minutes_to_autostop')
ANNOTATIONS_POD_NOT_FOUND_ERROR_MSG = ('Pod {pod_name} not found in namespace '
                                       '{namespace} while trying to {action} '
                                       'an annotation {annotation}.')

logger = sky_logging.init_logger(__name__)

# Default retry settings for Kubernetes API calls
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_INTERVAL_SECONDS = 1

# Annotations Kubernetes uses to mark the cluster's default StorageClass.
DEFAULT_STORAGE_CLASS_ANNOTATION = (
    'storageclass.kubernetes.io/is-default-class')
DEFAULT_STORAGE_CLASS_ANNOTATION_LEGACY = (
    'storageclass.beta.kubernetes.io/is-default-class')


def is_truthy_annotation(value: Any) -> bool:
    """Returns True for the values K8s admission treats as truthy.

    Matches Go's `strconv.ParseBool` semantics, which K8s uses for
    boolean-valued annotations: accepts 'true' / 'True' / 'TRUE' / '1' /
    't' / 'T'. Strict equality on the string `'true'` misses capitalized
    variants that some Helm charts emit in the wild.
    """
    if value is None:
        return False
    return str(value).lower() in ('true', '1', 't')


def is_default_storage_class(sc: Any) -> bool:
    """True if the StorageClass object is annotated as the cluster default.

    Accepts both the current annotation
    (`storageclass.kubernetes.io/is-default-class`) and the legacy beta
    annotation. Robust to missing metadata/annotations.

    Args:
        sc: A Kubernetes V1StorageClass (or duck-typed equivalent).
    """
    metadata = getattr(sc, 'metadata', None)
    sc_annotations = (getattr(metadata, 'annotations', None)
                      if metadata else None)
    if not sc_annotations:
        return False
    return (is_truthy_annotation(
        sc_annotations.get(DEFAULT_STORAGE_CLASS_ANNOTATION)) or
            is_truthy_annotation(
                sc_annotations.get(DEFAULT_STORAGE_CLASS_ANNOTATION_LEGACY)))


def normalize_tpu_accelerator_name(accelerator: str) -> Tuple[str, int]:
    """Normalize TPU names to the k8s-compatible name and extract count."""
    # Examples:
    # 'tpu-v6e-8' -> ('tpu-v6e-slice', 8)
    # 'tpu-v5litepod-4' -> ('tpu-v5-lite-podslice', 4)

    gcp_to_k8s_patterns = [
        (r'^tpu-v6e-(\d+)$', 'tpu-v6e-slice'),
        (r'^tpu-v5p-(\d+)$', 'tpu-v5p-slice'),
        (r'^tpu-v5litepod-(\d+)$', 'tpu-v5-lite-podslice'),
        (r'^tpu-v5lite-(\d+)$', 'tpu-v5-lite-device'),
        (r'^tpu-v4-(\d+)$', 'tpu-v4-podslice'),
    ]

    for pattern, replacement in gcp_to_k8s_patterns:
        match = re.match(pattern, accelerator)
        if match:
            count = int(match.group(1))
            return replacement, count

    # Default fallback
    return accelerator, 1


def normalize_tpu_accelerator(accelerator: str,
                              count: Optional[float]) -> Tuple[str, int]:
    """Normalize a TPU request to the GKE label value and its chip count.

    A GCP TPU name carries the chip count in the name, and that count wins
    (``tpu-v6e-8`` -> ``('tpu-v6e-slice', 8)``). A GKE label value such as
    ``tpu-v6e-slice`` has no count in the name, so the requested count is
    kept (``tpu-v6e-slice:4`` -> ``('tpu-v6e-slice', 4)``).
    """
    normalized, count_in_name = normalize_tpu_accelerator_name(accelerator)
    if normalized != accelerator or count is None:
        return normalized, count_in_name
    return normalized, int(count)


# Multi-host TPU slices on GKE: chips in the slice -> slice topology. A
# multi-host slice is one GKE node pool whose VMs each carry
# ``chips_per_vm`` chips and the whole slice's topology label.
GKE_TPU_MULTI_HOST_TOPOLOGIES: Dict[str, Dict[int, str]] = {
    'tpu-v6e-slice': {
        8: '2x4',
        16: '4x4',
        32: '4x8',
        64: '8x8',
        128: '8x16',
        256: '16x16',
    },
    # Ironwood slices of 4-chip VMs. Sizes of a 4x4x4 cube (64 chips) and up
    # also exist in custom shapes; these are the default ones.
    'tpu7x': {
        8: '2x2x2',
        16: '2x2x4',
        32: '2x4x4',
        64: '4x4x4',
        128: '4x4x8',
        256: '4x8x8',
        512: '8x8x8',
        1024: '8x8x16',
        2048: '8x16x16',
    },
}
GKE_TPU_MULTI_HOST_CHIPS_PER_VM: Dict[str, int] = {
    'tpu-v6e-slice': 4,
    'tpu7x': 4,
}
# The only slice that exists both as one VM and as a multi-host slice:
# TPU v6e with 8 chips is one ct6e-standard-8t VM, or two ct6e-standard-4t
# VMs on one 2x4 slice. ``accelerator_args: {multi_host: true}`` selects the
# latter.
OPT_IN_MULTI_HOST_SHAPES: Set[Tuple[str, int]] = {('tpu-v6e-slice', 8)}


def multi_host_requested(accelerator_args: Optional[Dict[str, Any]]) -> bool:
    """Whether ``accelerator_args`` asks for a multi-host TPU slice."""
    if not accelerator_args:
        return False
    return accelerator_args.get('multi_host') is True


@dataclasses.dataclass(frozen=True)
class TPUMultiHostShape:
    """A multi-host GKE TPU slice: one pod per VM, each taking its VM's chips.
    """
    accelerator: str  # GKE label value, e.g. 'tpu-v6e-slice'.
    chips_in_slice: int
    topology: str
    chips_per_vm: int

    @property
    def vms_per_slice(self) -> int:
        return self.chips_in_slice // self.chips_per_vm


def get_tpu_multi_host_shape(
        accelerator: Optional[str], count: Optional[float],
        multi_host: Optional[bool]) -> Optional[TPUMultiHostShape]:
    """Return the multi-host slice a GKE TPU request maps to, or None.

    The request names a slice by its chip count (``tpu-v6e-16`` or
    ``tpu-v6e-slice:16``). Sizes with a single-host VM (1, 4 and 8 chips on
    v6e) stay single-host unless ``multi_host`` (from
    ``accelerator_args.multi_host``) is True; larger sizes
    exist only as multi-host slices.
    """
    if not accelerator or not is_tpu_on_gke(accelerator):
        return None
    acc_type, chips = normalize_tpu_accelerator(accelerator, count)
    topologies = GKE_TPU_MULTI_HOST_TOPOLOGIES.get(acc_type, {})
    if chips not in topologies:
        return None
    has_single_host = chips in GKELabelFormatter.GKE_TPU_TOPOLOGIES.get(
        acc_type, {})
    if has_single_host and multi_host is not True:
        return None
    return TPUMultiHostShape(
        accelerator=acc_type,
        chips_in_slice=chips,
        topology=topologies[chips],
        chips_per_vm=GKE_TPU_MULTI_HOST_CHIPS_PER_VM[acc_type])


# GKE node label naming a node's node pool. A multi-host TPU node pool is
# exactly one slice.
GKE_NODEPOOL_LABEL_KEY = 'cloud.google.com/gke-nodepool'

# Tags the Kubernetes provisioner puts on the pods of a multi-host TPU slice
# (see instance._tag_tpu_multi_host_workers()).
TPU_WORKER_ID_TAG = 'skypilot-tpu-worker-id'
TPU_WORKER_HOSTNAMES_TAG = 'skypilot-tpu-worker-hostnames'
TPU_SLICE_NAME_TAG = 'skypilot-tpu-slice-name'
# Port the TPU runtime of each VM listens on (GKE's TPU_PROCESS_PORT).
TPU_PROCESS_PORT = 8471

# Pod label naming the multi-host TPU slice a pod belongs to,
# `<cluster name on cloud>-<slice index>`. Set only on clusters launched
# without a queue (see instance._create_pods()).
TPU_SLICE_LABEL = 'skypilot-tpu-slice'


def tpu_worker_env_vars(tags: Optional[Dict[str, str]]) -> Dict[str, str]:
    """TPU runtime env vars for one VM of a multi-host TPU slice.

    The TPU runtime on GKE reads the slice shape from env vars GKE injects
    (TPU_TOPOLOGY, TPU_HOST_BOUNDS, ...), but GKE injects the worker's
    identity only into JobSet and Indexed Job pods. Other pods get
    single-host values (``TPU_WORKER_HOSTNAMES=localhost``,
    ``TPU_PROCESS_ADDRESSES=localhost:8471``). These are set from the node's
    provisioner tags; empty for any other node. JAX and libtpu count the
    slice's processes from ``TPU_PROCESS_ADDRESSES``, one ``host:port`` per
    VM, in worker order.
    """
    if not tags or TPU_WORKER_ID_TAG not in tags:
        return {}
    hostnames = tags.get(TPU_WORKER_HOSTNAMES_TAG, '')
    return {
        'TPU_WORKER_ID': tags[TPU_WORKER_ID_TAG],
        'TPU_WORKER_HOSTNAMES': hostnames,
        'TPU_PROCESS_ADDRESSES': ','.join(
            f'{host}:{TPU_PROCESS_PORT}' for host in hostnames.split(',')
            if host),
        'TPU_NAME': tags.get(TPU_SLICE_NAME_TAG, ''),
    }


def tpu_slice_fit_error(resources: 'resources_lib.Resources',
                        task_num_nodes: int,
                        launched_resources: 'resources_lib.Resources',
                        launched_task_nodes: int) -> Optional[str]:
    """Why a task cannot run on an existing multi-host TPU cluster, or None.

    On a multi-host GKE TPU slice every VM of the slice takes part in one TPU
    runtime, so a task that requests TPUs must request the same slice shape
    and use every slice of the cluster. Otherwise a single-VM request would
    run across a whole slice, or a one-slice job could be spread over two
    slices. Tasks that request no TPU, and clusters without a multi-host
    slice, are not restricted here.
    """
    # Only GKE slices on Kubernetes; native GCP TPU VM pods keep their own
    # node rules.
    if not isinstance(launched_resources.cloud, clouds.Kubernetes):
        return None
    launched_shape = _tpu_request_shape(launched_resources)
    requested_shape = _tpu_request_shape(resources)
    if requested_shape is None:
        return None
    launched_multi = launched_shape is not None and launched_shape[2] > 1
    requested_multi = requested_shape[2] > 1
    if not launched_multi and not requested_multi:
        return None
    if requested_shape != launched_shape:
        if launched_shape is not None and launched_multi:
            message = (
                f'The task requests TPU {_describe_tpu_shape(requested_shape)}, '
                f'but the cluster runs '
                f'{_describe_tpu_shape(launched_shape)} per task node')
            if requested_shape[:2] == launched_shape[:2]:
                message += ('; set accelerator_args: {multi_host: true} to '
                            'request the same slice')
            return message
        return (f'The task requests a multi-host TPU slice '
                f'({requested_shape[0]}:{requested_shape[1]}), but the '
                'cluster has none')
    if task_num_nodes != launched_task_nodes:
        return (f'The task requests {task_num_nodes} TPU slice(s), but the '
                f'cluster has {launched_task_nodes}; a multi-host TPU task '
                'must use every slice of the cluster')
    return None


def launchable_tpu_slice_chips(accelerator: str,
                               node_labels: Dict[str, str]) -> Optional[int]:
    """Chips in the multi-host TPU slice a node belongs to, or None.

    None for a node that is not a VM of a multi-host slice, and for a slice
    whose shape SkyPilot cannot launch (topology or chips per VM not in
    GKE_TPU_MULTI_HOST_TOPOLOGIES).
    """
    if not is_multi_host_tpu(node_labels):
        return None
    topology = node_labels[GKELabelFormatter.TPU_TOPOLOGY_LABEL_KEY]
    chips = reduce_tpu_topology(topology)
    shape = get_tpu_multi_host_shape(accelerator, chips, True)
    if (shape is None or shape.topology != topology or shape.chips_per_vm !=
            int(node_labels[GKELabelFormatter.ACCELERATOR_COUNT_LABEL_KEY])):
        return None
    return chips


def _describe_tpu_shape(shape: Tuple[str, int, int]) -> str:
    acc_type, chips, vms = shape
    if vms > 1:
        return f'{acc_type}:{chips} as a {vms}-VM multi-host slice'
    return f'{acc_type}:{chips} on one VM'


def _tpu_request_shape(
    resources: Optional['resources_lib.Resources']
) -> Optional[Tuple[str, int, int]]:
    """(GKE TPU type, chips, VMs per slice) a resource asks for, or None."""
    if resources is None or not resources.accelerators or len(
            resources.accelerators) != 1:
        return None
    acc, count = next(iter(resources.accelerators.items()))
    if not is_tpu_on_gke(acc):
        return None
    acc_type, chips = normalize_tpu_accelerator(acc, count)
    shape = get_tpu_multi_host_shape(
        acc_type, chips, multi_host_requested(resources.accelerator_args))
    return acc_type, chips, shape.vms_per_slice if shape is not None else 1


def tpu_vms_per_slice(resources: Optional['resources_lib.Resources']) -> int:
    """Cluster nodes per task node for ``resources``.

    1 unless ``resources`` is a multi-host GKE TPU slice on Kubernetes. There
    each node of the task (``num_nodes``) is one slice, and the cluster gets
    one node (pod) per VM of the slice, so a task with ``num_nodes: K`` runs
    on K x vms_per_slice cluster nodes.
    """
    if resources is None or not resources.accelerators:
        return 1
    if not isinstance(resources.cloud, clouds.Kubernetes):
        return 1
    if len(resources.accelerators) != 1:
        return 1
    acc, count = next(iter(resources.accelerators.items()))
    shape = get_tpu_multi_host_shape(
        acc, count, multi_host_requested(resources.accelerator_args))
    return shape.vms_per_slice if shape is not None else 1


def num_task_nodes(
        launched_nodes: int,
        launched_resources: Optional['resources_lib.Resources']) -> int:
    """Task nodes of a cluster with ``launched_nodes`` cluster nodes.

    ``launched_nodes`` counts cluster nodes (pods), while
    ``launched_resources`` describes one task node. They differ only for a
    multi-host GKE TPU slice on Kubernetes, where one task node (one slice)
    has one pod per VM. Use this wherever the node count is shown next to or
    multiplied with ``launched_resources``.
    """
    vms_per_slice = tpu_vms_per_slice(launched_resources)
    if vms_per_slice <= 1:
        return launched_nodes
    return launched_nodes // vms_per_slice


# Kept under their old names: callers inside and outside this repo use them.
# The definitions live in api_errors, with the other API-error classifiers.
_is_cloudflare_403_error = api_errors.is_cloudflare_403
is_transient_api_error = api_errors.is_transient

# Checks for contexts whose API server is known to be unreachable, e.g. one
# reached through a proxy hop that is known to be down. Each is called with a
# context name and returns why that context is unreachable, or None. Calls
# wrapped by `_retry_on_error` on such a context fail at once instead of
# retrying with backoff. Empty by default -- nothing in core registers one.
ContextUnreachableCheck = Callable[[Optional[str]], Optional[str]]
_CONTEXT_UNREACHABLE_CHECKS: List[ContextUnreachableCheck] = []


def register_context_unreachable_check(check: ContextUnreachableCheck) -> None:
    """Register a check that names contexts known to be unreachable.

    The check runs before every `_retry_on_error`-wrapped call on a named
    context, so it must be cheap and must not block (no network calls).

    Idempotent, so a module that registers on import keeps one registration
    across the several process contexts that may import it.
    """
    if check not in _CONTEXT_UNREACHABLE_CHECKS:
        _CONTEXT_UNREACHABLE_CHECKS.append(check)


# Observers of the attempts of `_retry_on_error`-wrapped calls on a named
# context. Each is called with the context name, the exception the attempt
# raised (None if it returned), and the attempt's duration in seconds.
ContextCallObserver = Callable[[str, Optional[BaseException], float], None]
_CONTEXT_CALL_OBSERVERS: List[ContextCallObserver] = []


def register_context_call_observer(observer: ContextCallObserver) -> None:
    """Register a function called after every attempt of a wrapped call.

    It runs in the calling thread, so it must be cheap and must not block.
    Idempotent.
    """
    if observer not in _CONTEXT_CALL_OBSERVERS:
        _CONTEXT_CALL_OBSERVERS.append(observer)


def _call_observed(context: Optional[str], func: Callable, args: tuple,
                   kwargs: dict) -> Any:
    start = time.monotonic()
    error: Optional[BaseException] = None
    try:
        return func(*args, **kwargs)
    except BaseException as e:
        error = e
        raise
    finally:
        if context is not None:
            duration = time.monotonic() - start
            for observer in _CONTEXT_CALL_OBSERVERS:
                try:
                    observer(context, error, duration)
                except Exception as e:  # pylint: disable=broad-except
                    logger.debug(f'Context call observer failed: {e}')


def known_unreachable_reason(context: Optional[str]) -> Optional[str]:
    """Why `context` is known to be unreachable, or None.

    Never raises: a check that fails is skipped, as if it were not
    registered.
    """
    for check in _CONTEXT_UNREACHABLE_CHECKS:
        try:
            reason = check(context)
        except Exception as e:  # pylint: disable=broad-except
            logger.debug(f'Context unreachable check failed for '
                         f'{context!r}: {e}')
            continue
        if reason:
            return reason
    return None


def _retry_on_error(max_retries=DEFAULT_MAX_RETRIES,
                    retry_interval=DEFAULT_RETRY_INTERVAL_SECONDS,
                    resource_type: Optional[str] = None):
    """Decorator to retry Kubernetes API calls on transient failures.

    Args:
        max_retries: Maximum number of retry attempts
        retry_interval: Initial seconds to wait between retries
        resource_type: Type of resource being accessed (e.g. 'node', 'pod').
            Used to provide more specific error messages.

    Raises:
        KubeAPIUnreachableError: If the API server of the given context is
            unreachable.
    """

    def decorator(func):

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            last_exception = None
            backoff = common_utils.Backoff(initial_backoff=retry_interval,
                                           max_backoff_factor=3)

            assert 'context' in kwargs, 'context is required'
            context = kwargs.get('context')

            # Only a named context: which API server a call without one
            # reaches depends on the function and on in-cluster config loading.
            if context is not None:
                reason = known_unreachable_reason(context)
                if reason is not None:
                    raise exceptions.KubeAPIUnreachableError(
                        f'Kubernetes context {context!r} is unreachable: '
                        f'{reason}')

            for attempt in range(max_retries):
                try:
                    return _call_observed(context, func, args, kwargs)
                except (kubernetes.max_retry_error(),
                        kubernetes.api_exception(),
                        kubernetes.config_exception()) as e:
                    last_exception = e

                    # Check if this is a CloudFlare transient 403 error
                    is_cloudflare_403 = _is_cloudflare_403_error(e)

                    # Don't retry on permanent errors like 401 (Unauthorized)
                    # or 403 (Forbidden), unless it's a CloudFlare transient 403
                    if (isinstance(e, kubernetes.api_exception()) and
                            e.status in (401, 403) and not is_cloudflare_403):
                        # Raise KubeAPIUnreachableError exception so that the
                        # optimizer/provisioner can failover to other clouds.
                        raise exceptions.KubeAPIUnreachableError(
                            f'Kubernetes API error: {str(e)}') from e
                    if attempt < max_retries - 1:
                        sleep_time = backoff.current_backoff()
                        error_type = 'CloudFlare 403' if is_cloudflare_403 else 'error'
                        logger.debug(
                            f'Kubernetes API call {func.__name__} '
                            f'failed with {error_type} {str(e)}. Retrying in '
                            f'{sleep_time:.1f}s...')
                        time.sleep(sleep_time)
                        continue

            # Format error message based on the type of exception
            resource_msg = f' when trying to get {resource_type} info' \
                if resource_type else ''
            debug_cmd = f' To debug, run: kubectl get {resource_type}s' \
                if resource_type else ''
            if context:
                debug_cmd += f' --context {context}'

            if isinstance(last_exception, kubernetes.max_retry_error()):
                if api_errors.is_timeout(last_exception):
                    error_msg = (f'Timed out{resource_msg} from Kubernetes '
                                 'cluster.')
                else:
                    error_msg = (f'Failed to communicate with Kubernetes '
                                 f'cluster{resource_msg}: {last_exception}.')
            elif isinstance(last_exception, kubernetes.api_exception()):
                error_msg = (f'Kubernetes API error{resource_msg}: '
                             f'{str(last_exception)}')
            else:
                error_msg = (f'Kubernetes configuration error{resource_msg}: '
                             f'{str(last_exception)}')

            raise exceptions.KubeAPIUnreachableError(
                f'{error_msg}'
                f' Please check if the cluster is healthy and retry.'
                f'{debug_cmd}') from last_exception

        return wrapper

    return decorator


class GPULabelFormatter:
    """Base class to define a GPU label formatter for a Kubernetes cluster

    A GPU label formatter is a class that defines how to use GPU type labels in
    a Kubernetes cluster. It is used by the Kubernetes cloud class to pick the
    key:value pair to use as node selector for GPU nodes.
    """

    @classmethod
    def get_tpu_topology_label_key(cls) -> str:
        """Returns the label for TPU topology used by the Kubernetes cluster.

        Only implemented by formatters that support TPUs.
        """
        raise NotImplementedError

    @classmethod
    def get_tpu_topology_label_value(cls, acc_type: str, acc_count: int) -> str:
        """Returns the TPU topology value for the given TPU type and count.

        Only implemented by formatters that support TPUs.
        """
        raise NotImplementedError

    @classmethod
    def get_label_key(cls, accelerator: Optional[str] = None) -> str:
        """Returns the label key for GPU type used by the Kubernetes cluster"""
        raise NotImplementedError

    @classmethod
    def get_label_keys(cls) -> List[str]:
        """Returns a list of label keys for GPU used by Kubernetes cluster."""
        raise NotImplementedError

    @classmethod
    def get_label_values(cls, accelerator: str) -> List[str]:
        """Given a GPU type, returns the label value to be used"""
        raise NotImplementedError

    @classmethod
    def match_label_key(cls, label_key: str) -> bool:
        """Checks if the given label key matches the formatter's label keys"""
        raise NotImplementedError

    @classmethod
    def get_accelerator_from_label_value(cls, value: str) -> str:
        """Given a label value, returns the GPU type"""
        raise NotImplementedError

    @classmethod
    def validate_label_value(cls, value: str) -> Tuple[bool, str]:
        """Validates if the specified label value is correct.

        Used to check if the labelling on the cluster is correct and
        preemptively raise an error if it is not.

        Returns:
            bool: True if the label value is valid, False otherwise.
            str: Error message if the label value is invalid, None otherwise.
        """
        del value
        return True, ''


def get_gke_accelerator_name(accelerator: str) -> str:
    """Returns the accelerator name for GKE clusters.

    Uses the format - nvidia-tesla-<accelerator>.
    A100-80GB, H100-80GB, L4 are an exception. They use nvidia-<accelerator>.
    TPU types are an exception as well keeping the given name.
    """
    if accelerator == 'H100':
        # H100 is named as H100-80GB in GKE.
        accelerator = 'H100-80GB'
    elif accelerator == 'H100-MEGA':
        # H100-MEGA is named as H100-MEGA-80GB in GKE.
        accelerator = 'H100-MEGA-80GB'
    if accelerator in ('A100-80GB', 'L4', 'H100-80GB', 'H100-MEGA-80GB',
                       'B200'):
        # A100-80GB, L4, H100-80GB and H100-MEGA-80GB
        # have a different name pattern.
        return 'nvidia-{}'.format(accelerator.lower())
    elif accelerator == 'H200':
        # H200s on GCP use this label format
        return 'nvidia-h200-141gb'
    elif accelerator in ('RTX-PRO-6000', 'RTXPRO6000'):
        # RTX PRO 6000 (G4) is labeled nvidia-rtx-pro-6000 in GKE, and is
        # named RTXPRO6000 in the GCP catalog.
        return 'nvidia-rtx-pro-6000'
    elif accelerator.startswith('tpu-') or is_tpu_on_gke(accelerator):
        # GKE TPU label values are used as is: tpu-v6e-slice, tpu7x.
        return accelerator
    elif accelerator.startswith('amd-'):
        return accelerator
    else:
        return 'nvidia-tesla-{}'.format(accelerator.lower())


class SkyPilotLabelFormatter(GPULabelFormatter):
    """Custom label formatter for SkyPilot

    Uses skypilot.co/accelerator as the key, and SkyPilot accelerator str as the
    value.
    """

    LABEL_KEY = 'skypilot.co/accelerator'

    @classmethod
    def get_label_key(cls, accelerator: Optional[str] = None) -> str:
        return cls.LABEL_KEY

    @classmethod
    def get_label_keys(cls) -> List[str]:
        return [cls.LABEL_KEY]

    @classmethod
    def get_label_values(cls, accelerator: str) -> List[str]:
        # For SkyPilot formatter, we use the accelerator str directly.
        # See sky.utils.kubernetes.gpu_labeler.
        return [accelerator.lower()]

    @classmethod
    def match_label_key(cls, label_key: str) -> bool:
        return label_key == cls.LABEL_KEY

    @classmethod
    def get_accelerator_from_label_value(cls, value: str) -> str:
        return value.upper()

    @classmethod
    def validate_label_value(cls, value: str) -> Tuple[bool, str]:
        """Values must be all lowercase for the SkyPilot formatter."""
        is_valid = value == value.lower()
        return is_valid, (f'Label value {value!r} must be lowercase if using '
                          f'the {cls.get_label_key()} label.'
                          if not is_valid else '')


class CoreWeaveLabelFormatter(GPULabelFormatter):
    """CoreWeave label formatter

    Uses gpu.nvidia.com/class as the key, and the uppercase SkyPilot
    accelerator str as the value.
    """

    LABEL_KEY = 'gpu.nvidia.com/class'

    # TODO (kyuds): fill in more label values for different accelerators.
    ACC_VALUE_MAPPINGS = {'H100_NVLINK_80GB': 'H100'}

    @classmethod
    def get_label_key(cls, accelerator: Optional[str] = None) -> str:
        return cls.LABEL_KEY

    @classmethod
    def get_label_keys(cls) -> List[str]:
        return [cls.LABEL_KEY]

    @classmethod
    def get_label_values(cls, accelerator: str) -> List[str]:
        return [accelerator.upper()]

    @classmethod
    def match_label_key(cls, label_key: str) -> bool:
        return label_key == cls.LABEL_KEY

    @classmethod
    def get_accelerator_from_label_value(cls, value: str) -> str:
        # return original label value if not found in mappings.
        return cls.ACC_VALUE_MAPPINGS.get(value, value)


class GKELabelFormatter(GPULabelFormatter):
    """GKE label formatter

    GKE nodes by default are populated with `cloud.google.com/gke-accelerator`
    label, which is used to identify the GPU type.
    """
    GPU_LABEL_KEY = 'cloud.google.com/gke-accelerator'
    TPU_LABEL_KEY = 'cloud.google.com/gke-tpu-accelerator'
    ACCELERATOR_COUNT_LABEL_KEY = 'cloud.google.com/gke-accelerator-count'
    TPU_TOPOLOGY_LABEL_KEY = 'cloud.google.com/gke-tpu-topology'

    # Mapping from TPU type to {count: topologies}. Used to determine topology
    # label to use in an autoscaling environment. For list of topologies, see:
    # tpu v5e: https://cloud.google.com/tpu/docs/tpus-in-gke
    # tpu v5p: https://cloud.google.com/tpu/docs/v5p
    # tpu v6e: https://cloud.google.com/tpu/docs/v6e
    # TODO(romilb): Add support for TPU v4.
    GKE_TPU_TOPOLOGIES = {
        'tpu-v5-lite-podslice': {
            1: '1x1',
            4: '2x2',
            8: '2x4'
        },
        'tpu-v5-lite-device': {
            1: '1x1',
            4: '2x2',
            8: '2x4'
        },
        'tpu-v5p-slice': {
            4: '2x2x1'
        },
        'tpu-v6e-slice': {
            1: '1x1',
            4: '2x2',
            8: '2x4'
        },
        # tpu7x: https://cloud.google.com/tpu/docs/tpu7x
        'tpu7x': {
            4: '2x2x1'
        },
    }

    @classmethod
    def get_label_key(cls, accelerator: Optional[str] = None) -> str:
        if accelerator is not None and (accelerator.startswith('tpu-') or
                                        is_tpu_on_gke(accelerator)):
            return cls.TPU_LABEL_KEY
        return cls.GPU_LABEL_KEY

    @classmethod
    def get_label_keys(cls) -> List[str]:
        return [cls.GPU_LABEL_KEY, cls.TPU_LABEL_KEY]

    @classmethod
    def match_label_key(cls, label_key: str) -> bool:
        return label_key in cls.get_label_keys()

    @classmethod
    def get_tpu_topology_label_key(cls) -> str:
        return cls.TPU_TOPOLOGY_LABEL_KEY

    @classmethod
    def get_tpu_topology_label_value(cls, acc_type: str, acc_count: int) -> str:
        """Returns the TPU topology label value for the given TPU count.

        e.g. tpu-v5-lite-podslice:8 -> '2x4'
        """
        # If the TPU type is in the GKE_TPU_ACCELERATOR_TO_GENERATION, it means
        # that it has been normalized before, no need to normalize again.
        if acc_type not in GKE_TPU_ACCELERATOR_TO_GENERATION:
            acc_type, acc_count = normalize_tpu_accelerator_name(acc_type)
        count_to_topology = cls.GKE_TPU_TOPOLOGIES.get(acc_type,
                                                       {}).get(acc_count, None)
        if count_to_topology is None:
            supported_tpus = {
                tpu: list(topologies.values())
                for tpu, topologies in cls.GKE_TPU_TOPOLOGIES.items()
            }
            raise ValueError(
                f'No TPU topology found for {acc_type} with count {acc_count}. '
                f'Supported TPU types and counts: {supported_tpus}')
        return count_to_topology

    @classmethod
    def get_label_values(cls, accelerator: str) -> List[str]:
        return [get_gke_accelerator_name(accelerator)]

    @classmethod
    def get_accelerator_from_label_value(cls, value: str) -> str:
        if value.startswith('nvidia-tesla-'):
            return value.replace('nvidia-tesla-', '').upper()
        elif value.startswith('nvidia-'):
            acc = value.replace('nvidia-', '').upper()
            if acc == 'H100-80GB':
                # H100 can be either H100-80GB (a3-high) or H100-MEGA-80GB
                # (a3-mega) in GKE. Map both to their catalog names, which
                # keep the two instance families distinct.
                return 'H100'
            elif acc == 'H100-MEGA-80GB':
                return 'H100-MEGA'
            elif acc == 'H200-141GB':
                return 'H200'
            return acc
        elif is_tpu_on_gke(value):
            return value
        elif value == '':
            # heterogenous cluster may have empty labels for cpu nodes.
            return ''
        else:
            raise ValueError(
                f'Invalid accelerator name in GKE cluster: {value}')

    @classmethod
    def validate_label_value(cls, value: str) -> Tuple[bool, str]:
        try:
            _ = cls.get_accelerator_from_label_value(value)
            return True, ''
        except ValueError as e:
            return False, str(e)


class GFDLabelFormatter(GPULabelFormatter):
    """GPU Feature Discovery label formatter

    NVIDIA GPUs nodes are labeled by GPU feature discovery
    e.g. nvidia.com/gpu.product=NVIDIA-H100-80GB-HBM3
    https://github.com/NVIDIA/gpu-feature-discovery

    GPU feature discovery is included as part of the
    NVIDIA GPU Operator:
    https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/overview.html

    This LabelFormatter can't be used in autoscaling clusters since accelerators
    may map to multiple label, so we're not implementing `get_label_values`
    """

    LABEL_KEY = 'nvidia.com/gpu.product'

    @classmethod
    def get_label_key(cls, accelerator: Optional[str] = None) -> str:
        return cls.LABEL_KEY

    @classmethod
    def get_label_keys(cls) -> List[str]:
        return [cls.LABEL_KEY]

    @classmethod
    def get_label_values(cls, accelerator: str) -> List[str]:
        # An accelerator can map to many Nvidia GFD labels
        # (e.g., A100-80GB-PCIE vs. A100-SXM4-80GB).
        # TODO implement get_label_values for GFDLabelFormatter
        raise NotImplementedError

    @classmethod
    def match_label_key(cls, label_key: str) -> bool:
        return label_key == cls.LABEL_KEY

    @classmethod
    def get_accelerator_from_label_value(cls, value: str) -> str:
        """Searches against a canonical list of NVIDIA GPUs and pattern
        matches the canonical GPU name against the GFD label.
        """
        # RTX PRO 6000 is RTXPRO6000 in the GCP catalog, while GFD labels it
        # e.g. NVIDIA-RTX-PRO-6000-Blackwell-Server-Edition.
        if 'RTX-PRO-6000' in value.upper():
            return 'RTXPRO6000'
        for canonical_name in gpu_names.CANONICAL_GPU_NAMES:
            # A100-80GB accelerator is A100-SXM-80GB or A100-PCIE-80GB
            if canonical_name == 'A100-80GB' and re.search(
                    r'A100.*-80GB', value):
                return canonical_name
            # H100-80GB accelerator is H100-SXM-80GB or H100-PCIE-80GB
            if canonical_name == 'H100-80GB' and re.search(
                    r'H100.*-80GB', value):
                return canonical_name
            # Use word boundary matching to prevent substring matches
            elif re.search(rf'\b{re.escape(canonical_name)}\b', value):
                return canonical_name

        # If we didn't find a canonical name:
        # 1. remove 'NVIDIA-' (e.g., 'NVIDIA-RTX-A6000' -> 'RTX-A6000')
        # 2. remove 'GEFORCE-' (e.g., 'NVIDIA-GEFORCE-RTX-3070' -> 'RTX-3070')
        # 3. remove 'RTX-' (e.g. 'RTX-6000' -> 'RTX6000')
        # Same logic, but uppercased, as the Skypilot labeler job found in
        # sky/utils/kubernetes/k8s_gpu_labeler_setup.yaml.j2
        return value.upper().replace('NVIDIA-',
                                     '').replace('GEFORCE-',
                                                 '').replace('RTX-', 'RTX')


# Lowercase names of one accelerator that the prefix match in
# _accelerator_name_matches cannot pair, mapped to a shared name. RTX PRO 6000
# is 'RTXPRO6000' in the GCP catalog, while GKE labels it
# 'nvidia-rtx-pro-6000', which GKELabelFormatter decodes to 'RTX-PRO-6000'.
# 'RTXPRO-6000-BLACKWELL-SERVER-EDITION' is the name GFDLabelFormatter gave
# the GFD label NVIDIA-RTX-PRO-6000-Blackwell-Server-Edition in v0.14.3, which
# existing tasks and clusters request.
_ACCELERATOR_NAME_ALIASES = {
    'rtxpro6000': 'rtx-pro-6000',
    'rtxpro-6000-blackwell-server-edition': 'rtx-pro-6000',
}


def _accelerator_name_matches(requested_acc: str,
                              viable_names: List[str]) -> bool:
    """Check if requested accelerator matches any viable name.

    For backward compatibility with GPU name changes (e.g., when canonical names
    like 'H200' are added to replace fallback names like 'H200-SXM-80GB'), this
    function also matches if one name is a prefix of the other separated by '-'.

    This handles cases where:
    - Clusters were launched with fallback names (e.g., 'H200-SXM-80GB') but
      after upgrading, the same label now maps to canonical name (e.g., 'H200').
    - Users specify canonical names but the cluster uses fallback names.

    Names listed in _ACCELERATOR_NAME_ALIASES also match their alias exactly
    (e.g., 'RTXPRO6000' matches 'RTX-PRO-6000').

    Args:
        requested_acc: The accelerator type requested (e.g., from launched_resources).
        viable_names: List of viable accelerator names from node labels.

    Returns:
        True if the requested accelerator matches any viable name.
    """
    requested_lower = requested_acc.lower()
    requested_alias = _ACCELERATOR_NAME_ALIASES.get(requested_lower,
                                                    requested_lower)
    for viable in viable_names:
        viable_lower = viable.lower()
        if requested_lower == viable_lower:
            return True
        if requested_alias == _ACCELERATOR_NAME_ALIASES.get(
                viable_lower, viable_lower):
            return True
        # Check prefix match with '-' separator for backward compatibility.
        # E.g., 'H200' matches 'H200-SXM-80GB' and vice versa.
        shorter, longer = ((requested_lower, viable_lower)
                           if len(requested_lower) <= len(viable_lower) else
                           (viable_lower, requested_lower))
        if longer.startswith(shorter):
            # Ensure it's a proper prefix (followed by '-' or end of string)
            if len(longer) == len(shorter) or longer[len(shorter)] == '-':
                # Guard against the OOM direction: a request must not be
                # satisfied by a node with strictly LESS device memory (e.g.
                # an 'A100-80GB' (or typo'd 'A100-80G') request on a 40GB
                # 'A100' node). Only applies when both names imply a known
                # memory size; same-or-larger node memory still matches, which
                # preserves backward compatibility (an 'A100' request may still
                # land on an 'A100-80GB' node) and same-hardware renames (e.g.
                # 'H100' == 'H100-80GB', both 80GB).
                requested_mem = gpu_names.get_gpu_device_memory_gib(
                    requested_lower)
                viable_mem = gpu_names.get_gpu_device_memory_gib(viable_lower)
                if (requested_mem is not None and viable_mem is not None and
                        requested_mem > viable_mem):
                    continue
                return True
    return False


class KarpenterLabelFormatter(SkyPilotLabelFormatter):
    """Karpenter label formatter.

    Karpenter labels GPU nodes with `karpenter.k8s.aws/instance-gpu-name`
    (value scheme is the same as the SkyPilot formatter, so GPU handling is
    inherited) and labels AWS Neuron nodes (Trainium/Inferentia) with
    `karpenter.k8s.aws/instance-accelerator-name`. We recognize both so a single
    Karpenter cluster can expose GPUs and Neuron devices -- mirroring the way
    GKELabelFormatter handles both GPU and TPU labels.
    Details: https://karpenter.sh/docs/reference/instance-types/
    """
    LABEL_KEY = 'karpenter.k8s.aws/instance-gpu-name'
    NEURON_LABEL_KEY = 'karpenter.k8s.aws/instance-accelerator-name'

    # Karpenter's instance-accelerator-name values (derived from EC2
    # AcceleratorInfo, generation-specific) -> SkyPilot canonical Neuron names.
    _NEURON_VALUE_TO_ACC = {
        'inferentia': 'Inferentia',
        'inferentia2': 'Inferentia2',
        'trainium': 'Trainium',
        'trainium2': 'Trainium2',
    }

    @classmethod
    def get_label_key(cls, accelerator: Optional[str] = None) -> str:
        if accelerator is not None and is_neuron_accelerator(accelerator):
            return cls.NEURON_LABEL_KEY
        return cls.LABEL_KEY

    @classmethod
    def get_label_keys(cls) -> List[str]:
        return [cls.LABEL_KEY, cls.NEURON_LABEL_KEY]

    @classmethod
    def match_label_key(cls, label_key: str) -> bool:
        return label_key in cls.get_label_keys()

    @classmethod
    def get_accelerator_from_label_value(cls, value: str) -> str:
        # Neuron nodes report e.g. 'trainium' / 'inferentia2' via the
        # instance-accelerator-name label; map those to canonical names. GPU
        # nodes fall through to the inherited value.upper().
        neuron = cls._NEURON_VALUE_TO_ACC.get(value.lower())
        if neuron is not None:
            return neuron
        return super().get_accelerator_from_label_value(value)


class NebiusLabelFormatter(GPULabelFormatter):
    """Custom label formatter for Nebius

    Uses nebius.com/gpu-name as the key, and the uppercase SkyPilot
    accelerator str as the value.
    """

    LABEL_KEY = 'nebius.com/gpu-name'

    @classmethod
    def get_label_key(cls, accelerator: Optional[str] = None) -> str:
        return cls.LABEL_KEY

    @classmethod
    def get_label_keys(cls) -> List[str]:
        return [cls.LABEL_KEY]

    @classmethod
    def get_label_values(cls, accelerator: str) -> List[str]:
        # For Nebius formatter, we use the uppercase accelerator str.
        return [accelerator.upper()]

    @classmethod
    def match_label_key(cls, label_key: str) -> bool:
        return label_key == cls.LABEL_KEY

    @classmethod
    def get_accelerator_from_label_value(cls, value: str) -> str:
        return value.upper()

    @classmethod
    def validate_label_value(cls, value: str) -> Tuple[bool, str]:
        """Values must be all uppercase for the Nebius formatter."""
        is_valid = value == value.upper()
        return is_valid, (f'Label value {value!r} must be uppercase if using '
                          f'the {cls.get_label_key()} label.'
                          if not is_valid else '')


# LABEL_FORMATTER_REGISTRY stores the label formats SkyPilot will try to
# discover the accelerator type from. The order of the list is important, as
# it will be used to determine the priority of the label formats when
# auto-detecting the GPU label type.
LABEL_FORMATTER_REGISTRY = [
    SkyPilotLabelFormatter, GKELabelFormatter, KarpenterLabelFormatter,
    GFDLabelFormatter, CoreWeaveLabelFormatter, NebiusLabelFormatter
]


def detect_gpu_label_formatter(
    context: Optional[str]
) -> Tuple[Optional[GPULabelFormatter], Dict[str, List[Tuple[str, str]]]]:
    """Detects the GPU label formatter for the Kubernetes cluster

    Returns:
        GPULabelFormatter: The GPU label formatter for the cluster, if found.
        Dict[str, List[Tuple[str, str]]]: A mapping of nodes and the list of
             labels on each node. E.g., {'node1': [('label1', 'value1')]}
    """
    return _detect_gpu_label_formatter(context,
                                       _allowed_nodes_cache_key(context))


@annotations.lru_cache(scope='request')
def _detect_gpu_label_formatter(
    context: Optional[str], allowed_nodes_key: str
) -> Tuple[Optional[GPULabelFormatter], Dict[str, List[Tuple[str, str]]]]:
    del allowed_nodes_key  # Only part of the cache key.
    return detect_gpu_label_formatter_from_nodes(
        get_kubernetes_nodes(context=context, consistency=reads.CACHED))


detect_gpu_label_formatter.cache_clear = (  # type: ignore[attr-defined]
    _detect_gpu_label_formatter.cache_clear)


def detect_gpu_label_formatter_from_nodes(
    nodes: List['V1Node']
) -> Tuple[Optional[GPULabelFormatter], Dict[str, List[Tuple[str, str]]]]:
    """Detects the GPU label formatter for a cluster with the given nodes.

    See detect_gpu_label_formatter() for the return values.
    """
    # Get all labels across all nodes
    node_labels: Dict[str, List[Tuple[str, str]]] = {}
    for node in nodes:
        node_labels[node.metadata.name] = []
        for label, value in node.metadata.labels.items():
            node_labels[node.metadata.name].append((label, value))

    invalid_label_values: List[Tuple[str, str, str, str]] = []
    # Check if the node labels contain any of the GPU label prefixes
    for lf in LABEL_FORMATTER_REGISTRY:
        skip = False
        for _, label_list in node_labels.items():
            for label, value in label_list:
                if lf.match_label_key(label):
                    # Skip empty label values
                    if not value or value.strip() == '':
                        continue
                    valid, reason = lf.validate_label_value(value)
                    if valid:
                        return lf(), node_labels
                    else:
                        invalid_label_values.append(
                            (label, lf.__name__, value, reason))
                        skip = True
                        break
            if skip:
                break
        if skip:
            continue

    for label, lf_name, value, reason in invalid_label_values:
        logger.warning(f'GPU label {label} matched for label '
                       f'formatter {lf_name}, '
                       f'but has invalid value {value}. '
                       f'Reason: {reason}. '
                       'Skipping...')

    return None, node_labels


class Autoscaler:
    """Base class to define a autoscaler for a Kubernetes cluster.
    An autoscaler is a class that defines how to detect if a Kubernetes
    context can autoscale to meet the resource requirements of a task.
    """

    label_formatter: Any = None

    # returns if the autoscaler backend can be queried for information.
    # If True, SkyPilot will query the autoscaler backend to check if
    # the Kubernetes context can autoscale to meet the resource requirements
    # of a task.
    can_query_backend: bool = False

    @classmethod
    # pylint: disable=unused-argument
    def can_create_new_instance_of_type(
            cls,
            context: str,
            instance_type: str,
            tpu_multi_host_shape: Optional['TPUMultiHostShape'] = None) -> bool:
        """Returns if the Kubernetes context has an autoscaler
        that can create a new node that satisfies the instance type.
        Args:
            context: The Kubernetes context to check.
            instance_type: The instance type to check.
            tpu_multi_host_shape: Set when the request is a multi-host GKE
                TPU slice; the instance type then describes one VM of it.
        Returns:
            bool: True if the Kubernetes context has an autoscaler that can
                create a new node satisfying the instance type,
                or if such determination is not possible.
                False if the Kubernetes context autoscaler cannot create a new
                node satisfying the instance type.
        """
        # For autoscalers that SkyPilot does not know how to interface with,
        # assume the autoscaler can create a new node that satisfies
        # the instance type.
        # If this is not the case, the autoscaler will fail to provision the
        # node and the pod will be stuck in pending state until
        # provision_timeout, after which failover will be triggered.
        return True


class GKEAutoscaler(Autoscaler):
    """GKE autoscaler
    """

    label_formatter: Any = GKELabelFormatter
    can_query_backend: bool = True

    # This variable is stored in memory in the server.
    # The variable will reset if the server restarts.
    _pip_install_gcp_hint_last_sent = 0.0

    @classmethod
    @annotations.lru_cache(scope='request', maxsize=10)
    def can_create_new_instance_of_type(
            cls,
            context: str,
            instance_type: str,
            tpu_multi_host_shape: Optional['TPUMultiHostShape'] = None) -> bool:
        """Looks at each node pool in the cluster and checks if
        it can create a new node that satisfies the instance type.
        If the context does not match standard GKE context naming convention,
        or GKE credential is not set, this function returns True
        for optimistic pod scheduling.
        """
        # assume context naming convention of
        # gke_PROJECT-ID_LOCATION_CLUSTER-NAME
        valid, project_id, location, cluster_name = cls._validate_context_name(
            context)
        if not valid:
            # Context name is not in the format of
            # gke_PROJECT-ID_LOCATION_CLUSTER-NAME.
            # Cannot determine if the context can autoscale
            # return True for optimistic pod scheduling.
            logger.debug(f'context {context} is not in the format of '
                         f'gke_PROJECT-ID_LOCATION_CLUSTER-NAME. '
                         'reporting context as potentially capable of '
                         'provisioning resources without further check')
            return True
        try:
            logger.debug(
                f'attempting to get information about cluster {cluster_name}')
            container_service = gcp.build('container',
                                          'v1',
                                          credentials=None,
                                          cache_discovery=False)
            cluster = container_service.projects().locations().clusters().get(
                name=f'projects/{project_id}'
                f'/locations/{location}'
                f'/clusters/{cluster_name}').execute()
        except ImportError:
            # If the gcp module is not installed, return True for
            # optimistic pod scheduling.
            # Remind the user once per day to install the gcp module for better
            # pod scheduling with GKE autoscaler.
            if time.time() - cls._pip_install_gcp_hint_last_sent > 60 * 60 * 24:
                logger.info(
                    'Could not fetch autoscaler information from GKE. '
                    'Run pip install "skypilot[gcp]" for more intelligent pod '
                    'scheduling with GKE autoscaler.')
                cls._pip_install_gcp_hint_last_sent = time.time()
            return True
        except gcp.http_error_exception() as e:
            # Cluster information is not available.
            # return True for optimistic pod scheduling.
            # googleapiclient's HttpError has no `message` attribute.
            logger.debug(f'{e}', exc_info=True)
            return True

        # GKE Autopilot uses Node Auto-Provisioning (NAP) to create node
        # pools on demand for any requested instance type, including GPUs.
        # The static node pool list returned by the API only reflects the
        # CPU bootstrap pools and does not advertise what NAP can provision,
        # so the per-pool fit check below would falsely reject GPU requests.
        # Trust NAP to satisfy the request.
        # Use `is True` so a non-boolean value (e.g. accidentally a string)
        # cannot inadvertently bypass the fit check on Standard clusters.
        if cluster.get('autopilot', {}).get('enabled') is True:
            logger.debug(f'Cluster {cluster_name} is Autopilot-managed; '
                         'trusting Node Auto-Provisioning to satisfy '
                         f'{instance_type}.')
            return True

        # Check if any node pool with autoscaling enabled can
        # fit the instance type.
        node_pools = cluster.get('nodePools', [])
        for node_pool in node_pools:
            name = node_pool.get('name', '')
            logger.debug(f'checking if node pool {name} '
                         'has autoscaling enabled.')
            autoscaling_enabled = (node_pool.get('autoscaling',
                                                 {}).get('enabled', False))
            if autoscaling_enabled:
                logger.debug(f'node pool {name} has autoscaling enabled. '
                             'Checking if it can create a node '
                             f'satisfying {instance_type}')
                try:
                    if cls._check_instance_fits_gke_autoscaler_node_pool(
                            instance_type, node_pool, tpu_multi_host_shape):
                        return True
                except KeyError:
                    logger.debug('encountered KeyError while checking if '
                                 f'node pool {name} can create a node '
                                 f'satisfying {instance_type}.')
                    return True
        return False

    @classmethod
    @annotations.lru_cache(scope='request', maxsize=10)
    def get_available_machine_types(cls, context: str) -> List[str]:
        """Returns the list of machine types that are available in the cluster.
        """
        # Assume context naming convention of
        # gke_PROJECT-ID_LOCATION_CLUSTER-NAME
        valid, project_id, location, cluster_name = cls._validate_context_name(
            context)
        if not valid:
            # Context name is not in the format of
            # gke_PROJECT-ID_LOCATION_CLUSTER-NAME.
            # Cannot determine if the context can autoscale.
            # Return empty list.
            logger.debug(f'Context {context} is not in the format of '
                         f'gke_PROJECT-ID_LOCATION_CLUSTER-NAME. '
                         'Returning empty machine type list.')
            return []
        try:
            logger.debug(
                f'Attempting to get information about cluster {cluster_name}')
            container_service = gcp.build('container',
                                          'v1',
                                          credentials=None,
                                          cache_discovery=False)
            cluster = container_service.projects().locations().clusters().get(
                name=f'projects/{project_id}'
                f'/locations/{location}'
                f'/clusters/{cluster_name}').execute()
        except ImportError:
            # If the gcp module is not installed, return empty list.
            # Remind the user once per day to install the gcp module for better
            # pod scheduling with GKE autoscaler.
            if time.time() - cls._pip_install_gcp_hint_last_sent > 60 * 60 * 24:
                logger.info(
                    'Could not fetch autoscaler information from GKE. '
                    'Run pip install "skypilot[gcp]" for more intelligent pod '
                    'scheduling with GKE autoscaler.')
                cls._pip_install_gcp_hint_last_sent = time.time()
            return []
        except gcp.http_error_exception() as e:
            # Cluster information is not available.
            # Return empty list.
            # googleapiclient's HttpError has no `message` attribute.
            logger.debug(f'{e}', exc_info=True)
            return []

        machine_types = []
        # Get the list of machine types that are available in the cluster.
        node_pools = cluster.get('nodePools', [])
        for node_pool in node_pools:
            name = node_pool.get('name', '')
            logger.debug(f'Checking if node pool {name} '
                         'has autoscaling enabled.')
            autoscaling_enabled = (node_pool.get('autoscaling',
                                                 {}).get('enabled', False))
            if autoscaling_enabled:
                logger.debug(f'Node pool {name} has autoscaling enabled.')
                try:
                    machine_type = node_pool.get('config',
                                                 {}).get('machineType', '')
                    if machine_type:
                        machine_types.append(machine_type)
                except KeyError:
                    logger.debug(f'Encountered KeyError while checking machine '
                                 f'type of node pool {name}.')
                    continue
        return machine_types

    @classmethod
    def _validate_context_name(cls, context: str) -> Tuple[bool, str, str, str]:
        """Validates the context name is in the format of
        gke_PROJECT-ID_LOCATION_CLUSTER-NAME
        Returns:
            bool: True if the context name is in the format of
                gke_PROJECT-ID_LOCATION_CLUSTER-NAME
            str: project id
            str: location
            str: cluster name
        """
        context_components = context.split('_')
        if len(context_components) != 4 or context_components[0] != 'gke':
            logger.debug(
                f'context {context} is not in valid GKE context format.')
            return False, '', '', ''

        logger.debug(f'context {context} is in valid GKE context format.')
        return True, context_components[1], context_components[
            2], context_components[3]

    @classmethod
    def _check_instance_fits_gke_autoscaler_node_pool(
        cls,
        instance_type: str,
        node_pool: dict,
        tpu_multi_host_shape: Optional['TPUMultiHostShape'] = None
    ) -> bool:  # check if there are any spare capacity in the autoscaler.
        node_pool_name = node_pool['name']
        logger.debug(
            f'checking if autoscale-enabled node pool {node_pool_name} '
            f'can create a node satisfying {instance_type}')
        k8s_instance_type = (
            KubernetesInstanceType.from_instance_type(instance_type))
        node_config = node_pool['config']
        machine_type = node_config['machineType']

        # Accelerator check
        requested_acc_type = k8s_instance_type.accelerator_type
        requested_acc_count = k8s_instance_type.accelerator_count
        acc_is_tpu = (requested_acc_type is not None and
                      is_tpu_on_gke(requested_acc_type))
        if requested_acc_type is not None:
            assert requested_acc_count is not None, (requested_acc_type,
                                                     requested_acc_count)
            accelerator_exists = False
            if acc_is_tpu:
                # Accelerator type is a TPU.
                logger.debug(
                    f'checking {node_pool_name} for TPU {requested_acc_type}:'
                    f'{requested_acc_count}')
                if tpu_multi_host_shape is not None:
                    accelerator_exists = cls._node_pool_is_tpu_slice(
                        node_pool, tpu_multi_host_shape)
                elif cls._node_pool_is_multi_host_tpu(node_pool):
                    # A single-host request does not fit one VM of a
                    # multi-host slice.
                    accelerator_exists = False
                elif 'resourceLabels' in node_config:
                    requested_acc_type, requested_acc_count = (
                        normalize_tpu_accelerator(requested_acc_type,
                                                  requested_acc_count))
                    accelerator_exists = cls._node_pool_has_tpu_capacity(
                        node_config['resourceLabels'], machine_type,
                        requested_acc_type, requested_acc_count)
            else:
                # Accelerator type is a GPU.
                logger.debug(
                    f'checking {node_pool_name} for GPU {requested_acc_type}:'
                    f'{requested_acc_count}')
                if 'accelerators' in node_config:
                    accelerator_exists = cls._node_pool_has_gpu_capacity(
                        node_config['accelerators'], requested_acc_type,
                        math.ceil(requested_acc_count))

            if not accelerator_exists:
                logger.debug(f'{node_pool_name} does not have accelerators '
                             f'{requested_acc_type}:{requested_acc_count}')
                return False

        # vcpu and memory check is not supported for TPU instances.
        # TODO(seungjin): Correctly account for vcpu/memory for TPUs.
        if acc_is_tpu:
            # vcpu and memory check
            logger.debug(f'vcpu and memory check is not supported for TPUs. '
                         'Skipping vcpu and memory check for node pool '
                         f'{node_pool_name}.')
            return True

        try:
            vcpus, mem = clouds.GCP.get_vcpus_mem_from_instance_type(
                machine_type)
        except ValueError as e:
            logger.warning(
                f'Failed to get vcpu and memory from instance type '
                f'{machine_type}. Skipping the fit check for node pool '
                f'{node_pool_name}, assuming the node pool can create a node '
                f'satisfying {k8s_instance_type}. Error: {e}')
            return True
        if vcpus is not None and vcpus < k8s_instance_type.cpus:
            logger.debug(f'vcpu check failed for {machine_type} '
                         f'on node pool {node_pool_name}')
            return False
        if mem is not None and mem < k8s_instance_type.memory:
            logger.debug(f'memory check failed for {machine_type} '
                         f'on node pool {node_pool_name}')
            return False

        logger.debug(f'node pool {node_pool_name} can create a node '
                     f'satisfying {instance_type}')
        return True

    @classmethod
    def _node_pool_has_gpu_capacity(cls, node_pool_accelerators: List[dict],
                                    requested_gpu_type: str,
                                    requested_gpu_count: int) -> bool:
        """Check if the node pool has enough GPU capacity
        to fit the instance type.
        """
        for accelerator in node_pool_accelerators:
            raw_value = accelerator['acceleratorType']
            node_accelerator_type = (
                GKELabelFormatter.get_accelerator_from_label_value(raw_value))
            # handle heterogenous nodes.
            if not node_accelerator_type:
                continue
            node_accelerator_count = accelerator['acceleratorCount']
            viable_names = [node_accelerator_type.lower(), raw_value.lower()]
            # Use _accelerator_name_matches for backward compatibility
            # with GPU name changes (e.g., 'H200' vs 'H200-SXM-80GB').
            if (_accelerator_name_matches(requested_gpu_type, viable_names) and
                    int(node_accelerator_count) >= requested_gpu_count):
                return True
        return False

    @classmethod
    def _node_pool_has_tpu_capacity(cls, node_pool_resource_labels: dict,
                                    machine_type: str, requested_tpu_type: str,
                                    requested_tpu_count: int) -> bool:
        """Check if the node pool has enough TPU capacity
        to fit the instance type.
        """

        if 'goog-gke-tpu-node-pool-type' not in node_pool_resource_labels:
            # This node does not have TPUs.
            return False
        if cls._is_node_multi_host_tpu(node_pool_resource_labels):
            # One VM of a multi-host slice never serves a single-host
            # request; slices are matched by _node_pool_is_tpu_slice().
            return False
        node_tpu_type = node_pool_resource_labels['goog-gke-accelerator-type']
        # infer chip count from instance type
        tpu_chip_count = cls._tpu_chip_count_from_instance_type(machine_type)

        # For TPUs, the number of requested TPU count
        # must exactly match the TPU count in the instance.
        return (node_tpu_type == requested_tpu_type and
                tpu_chip_count == requested_tpu_count)

    @classmethod
    def _node_pool_is_tpu_slice(cls, node_pool: dict,
                                shape: 'TPUMultiHostShape') -> bool:
        """Whether a node pool is one multi-host TPU slice of ``shape``.

        A multi-host GKE TPU node pool is exactly one slice: its placement
        policy carries the slice topology, and its machine type the chips on
        each VM.
        """
        node_config = node_pool.get('config', {})
        resource_labels = node_config.get('resourceLabels', {})
        if not cls._node_pool_is_multi_host_tpu(node_pool):
            return False
        if resource_labels.get('goog-gke-accelerator-type') != (
                shape.accelerator):
            return False
        topology = node_pool.get('placementPolicy', {}).get('tpuTopology')
        chips_per_vm = cls._tpu_chip_count_from_instance_type(
            node_config.get('machineType', ''))
        return (topology == shape.topology and
                chips_per_vm == shape.chips_per_vm)

    @classmethod
    def _tpu_chip_count_from_instance_type(cls, machine_type: str) -> int:
        """Infer the number of TPU chips from the instance type."""
        # according to
        # https://cloud.google.com/kubernetes-engine/docs/concepts/tpus#machine_type
        # GKE TPU machine types have the format of
        # ct<version>-<type>-<node-chip-count>t (e.g. ct6e-standard-4t), or
        # tpu<version>-<type>-<node-chip-count>t from Ironwood on
        # (tpu7x-standard-4t).
        logger.debug(
            f'inferring TPU chip count from machine type: {machine_type}')
        pattern = r'(?:ct|tpu)[a-z0-9]+-[a-z]+-([0-9]+)t'
        search = re.search(pattern, machine_type)
        if search is None:
            logger.debug(f'machine type {machine_type} is not a '
                         'valid TPU machine type format.')
            return 0
        num_tpu_chips = search.group(1)
        logger.debug(
            f'machine type {machine_type} has {num_tpu_chips} TPU chips.')
        return int(num_tpu_chips)

    @classmethod
    def _node_pool_is_multi_host_tpu(cls, node_pool: dict) -> bool:
        """Whether a node pool is a multi-host TPU slice.

        v6e multi-host pools carry the resource label
        ``goog-gke-tpu-node-pool-type: multi-host``. Ironwood (tpu7x) pools
        set their slice through a workload policy and are labeled
        ``single-host`` even when the slice spans several VMs, so a pool also
        counts as multi-host when its slice topology has more chips than one
        of its VMs.
        """
        node_config = node_pool.get('config', {})
        if cls._is_node_multi_host_tpu(node_config.get('resourceLabels', {})):
            return True
        topology = node_pool.get('placementPolicy', {}).get('tpuTopology')
        if not topology:
            return False
        chips_per_vm = cls._tpu_chip_count_from_instance_type(
            node_config.get('machineType', ''))
        return 0 < chips_per_vm < reduce_tpu_topology(topology)

    @classmethod
    def _is_node_multi_host_tpu(cls, resource_labels: dict) -> bool:
        """Check if the node pool is a multi-host TPU."""
        return ('goog-gke-tpu-node-pool-type' in resource_labels and
                resource_labels['goog-gke-tpu-node-pool-type'] == 'multi-host')


class KarpenterAutoscaler(Autoscaler):
    """Karpenter autoscaler
    """

    label_formatter: Any = KarpenterLabelFormatter
    can_query_backend: bool = False


class CoreweaveAutoscaler(Autoscaler):
    """CoreWeave autoscaler
    """

    label_formatter: Any = CoreWeaveLabelFormatter
    can_query_backend: bool = False


class NebiusAutoscaler(Autoscaler):
    """Nebius autoscaler
    """

    label_formatter: Any = NebiusLabelFormatter
    can_query_backend: bool = False


class GenericAutoscaler(Autoscaler):
    """Generic autoscaler
    """

    label_formatter: Any = SkyPilotLabelFormatter
    can_query_backend: bool = False


# Mapping of autoscaler type to autoscaler
AUTOSCALER_TYPE_TO_AUTOSCALER = {
    kubernetes_enums.KubernetesAutoscalerType.GKE: GKEAutoscaler,
    kubernetes_enums.KubernetesAutoscalerType.KARPENTER: KarpenterAutoscaler,
    kubernetes_enums.KubernetesAutoscalerType.COREWEAVE: CoreweaveAutoscaler,
    kubernetes_enums.KubernetesAutoscalerType.NEBIUS: NebiusAutoscaler,
    kubernetes_enums.KubernetesAutoscalerType.GENERIC: GenericAutoscaler,
}


def get_autoscaler(autoscaler_type: kubernetes_enums.KubernetesAutoscalerType):
    return AUTOSCALER_TYPE_TO_AUTOSCALER.get(autoscaler_type, Autoscaler)


def detect_accelerator_resource(
        context: Optional[str]) -> Tuple[bool, Set[str]]:
    """Checks if the Kubernetes cluster has GPU/TPU resource.

    Three types of accelerator resources are available which are each checked
    with amd.com/gpu, nvidia.com/gpu and google.com/tpu. If amd.com/gpu or nvidia.com/gpu resource is
    missing, that typically means that the Kubernetes cluster does not have
    GPUs or the amd/nvidia GPU operator and/or device drivers are not installed.

    Returns:
        bool: True if the cluster has GPU_RESOURCE_KEY or TPU_RESOURCE_KEY
            resource, False otherwise.
    """
    # Get the set of resources across all nodes
    cluster_resources: Set[str] = set()
    nodes = get_kubernetes_nodes(context=context, consistency=reads.CACHED)
    for node in nodes:
        cluster_resources.update(node.status.allocatable.keys())
    has_accelerator = (get_gpu_resource_key(context) in cluster_resources or
                       TPU_RESOURCE_KEY in cluster_resources or
                       NEURON_RESOURCE_KEY in cluster_resources)

    return has_accelerator, cluster_resources


@dataclasses.dataclass
class V1ObjectMeta:
    name: str
    labels: Dict[str, str]
    namespace: str = ''  # Used for pods, not nodes


@dataclasses.dataclass
class V1NodeAddress:
    type: str
    address: str


@dataclasses.dataclass
class V1NodeCondition:
    """Represents a Kubernetes node condition."""
    type: str
    status: str


@dataclasses.dataclass
class V1NodeStatus:
    allocatable: Dict[str, str]
    capacity: Dict[str, str]
    addresses: List[V1NodeAddress]
    conditions: List[V1NodeCondition]


@dataclasses.dataclass
class V1Taint:
    """Represents a Kubernetes node taint."""
    key: str
    effect: str
    value: Optional[str] = None


@dataclasses.dataclass
class V1NodeSpec:
    """Represents a Kubernetes node spec."""
    unschedulable: bool
    taints: List[V1Taint]


@dataclasses.dataclass
class V1Node:
    """Represents a Kubernetes node."""
    metadata: V1ObjectMeta
    status: V1NodeStatus
    spec: V1NodeSpec

    @classmethod
    def from_dict(cls, data: dict) -> 'V1Node':
        """Create V1Node from a dictionary."""
        spec_data = data.get('spec', {})
        return cls(metadata=V1ObjectMeta(
            name=data['metadata']['name'],
            labels=data['metadata'].get('labels', {}),
        ),
                   status=V1NodeStatus(
                       allocatable=data['status']['allocatable'],
                       capacity=data['status']['capacity'],
                       addresses=[
                           V1NodeAddress(type=addr['type'],
                                         address=addr['address'])
                           for addr in data['status'].get('addresses', [])
                       ],
                       conditions=[
                           V1NodeCondition(type=cond['type'],
                                           status=cond['status'])
                           for cond in data['status'].get('conditions', [])
                       ]),
                   spec=V1NodeSpec(unschedulable=spec_data.get(
                       'unschedulable', False),
                                   taints=[
                                       V1Taint(key=taint['key'],
                                               effect=taint['effect'],
                                               value=taint.get('value'))
                                       for taint in spec_data.get('taints', [])
                                   ]))

    def is_ready(self) -> bool:
        """Check if the node is ready based on its conditions.

        A node is considered ready if it has a 'Ready' condition with
        status 'True'.
        """
        for condition in self.status.conditions:
            if condition.type == 'Ready':
                return condition.status == 'True'
        return False

    def is_cordoned(self) -> bool:
        """Check if the node is cordoned based on its spec.unschedulable."""
        return self.spec.unschedulable

    def get_taints(
        self,
        exclude_cordon: bool = False,
        exclude_not_ready: bool = False,
        exclude_effects: Optional[List[str]] = None,
        exclude_keys: Optional[List[str]] = None,
        exclude_key_prefixes: Optional[List[str]] = None,
        tolerations: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Get the taints on the node.

        Args:
            exclude_cordon: Whether to exclude the cordon taint.
            exclude_not_ready: Whether to exclude the not ready taint.
            exclude_effects: The taint effects to exclude,
              e.g. ['PreferNoSchedule'].
            exclude_keys: The taint keys to exclude.
            exclude_key_prefixes: Taint key prefixes to exclude,
              e.g. ['node-role.kubernetes.io/'].
            tolerations: Optional list of Kubernetes toleration dicts
              (typically read from `kubernetes.pod_config.spec.tolerations`).
              When provided, each retained taint dict gains a
              `'tolerated': bool` key indicating whether any of the
              tolerations matches it (Kubernetes semantics).
              When omitted, returned dicts have no `'tolerated'` key
              (backwards-compatible with existing callers).

        Returns:
            List[Dict[str, Any]]: The taints on the node.
        """
        taints = []
        for t in self.spec.taints:
            if (exclude_cordon and
                    t.key == 'node.kubernetes.io/unschedulable' and
                    t.effect == 'NoSchedule'):
                continue
            if (exclude_not_ready and
                    t.key == 'node.kubernetes.io/unreachable' and
                (t.effect == 'NoSchedule' or t.effect == 'NoExecute')):
                continue
            if exclude_effects and t.effect in exclude_effects:
                continue
            if exclude_keys and t.key in exclude_keys:
                continue
            if exclude_key_prefixes and any(
                    t.key.startswith(p) for p in exclude_key_prefixes):
                continue
            taint_dict: Dict[str, Any] = {
                'key': t.key,
                'value': t.value if t.value else None,
                'effect': t.effect,
            }
            if tolerations is not None:
                taint_dict['tolerated'] = taint_is_tolerated(
                    taint_dict, tolerations)
            taints.append(taint_dict)
        return taints


def get_allowed_nodes_config(
        context: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Returns the allowed_nodes config for the given K8s context, or None.

    Reads from ~/.sky/config.yaml, respecting context_configs overrides.
    """
    return skypilot_config.get_effective_region_config(cloud='kubernetes',
                                                       region=context,
                                                       keys=('allowed_nodes',),
                                                       default_value=None)


def get_configured_tolerations(
        context: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
    """Returns the configured pod tolerations for the given K8s context.

    Reads `kubernetes.pod_config.spec.tolerations` (or `ssh.pod_config
    .spec.tolerations` for an `ssh-<pool>` context) from
    ~/.sky/config.yaml, respecting context_configs overrides. Returns
    `None` if no tolerations are configured (the case for the vast
    majority of setups) so downstream callers can pass the result
    through to `V1Node.get_taints(tolerations=...)` and get
    byte-identical output to today.

    Goes through `resolve_effective_pod_config` rather than fetching the
    `tolerations` leaf directly so the per-context list is merged onto
    the global one (Kubernetes-specific dict merge appends list
    entries — see `merge_k8s_configs`) and matches what an actual pod
    gets at scheduling time. Fetching the leaf directly would let a
    per-context list clobber the global one.

    SSH-pool contexts (`ssh-<pool>`) read from the `ssh` config namespace
    and need their `ssh-` prefix stripped before looking up
    `context_configs.<pool>` — both handled inside
    `resolve_effective_pod_config` when `cloud` is an SSH instance.
    Auto-detect from the context name to preserve the signature.

    Each toleration is a dict in standard Kubernetes shape, e.g.
    `{'key': 'workload_pool', 'operator': 'Equal', 'value': 'research',
      'effect': 'NoSchedule'}`.
    """
    # Pass `cloud=clouds.SSH()` for ssh-prefixed contexts so
    # `resolve_effective_pod_config` reads the `ssh.*` namespace and
    # strips the `ssh-` prefix before applying context overrides.
    cloud: Optional[clouds.Cloud] = (clouds.SSH() if context and
                                     context.startswith('ssh-') else None)
    pod_config = resolve_effective_pod_config(cluster_config_overrides={},
                                              cloud=cloud,
                                              context=context,
                                              check_references=False)
    spec = pod_config.get('spec') if isinstance(pod_config, dict) else None
    tolerations = spec.get('tolerations') if isinstance(spec, dict) else None
    if not isinstance(tolerations, list):
        return None
    # Filter to dict entries only — be defensive against malformed config.
    return [t for t in tolerations if isinstance(t, dict)]


# Coerce to str defensively — YAML can parse unquoted numbers/booleans
# as non-string types (e.g. `value: 123` → int), which would silently
# fail to match the K8s API's always-string taint fields. The
# `None`-explicit form rather than `str(x or '')` is what lets falsy-but-set
# values like `value: 0` and `value: false` survive the coercion
# (`str(0 or '')` would collapse to `''` and never match `'0'`).
#
# Booleans need special-casing because `str(True)` is Python-cased
# `'True'` but K8s stores taint values lowercase (`'true'` / `'false'`)
# — Go's YAML serializer (which K8s uses internally) always emits
# lowercase, and `kubectl taint nodes X foo=true:NoSchedule` stores
# `value: "true"`. Without the lowercase coercion, a config
# `value: true` (unquoted YAML → Python `True`) coerces to `'True'` and
# silently fails the exact string compare against the K8s `'true'`.
def _str_or_empty(v: Any) -> str:
    if v is None:
        return ''
    if isinstance(v, bool):
        return 'true' if v else 'false'
    return str(v)


def taint_is_tolerated(taint: Dict[str, Any],
                       tolerations: List[Dict[str, Any]]) -> bool:
    """Returns True if any of `tolerations` matches the given taint.

    Implements Kubernetes toleration semantics
    (https://kubernetes.io/docs/concepts/scheduling-eviction/taint-and-toleration/):

    - `operator: Equal` (the default if unset) requires the toleration's
      `key` and `value` to match the taint's `key` and `value` exactly.
    - `operator: Exists` requires the toleration's `key` to match the
      taint's `key`; the toleration's `value` is ignored.
    - An empty (or missing) `key` is only valid with `operator: Exists`
      and matches all taint keys (wildcard).
    - An empty (or missing) `effect` matches all taint effects;
      otherwise the toleration's `effect` must match the taint's `effect`
      exactly.

    Args:
        taint: A taint dict with at least `'key'` and `'effect'` keys
          (and optionally `'value'`), as produced by
          `V1Node.get_taints`.
        tolerations: List of toleration dicts (Kubernetes shape).

    Returns:
        True if at least one toleration in the list matches the taint.
    """
    taint_key = _str_or_empty(taint.get('key'))
    taint_effect = _str_or_empty(taint.get('effect'))
    taint_value = _str_or_empty(taint.get('value'))
    for tol in tolerations:
        if not isinstance(tol, dict):
            continue
        tol_effect = _str_or_empty(tol.get('effect'))
        if tol_effect and tol_effect != taint_effect:
            continue
        # `operator` is the only field where Equal is the documented
        # default per the K8s API spec, so a missing/empty value should
        # resolve to 'Equal' rather than ''.
        tol_op = _str_or_empty(tol.get('operator')) or 'Equal'
        tol_key = _str_or_empty(tol.get('key'))
        tol_value = _str_or_empty(tol.get('value'))
        if not tol_key:
            # Empty key is only valid with Exists; matches any key.
            if tol_op == 'Exists':
                return True
            continue
        if tol_key != taint_key:
            continue
        if tol_op == 'Exists':
            return True
        # Equal (default): values must match (treating absent value as '').
        if tol_value == taint_value:
            return True
    return False


def has_untolerated_taint(taints: Optional[List[Dict[str, Any]]]) -> bool:
    """Returns True if any taint in the list is NOT tolerated.

    Reads the `'tolerated'` flag previously attached to each taint dict by
    `V1Node.get_taints(tolerations=...)`. Taints without the flag (the
    backward-compatible shape from servers that don't know about
    tolerations, or callers that don't pass `tolerations=`) are treated as
    un-tolerated, matching the pre-toleration-aware behavior where any
    non-empty taint list made the node un-schedulable.

    This is the single source of truth for the "is this node tainted for
    user workloads?" predicate used by the catalog, `get_kubernetes_node_info`,
    and `sky show-gpus` aggregation.
    """
    if not taints:
        return False
    return any(not t.get('tolerated', False) for t in taints)


def _allowed_nodes_cache_key(context: Optional[str]) -> str:
    """The allowed_nodes config that get_kubernetes_nodes applies to context.

    Caches of results derived from the filtered nodes include it in their key.
    """
    if context is None:
        context = get_current_kube_config_context_name()
    return json.dumps(get_allowed_nodes_config(context),
                      sort_keys=True,
                      default=str)


def _filter_allowed_nodes(nodes: List[V1Node],
                          context: Optional[str] = None) -> List[V1Node]:
    """Filter nodes based on the allowed_nodes config.

    All criteria across all sub-fields are OR'd: a node is included if it
    matches ANY label key-value pair, ANY name, or ANY IP address.

    Args:
        nodes: List of V1Node objects to filter.
        context: K8s context name (for reading per-context config).

    Returns:
        Filtered list of nodes. Returns all nodes if no allowed_nodes
        config is set or if the config is empty.
    """
    config = get_allowed_nodes_config(context)
    if config is None:
        return nodes

    label_selector = config.get('label_selector', {})
    allowed_names = set(config.get('names', []))
    allowed_ips = set(config.get('ips', []))

    # If all sub-fields are empty, return all nodes (empty config = no filter).
    if not label_selector and not allowed_names and not allowed_ips:
        return nodes

    # Use a set to track already-added nodes and avoid duplicates when a
    # node matches multiple criteria.
    seen = set()
    filtered = []
    for node in nodes:
        if node.metadata.name in seen:
            continue

        matched = False

        # Check each label key-value pair (OR'd: match if ANY pair matches).
        if label_selector:
            for key, value in label_selector.items():
                if node.metadata.labels.get(key) == value:
                    matched = True
                    break

        # Check node name.
        if not matched and allowed_names:
            if node.metadata.name in allowed_names:
                matched = True

        # Check IPs (matches against any address type: InternalIP,
        # ExternalIP, etc.).
        if not matched and allowed_ips:
            node_ips = {addr.address for addr in node.status.addresses}
            if node_ips & allowed_ips:
                matched = True

        if matched:
            seen.add(node.metadata.name)
            filtered.append(node)

    return filtered


def inject_allowed_nodes_affinity(
    pod_spec: Dict[str, Any],
    allowed_nodes_config: Optional[Dict[str, Any]],
    context: Optional[str] = None,
) -> Dict[str, Any]:
    """Inject nodeAffinity constraints for allowed_nodes into a pod spec.

    Ensures pods are only scheduled on nodes permitted by the allowed_nodes
    config. Builds one matchExpression per criterion:

    - Each label key-value pair becomes a label expression (autoscaler-
      friendly: new nodes matching the label are automatically eligible).
    - Names/IPs are resolved to a single kubernetes.io/hostname In
      expression (static snapshot at scheduling time).

    These expressions are then cross-producted with the existing
    nodeSelectorTerms. Since K8s OR's across terms but AND's within a
    term, this correctly expresses:

        existing_constraints AND (label1 OR label2 OR hostname_set)

    For example, with GPU affinity + label_selector {pool: gpu} +
    names [node-01]:

        (GPU AND pool=gpu) OR (GPU AND hostname in [node-01])

    Args:
        pod_spec: The pod spec dict (pod_spec['spec'] level, containing
            'affinity', 'containers', etc.).
        allowed_nodes_config: The allowed_nodes config dict, or None.
        context: K8s context for resolving nodes when names/IPs are used.

    Returns:
        The modified pod_spec (also modified in-place).
    """
    if allowed_nodes_config is None:
        return pod_spec

    label_selector = allowed_nodes_config.get('label_selector', {})
    has_names_or_ips = bool(
        allowed_nodes_config.get('names') or allowed_nodes_config.get('ips'))

    # Nothing to do if the config is completely empty.
    if not label_selector and not has_names_or_ips:
        return pod_spec

    # Build a list of matchExpression entries — one per allowed_nodes
    # criterion. Each entry represents one OR'd alternative. Labels are
    # forwarded directly (autoscaler-friendly: new nodes matching the
    # label are automatically eligible). Names/IPs are resolved to a
    # kubernetes.io/hostname In expression (static snapshot).
    allowed_exprs: List[Dict[str, Any]] = []

    for key, value in label_selector.items():
        allowed_exprs.append({
            'key': key,
            'operator': 'In',
            'values': [value],
        })

    if has_names_or_ips:
        # Resolve node names and IPs to kubernetes.io/hostname values.
        # This label is set by the kubelet and may differ from
        # node.metadata.name in some setups, so we look it up from
        # the actual node objects rather than assuming equality.
        allowed_names = set(allowed_nodes_config.get('names', []))
        allowed_ips = set(allowed_nodes_config.get('ips', []))
        all_nodes = get_kubernetes_nodes(context=context,
                                         consistency=reads.CACHED)
        hostnames = set()
        for node in all_nodes:
            matched = False
            if node.metadata.name in allowed_names:
                matched = True
            if not matched and allowed_ips:
                node_ips = {a.address for a in node.status.addresses}
                if node_ips & allowed_ips:
                    matched = True
            if matched:
                hostnames.add(
                    node.metadata.labels.get('kubernetes.io/hostname',
                                             node.metadata.name))
        if not hostnames and not label_selector:
            raise exceptions.ResourcesUnavailableError(
                'No Kubernetes nodes match the allowed_nodes filter '
                'in ~/.sky/config.yaml. Check your allowed_nodes '
                'configuration.')
        if hostnames:
            allowed_exprs.append({
                'key': 'kubernetes.io/hostname',
                'operator': 'In',
                'values': sorted(hostnames),
            })

    if not allowed_exprs:
        return pod_spec

    # Cross-product the allowed expressions with existing nodeSelectorTerms.
    # Each allowed expression becomes a separate term (OR'd by K8s), and
    # within each term the expression is AND'd with existing constraints
    # (e.g., GPU label). This correctly expresses:
    #   existing_constraints AND (criterion1 OR criterion2 OR ...)
    affinity = pod_spec.setdefault('affinity', {})
    node_affinity = affinity.setdefault('nodeAffinity', {})
    required = node_affinity.setdefault(
        'requiredDuringSchedulingIgnoredDuringExecution', {})
    existing_terms = required.get('nodeSelectorTerms', [])

    base_terms = existing_terms if existing_terms else [{}]
    new_terms = []
    for expr in allowed_exprs:
        for term in base_terms:
            new_term = copy.deepcopy(term)
            new_term.setdefault('matchExpressions', []).append(expr)
            new_terms.append(new_term)
    required['nodeSelectorTerms'] = new_terms

    return pod_spec


def get_kubernetes_nodes(
        *,
        context: Optional[str] = None,
        consistency: reads.Consistency = reads.FRESH) -> List[V1Node]:
    """Gets the kubernetes nodes in the context.

    If context is None, gets the nodes in the current context.

    If allowed_nodes is configured in ~/.sky/config.yaml, the returned list
    is filtered to only include nodes matching the config. All criteria
    (labels, names, IPs) are OR'd.

    Args:
        context: Kubernetes context.
        consistency: reads.Cached(max_age) or reads.FRESH.
    """
    if context is None:
        context = get_current_kube_config_context_name()
    nodes = _get_unfiltered_kubernetes_nodes(context=context,
                                             consistency=consistency)
    # allowed_nodes is part of the request's config, so the cached list is
    # filtered on every call.
    return _filter_allowed_nodes(nodes, context)


def _get_unfiltered_kubernetes_nodes(
        *, context: Optional[str],
        consistency: reads.Consistency) -> List[V1Node]:
    if not plugin_extensions.ClusterStateSource.is_registered():
        # Every read goes to the API server, so one list serves both.
        consistency = reads.FRESH
    return _list_nodes(context=context, consistency=consistency)


@annotations.lru_cache(scope='request', maxsize=10)
def _list_nodes(*, context: Optional[str],
                consistency: reads.Consistency) -> List[V1Node]:
    return reads.list_objects(context,
                              reads.NODES,
                              consistency=consistency,
                              convert=V1Node.from_dict).items


get_kubernetes_nodes.cache_clear = (  # type: ignore[attr-defined]
    _list_nodes.cache_clear)


def _iter_terminated_states(cs):
    """Yield a container status's current then previous terminated state.

    Skips states that are absent. Both are checked because an OOMKilled
    container that has since restarted records the kill only in ``last_state``.
    """
    for term in (cs.state.terminated if cs.state else None,
                 cs.last_state.terminated if cs.last_state else None):
        if term is not None:
            yield term


# Docs section for the config that caps a pod's memory at its request.
SET_POD_RESOURCE_LIMITS_DOC_URL = (
    'https://docs.skypilot.co/en/latest/reference/config.html'
    '#kubernetes-set-pod-resource-limits')

# Appended to an OOMKilled reason when the killed container declared no memory
# limit. Produced by the reason builders here and in
# sky/provision/kubernetes/instance.py, and matched by KUBERNETES_FAILURE_HINTS
# below. The marker is the only channel those two ends share: the hint lookup
# only ever sees a reason string, never the pod (e.g. the managed-jobs details
# column formats a reason read back from the jobs database), so the
# distinction has to travel in the text.
NO_MEMORY_LIMIT_MARKER = 'no memory limit set'


def _find_container(pod: 'kubernetes_models.V1Pod',
                    container_name: Optional[str]) -> Optional[Any]:
    """The named container from the pod *spec*, or None if it is not there."""
    spec = getattr(pod, 'spec', None)
    for container in (getattr(spec, 'containers', None) or []):
        if getattr(container, 'name', None) == container_name:
            return container
    return None


def _container_memory_limit(container: Any) -> Optional[str]:
    """The memory limit `container` declares, or None if it declares none.

    Reads the pod *spec*, not its status: a container with no
    ``resources.limits.memory`` is unbounded, so its own cgroup can never
    OOM-kill it.
    """
    resources = getattr(container, 'resources', None)
    limits = getattr(resources, 'limits', None) or {}
    return limits.get('memory')


def is_unbounded_oom(reason: Optional[str], pod: 'kubernetes_models.V1Pod',
                     container_name: Optional[str]) -> bool:
    """Whether an OOM kill hit a container that had no memory limit.

    A container that OOMs *with* a limit exceeded a cap it asked for, and the
    fix is to ask for more. One that OOMs *without* a limit was never capped:
    it grew until the node ran out of memory and the kernel reclaimed it, which
    can take other pods on that node down too. Same `OOMKilled` reason, two
    different failures, two different fixes -- hence the distinction.

    False when the container is not in the pod spec: we cannot confirm it was
    unbounded, and a confidently wrong node-level hint is worse than the
    generic OOM one.
    """
    if reason != 'OOMKilled':
        return False
    container = _find_container(pod, container_name)
    if container is None:
        return False
    return _container_memory_limit(container) is None


def annotate_oom_reason(reason: Optional[str], pod: 'kubernetes_models.V1Pod',
                        container_name: Optional[str]) -> str:
    """Tag `reason` with NO_MEMORY_LIMIT_MARKER if it is an unbounded OOM."""
    if not is_unbounded_oom(reason, pod, container_name):
        return reason or ''
    return f'{reason} ({NO_MEMORY_LIMIT_MARKER})'


def disruption_reason(reason: str, message: str, pod: Any) -> str:
    """A pod's DisruptionTarget condition, with the node it was on.

    The condition says how the pod was disrupted (taint manager, eviction API,
    scheduler preemption) but not where; the node is what a user checks next.
    """
    text = f'Disrupted: {reason}'
    if message:
        text += f' ({message})'
    node = getattr(getattr(pod, 'spec', None), 'node_name', None)
    if isinstance(node, str) and node:
        text += f' on node {node}'
    return text


def get_condensed_pod_reason(pod: 'kubernetes_models.V1Pod') -> str:
    """Condense a pod failure into a single-line user-facing summary.

    Checks pod conditions and container statuses to produce a concise reason
    string suitable for display (e.g. 'OOMKilled (exit code 137)'). Always
    returns a string; falls back to 'Terminated unexpectedly' when no specific
    cause is found.
    """
    if pod.status is None:
        return 'Terminated unexpectedly'
    # Check pod conditions for preemption/disruption (highest priority).
    if pod.status.conditions:
        for condition in pod.status.conditions:
            reason = condition.reason or 'Unknown reason'
            message = condition.message or ''
            if condition.type == 'TerminationTarget':
                summary = f'Preempted by Kueue: {reason}'
                if message:
                    summary += f' ({message})'
                return summary
            if condition.type == 'DisruptionTarget':
                return disruption_reason(reason, message, pod)

    # Pod-level kubelet reason (e.g. 'Evicted' for ephemeral-storage / disk /
    # memory pressure, 'Preempted', 'Shutdown'). This is the authoritative
    # cause when set; container-level failures (e.g. OOMKilled) do not populate
    # it, so they still fall through to the container checks below.
    pod_status_reason = getattr(pod.status, 'reason', None)
    if pod_status_reason:
        pod_status_message = getattr(pod.status, 'message', None) or ''
        return f'{pod_status_reason}: {pod_status_message}'.rstrip(': ')

    # Check container statuses for waiting states (ImagePullBackOff, etc.).
    if pod.status.container_statuses:
        for cs in pod.status.container_statuses:
            if cs.state.waiting is not None:
                waiting = cs.state.waiting
                if waiting.reason and waiting.reason not in (
                        'ContainerCreating', 'PodInitializing'):
                    msg = waiting.message or ''
                    return f'{waiting.reason}: {msg}'.rstrip(': ')

    # Check container statuses for terminated states (OOMKilled, Error, etc.),
    # both the current state and the previous run (last_state).
    if pod.status.container_statuses:
        for cs in pod.status.container_statuses:
            for term in _iter_terminated_states(cs):
                if term.exit_code != 0:
                    if term.reason:
                        detail = f'exit code {term.exit_code}'
                        if is_unbounded_oom(term.reason, pod, cs.name):
                            detail += f', {NO_MEMORY_LIMIT_MARKER}'
                        return f'{term.reason} ({detail})'
                    return f'Terminated with exit code {term.exit_code}'

    return 'Terminated unexpectedly'


def pod_terminated_abnormally(pod: 'kubernetes_models.V1Pod') -> bool:
    """True if the pod failed or any container terminated with a nonzero exit.

    Used to avoid emitting a spurious reason for a pod that merely finished
    successfully (e.g. an exec lost a race against a clean Completed pod).
    """
    if pod.status is None:
        return False
    if pod.status.phase == 'Failed':
        return True
    for cs in (pod.status.container_statuses or []):
        if any(term.exit_code != 0 for term in _iter_terminated_states(cs)):
            return True
        # OOMKilled while restarting shows up as a waiting CrashLoopBackOff.
        waiting = cs.state.waiting if cs.state else None
        if waiting is not None and waiting.reason == 'CrashLoopBackOff':
            return True
    return False


# Canonical Kubernetes failure-reason -> remediation hint table, shared by the
# provision-failure formatter (sky/backends/cloud_vm_ray_backend.py, via
# match_kubernetes_failure_hint) and the pod-OOM diagnosis path
# (diagnose_terminated_pod). Each entry maps a list of case-sensitive tokens to
# a hint; a token matches a failure reason that names it, not one that merely
# contains it inside a longer word (see reason_matches_failure_token). A hint
# may contain a literal `{dashboard_url}` token; callers that can resolve the
# dashboard URL substitute the real URL, others fall back to a generic phrase.
KUBERNETES_FAILURE_HINTS: List[Tuple[List[str], str]] = [
    (['ImagePullBackOff', 'ErrImagePull'],
     'To fix: Verify the image tag exists and registry credentials are configured.'
    ),
    # NO_MEMORY_LIMIT_MARKER must precede 'OOMKilled': an unbounded-OOM reason
    # contains both, and the first match wins.
    ([NO_MEMORY_LIMIT_MARKER],
     'The container had no memory limit and the node ran out of memory. '
     'To fix: set `kubernetes.set_pod_resource_limits`: '
     f'{SET_POD_RESOURCE_LIMITS_DOC_URL}'),
    (['OOMKilled'],
     'The container ran out of memory. To fix: Increase the memory request with '
     '`resources.memory` in your task YAML; if `kubernetes.'
     'set_pod_resource_limits` is set, the memory limit scales with it.'),
    # 'ephemeral' must precede 'Evicted': an ephemeral-storage eviction reason
    # contains both, and the first match wins.
    (['ephemeral'],
     'The pod exceeded its ephemeral (local) storage limit and was evicted. '
     'To fix: Increase `resources.disk_size` in your task YAML.'),
    (['Evicted'],
     'The pod was evicted by the node under resource pressure. To fix: Increase the '
     'relevant request (`resources.memory` or `resources.disk_size`) '
     'in your task YAML.'),
    (['Insufficient'],
     'The cluster does not have enough free resources. To fix: View node '
     'allocations at {dashboard_url} or run `kubectl describe nodes`.'),
    (['FailedMount', 'FailedAttachVolume'],
     'A volume could not be attached or mounted to the pod. To fix: Verify '
     'the volume/PVC configuration (existence, storage class, access mode) '
     'and that any referenced secrets or configmaps exist; run '
     '`kubectl describe pod <pod-name>` for the full mount error.'),
]


def reason_matches_failure_token(reason: str, token: str) -> bool:
    """Whether `reason` names `token`, rather than merely containing it.

    Kubernetes reasons are camelCase identifiers, so a plain substring test
    also fires on any longer word a token happens to sit inside. A queue
    controller evicting an admitted workload leaves
    `WorkloadEvictedDueToPodsReadyTimeout`, which contains 'Evicted': matching
    it hands that user the node-pressure remediation ("increase
    `resources.memory` or `resources.disk_size`"), which cannot fix a queue
    eviction. So a match may not run on into the surrounding word: the
    characters adjoining it may not extend the token's alphanumeric edges.
    'Evicted:' and 'Pod Evicted' still match; 'WorkloadEvictedDueTo...' and
    'PodEvicted' no longer do.

    Only edges that are alphanumeric are anchored, so a token wrapped in
    punctuation still matches -- notably the multi-word
    NO_MEMORY_LIMIT_MARKER inside 'OOMKilled (exit code 137, no memory limit
    set)'.
    """
    if not token:
        return False
    pattern = re.escape(token)
    if token[0].isalnum():
        pattern = r'(?<![0-9A-Za-z])' + pattern
    if token[-1].isalnum():
        pattern = pattern + r'(?![0-9A-Za-z])'
    return re.search(pattern, reason) is not None


def match_kubernetes_failure_hint(reason: str) -> Optional[str]:
    """Return the remediation hint whose tokens match `reason`, or None.

    A token matches when `reason` names it as a word of its own; see
    reason_matches_failure_token. The returned hint may contain a literal
    `{dashboard_url}` token for the caller to substitute.
    """
    for tokens, hint in KUBERNETES_FAILURE_HINTS:
        if any(reason_matches_failure_token(reason, token) for token in tokens):
            return hint
    return None


def match_kubernetes_failure_hint_text(reason: str) -> Optional[str]:
    """Like match_kubernetes_failure_hint, but ready to display.

    Resolves the `{dashboard_url}` token to a generic phrase, for callers
    without a server context to build a real URL. Returns the hint or None.
    """
    hint = match_kubernetes_failure_hint(reason)
    if hint is None:
        return None
    return hint.replace('{dashboard_url}', 'the SkyPilot dashboard infra page')


def get_failure_hint_reasons() -> List[str]:
    """The reason tokens KUBERNETES_FAILURE_HINTS recognizes, flattened.

    A reason naming one of these names a specific failure cause (since we
    carry a remediation hint for it). Callers that gate work on "is the cause
    already specific" can derive from this instead of duplicating the list;
    they should test them with reason_matches_failure_token, so that a token
    buried in a longer word does not count for them either.
    """
    return [token for tokens, _ in KUBERNETES_FAILURE_HINTS for token in tokens]


def event_last_observed(event: Any) -> Optional[float]:
    """When ``event`` was last observed, in unix seconds; None if unknown.

    Prefers the last-observed time over the creation time. Kubernetes folds a
    repeated event back into the original object -- bumping ``count`` and
    ``last_timestamp`` (``series.last_observed_time`` on the events.k8s.io
    path) while ``metadata.creation_timestamp`` stays pinned to the first
    occurrence -- so the creation time says when a condition started, and only
    the last-observed time says whether it is still happening.
    """
    series = getattr(event, 'series', None)
    ts = (getattr(series, 'last_observed_time', None) or
          getattr(event, 'last_timestamp', None) or
          getattr(event, 'event_time', None) or
          getattr(getattr(event, 'metadata', None), 'creation_timestamp', None))
    if not isinstance(ts, datetime.datetime):
        # Absent, or a field the API server did not populate.
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return ts.timestamp()


# How far before a pod was created an event may have been observed and still
# be treated as evidence about that pod. Kubernetes keeps Events for an hour
# by default and SkyPilot's pod names are a function of the cluster name, so a
# relaunch inherits the events of the pod it replaces: with no lower bound, a
# pod deleted by a user could be reported as the queue eviction that removed
# the *previous* incarnation. The allowance absorbs the skew between the
# component that stamps an event (a kubelet, a controller) and the API server
# that stamped the pod the bound comes from -- and this process's clock, on
# the paths where when the launch started is the only bound available. It is
# deliberately small, because anything larger reaches back into the previous
# pod.
POD_EVENT_CLOCK_SKEW_SECONDS = 60

# Pod-event reasons that name *why* a pod was deleted, mapped to
# (decisiveness, how the reason is reported). The events are ranked by
# decisiveness rather than by recency because the informative event is
# usually not the last one: the kubelet's generic 'Killing' follows whatever
# actually caused the deletion, and would otherwise shadow it. The reported
# form matches the '<Reason>: <message>' shape get_condensed_pod_reason
# produces from a pod status, so a caller reads the same sentence whether the
# pod is still there or only its events are.
#
# The Kueue entries were verified against Kueue v0.19.3. On eviction the pod
# integration writes a TerminationTarget condition and deletes the pod
# (pkg/controller/jobs/pod/pod_controller.go, (*Pod).Stop), and the job
# framework emits a Normal 'Stopped' event on every pod it stopped, whose
# message is the eviction message -- 'Exceeded the PodsReady timeout
# <namespace>/<workload>' for a waitForPodsReady timeout, 'Preempted to
# accommodate a workload (UID: ...) due to <reason>; ...' for preemption
# (pkg/controller/jobframework/reconciler.go, stopJob).
_POD_DELETION_EVENT_REASONS: Dict[str, Tuple[int, str]] = {
    'NodeNotReady': (1, 'NodeNotReady'),
    'TaintManagerEviction': (2, 'TaintManagerEviction'),
    'DeletingNode': (3, 'DeletingNode'),
    # The kubelet's eviction manager emits this as a Warning ('The node was
    # low on resource: ...'), but drain controllers reuse the reason -- a node
    # autoscaler consolidating a node emits a Normal 'Evicted' for every pod
    # it drains -- so the event's own message is left to name whoever did it.
    'Evicted': (4, 'Evicted'),
    'ExcessPodDeleted': (5, 'ExcessPodDeleted'),
    'Preempted': (6, 'Preempted'),
    # Kueue's eviction event. Reported with its actor, because 'Stopped' on
    # its own reads like the user stopped something.
    'Stopped': (7, 'Stopped by Kueue'),
}

# Reasons that say a pod was on its way out without saying who deleted it, or
# why. These are reported as context -- the last thing said about the pod --
# and never as the cause: the kubelet emits 'Killing' for every deletion,
# including the ones nothing explains, so treating it as an answer would
# replace "no cause could be derived", which is what sends a user looking at
# their own controllers, with a restatement of the deletion.
_POD_DELETION_CONTEXT_EVENT_REASONS = frozenset({'Killing'})


def events_since(events: List[Any],
                 since: Optional[datetime.datetime]) -> List[Any]:
    """The events that can be evidence about the pod that exists now.

    Events the API server left without a usable timestamp are kept: not
    knowing when something happened is not evidence that it happened before
    the pod did.
    """
    if since is None:
        return events
    cutoff = since.timestamp() - POD_EVENT_CLOCK_SKEW_SECONDS
    kept = []
    for event in events:
        observed_at = event_last_observed(event)
        if observed_at is None or observed_at >= cutoff:
            kept.append(event)
    return kept


def reason_from_pod_events(
        events: List[Any],
        since: Optional[datetime.datetime] = None) -> Optional[str]:
    """Why a pod was deleted, from its own events; None if not derivable.

    Only events that name a deletion cause count, because what comes back is
    reported as the cause; everything else a deleted pod's events hold -- the
    scheduler's complaint that it could not place the pod, the kubelet's note
    that it is stopping the containers -- describes the state the pod was in
    when somebody deleted it, not the deletion.

    Kubernetes Events are separate objects with their own TTL (an hour by
    default), so they outlive the pod they describe. That is what makes this
    usable at all where it matters most: by the time we look, the pod object
    itself is exactly the thing that no longer exists. ``since`` is when the
    pod that is being explained was created, and drops the events of whatever
    held the same pod name before it. ``events`` are expected newest-first,
    which is what decides between two events of equal rank.
    """
    event = pod_deletion_event(events, since)
    if event is None:
        return None
    reported_as = _POD_DELETION_EVENT_REASONS[event.reason][1]
    message = (event.message or '').strip()
    return f'{reported_as}: {message}' if message else reported_as


def is_cancelled_taint_eviction(reason: Optional[str],
                                message: Optional[str]) -> bool:
    """A taint eviction that did not happen.

    The taint manager emits it when the taint is lifted before the pod's
    tolerationSeconds run out, or when something else deletes the pod first.
    """
    return (reason == 'TaintManagerEviction' and
            (message or '').startswith('Cancelling deletion'))


def pod_deletion_event(events: List[Any],
                       since: Optional[datetime.datetime] = None) -> Any:
    """The event that best names why a pod was deleted, or None.

    The event behind ``reason_from_pod_events``, for callers that word the
    cause themselves.
    """
    best_rank = 0
    best_event = None
    for event in events_since(events, since):
        if is_cancelled_taint_eviction(event.reason, event.message):
            continue
        ranked = _POD_DELETION_EVENT_REASONS.get(event.reason)
        if ranked is not None and ranked[0] > best_rank:
            best_rank = ranked[0]
            best_event = event
    return best_event


def last_pod_event_context(
        events: List[Any],
        since: Optional[datetime.datetime] = None) -> Optional[str]:
    """The last thing said about a pod, when nothing said why it was deleted.

    A pod still waiting to be scheduled always carries the scheduler's
    FailedScheduling complaint, and a deleted one carries the kubelet's
    'Killing'. Neither says why anybody deleted the pod, so they are offered
    for what they are -- the last thing said about it -- and the caller still
    says plainly that no cause could be derived.
    """
    for event in events_since(events, since):
        # Events arrive newest-first.
        if (event.type == 'Warning' or
                event.reason in _POD_DELETION_CONTEXT_EVENT_REASONS):
            message = (event.message or '').strip()
            reason = event.reason or 'Unknown'
            return f'{reason}: {message}' if message else reason
    return None


def _with_failure_hint(message: str, reason: str) -> str:
    """Append the remediation hint `reason` earns, when it earns one."""
    hint = match_kubernetes_failure_hint_text(reason)
    if hint is not None:
        message += f'\nHint: {hint}'
    return message


def _kai_eviction_reason(context: Optional[str], namespace: str, pod_name: str,
                         pod: Optional[Any]) -> Optional[str]:
    """Why KAI evicted the pod, or None; ``pod`` is its object, if it exists."""
    # In-function import: kai imports this module.
    # pylint: disable-next=import-outside-toplevel
    from sky.provision.kubernetes import kai
    if pod is None:
        return kai.eviction_reason(context, namespace, pod_name, since=None)
    if kai.POD_GROUP_ANNOTATION not in (pod.metadata.annotations or {}):
        return None
    return kai.eviction_reason(context,
                               namespace,
                               pod_name,
                               since=pod.metadata.creation_timestamp)


def _diagnose_deleted_pod(context: Optional[str], namespace: str,
                          pod_name: str) -> Optional[str]:
    """Why a pod that no longer exists was deleted; None when nothing says.

    The pod's events outlive the pod, and for one that something else deleted
    -- a queue controller evicting the workload, the taint manager, a node
    going away -- they are the only record left of who did it.
    """
    try:
        events = reads.core_api(
            context, consistency=reads.CACHED).list_namespaced_event(
                namespace,
                field_selector=(f'involvedObject.kind=Pod,'
                                f'involvedObject.name={pod_name}'),
                _request_timeout=kubernetes.API_TIMEOUT).items
        events = sorted(events,
                        key=lambda event: event.metadata.creation_timestamp,
                        reverse=True)
    except Exception:  # pylint: disable=broad-except
        return None
    reason = reason_from_pod_events(events)
    if reason is None:
        reason = _kai_eviction_reason(context, namespace, pod_name, pod=None)
    if reason is None:
        # A pod that is merely absent is not news: every `sky down` leaves
        # one, and the caller asks about all of them.
        return None
    return _with_failure_hint(f'Pod {pod_name} was deleted: {reason}.', reason)


# A container's own output explains a failure only when the process exited by
# itself. OOMKilled and evictions are decided outside it, so its log would be
# noise there.
_SELF_EXIT_REASON = 'Error'
_ERROR_LOG_TAIL_LINES = 50
# The last line of a Python traceback, where its message starts.
_EXCEPTION_LINE = re.compile(r'^[A-Za-z_][\w.]*(Error|Exception): ')


def _self_exit_output(context: Optional[str], namespace: str, pod_name: str,
                      pod: 'kubernetes_models.V1Pod') -> Optional[str]:
    """What a container that exited with an error last printed, or None.

    A failure raised in a container's own command -- not an exec -- leaves
    its explanation only in the container log; the caller would otherwise
    report just "Error (exit code 1)".
    """
    for cs in (pod.status.container_statuses or []):
        for state, previous in ((cs.state, False), (cs.last_state, True)):
            term = state.terminated if state else None
            if (term is None or term.exit_code == 0 or
                    term.reason != _SELF_EXIT_REASON):
                continue
            try:
                log = kubernetes.core_api(context).read_namespaced_pod_log(
                    pod_name,
                    namespace,
                    container=cs.name,
                    previous=previous,
                    tail_lines=_ERROR_LOG_TAIL_LINES,
                    _request_timeout=kubernetes.API_TIMEOUT)
            except Exception:  # pylint: disable=broad-except
                return None
            if not isinstance(log, str):
                return None
            lines = log.rstrip().splitlines()
            first = max(0, len(lines) - 10)
            for i in range(len(lines) - 1, -1, -1):
                if _EXCEPTION_LINE.match(lines[i]):
                    first = i
                    break
            tail = '\n'.join(lines[first:]).strip()
            if not tail:
                return None
            return f'{constants.CONTAINER_OUTPUT_MARKER} {cs.name}:\n{tail}'
    return None


def diagnose_terminated_pod(context: Optional[str], namespace: str,
                            pod_name: str) -> Optional[str]:
    """Best-effort diagnosis of a pod that an exec/attach found already gone.

    Reads the pod and, if it terminated abnormally, returns a user-facing
    message including the condensed reason (e.g. OOMKilled) and a remediation
    hint when one applies. When the pod no longer exists, falls back to its
    events, which outlive it and are the only place a deletion by something
    else is recorded. Returns None if the pod is healthy, finished cleanly, or
    cannot be explained -- this is purely additive context, so it must never
    raise.
    """
    try:
        pod = reads.core_api(context,
                             consistency=reads.CACHED).read_namespaced_pod(
                                 pod_name,
                                 namespace,
                                 _request_timeout=kubernetes.API_TIMEOUT)
    except kubernetes.api_exception() as e:
        if getattr(e, 'status', None) != 404:
            return None
        return _diagnose_deleted_pod(context, namespace, pod_name)
    except Exception:  # pylint: disable=broad-except
        return None
    # Checked first: a pod KAI is deleting may not show as terminated yet, and
    # once it does, the exit status KAI caused reads as the workload failing.
    eviction = _kai_eviction_reason(context, namespace, pod_name, pod)
    if eviction is not None:
        return f'Pod {pod_name} terminated: {eviction}.'
    if not pod_terminated_abnormally(pod):
        return None
    reason = get_condensed_pod_reason(pod)
    msg = _with_failure_hint(f'Pod {pod_name} terminated: {reason}.', reason)
    output = _self_exit_output(context, namespace, pod_name, pod)
    if output is not None:
        msg += f'\n{output}'
    return msg


@dataclasses.dataclass
class V1PodStatus:
    phase: str


@dataclasses.dataclass
class V1ResourceRequirements:
    requests: Optional[Dict[str, str]]


@dataclasses.dataclass
class V1Container:
    resources: V1ResourceRequirements


@dataclasses.dataclass
class V1PodSpec:
    containers: List[V1Container]
    node_name: Optional[str]


@dataclasses.dataclass
class V1Pod:
    metadata: V1ObjectMeta
    status: V1PodStatus
    spec: V1PodSpec

    @classmethod
    def from_dict(cls, data: dict) -> 'V1Pod':
        """Create V1Pod from a dictionary."""
        return cls(metadata=V1ObjectMeta(
            name=data['metadata']['name'],
            labels=data['metadata'].get('labels', {}),
            namespace=data['metadata'].get('namespace'),
        ),
                   status=V1PodStatus(phase=data['status'].get('phase'),),
                   spec=V1PodSpec(
                       node_name=data['spec'].get('nodeName'),
                       containers=[
                           V1Container(resources=V1ResourceRequirements(
                               requests=container.get('resources', {}).get(
                                   'requests') or None))
                           for container in data['spec'].get('containers', [])
                       ]))


def get_allocated_resources_by_node(
    *,
    context: Optional[str] = None,
    consistency: reads.Consistency = reads.FRESH,
) -> Tuple[Dict[str, int], Dict[str, Tuple[float, float]]]:
    """Gets allocated GPU, CPU, and memory by each node by fetching pods in
    all namespaces in kubernetes cluster indicated by context.

    This function combines GPU and CPU/memory allocation tracking into a single
    API call for better performance.

    Args:
        context: Kubernetes context.
        consistency: reads.Cached(max_age) or reads.FRESH.

    Returns:
        Tuple of (allocated_gpu_qty_by_node, allocated_cpu_memory_by_node):
        - allocated_gpu_qty_by_node: Dict mapping node name to allocated GPU count
        - allocated_cpu_memory_by_node: Dict mapping node name to (allocated_cpu, allocated_memory_gb) tuple
    """
    if context is None:
        context = get_current_kube_config_context_name()
    non_included_pod_statuses = POD_STATUSES.copy()
    status_filters = list(_ALLOCATING_POD_PHASES)
    if status_filters is not None:
        non_included_pod_statuses -= set(status_filters)
        field_selector = ','.join(
            [f'status.phase!={status}' for status in non_included_pod_statuses])

    result = reads.list_objects(context,
                                reads.PODS,
                                field_selector=field_selector,
                                consistency=consistency,
                                convert=V1Pod.from_dict)
    return _sum_allocated_resources_by_node(result.items, context)


def _sum_allocated_resources_by_node(
    pods: Iterable[V1Pod],
    context: Optional[str],
    gpu_resource_key: Optional[str] = None,
) -> Tuple[Dict[str, int], Dict[str, Tuple[float, float]]]:
    """Sums the accelerators, CPU and memory that Running and Pending pods
    request on each node.

    See get_allocated_resources_by_node() for the return values.
    """
    allocated_qty_by_node: Dict[str, int] = collections.defaultdict(int)
    allocated_cpu_memory_by_node: Dict[str, Tuple[
        float, float]] = collections.defaultdict(lambda: (0.0, 0.0))
    for pod in pods:
        if pod.status.phase not in _ALLOCATING_POD_PHASES:
            continue
        if should_exclude_pod_from_gpu_allocation(pod):
            logger.debug(
                f'Excluding pod {pod.metadata.name} from resource count '
                f'calculations on node {pod.spec.node_name}')
            continue
        if not pod.spec.node_name:
            continue

        # Iterate over all the containers in the pod and sum the resources
        pod_allocated_qty = 0
        pod_allocated_cpu = 0.0
        pod_allocated_memory_gb = 0.0
        for container in pod.spec.containers:
            if container.resources.requests:
                requests = container.resources.requests
                # Parse GPU
                pod_allocated_qty += get_node_accelerator_count(
                    context, requests, gpu_resource_key=gpu_resource_key)
                # Parse CPU
                if 'cpu' in requests:
                    pod_allocated_cpu += parse_cpu_or_gpu_resource_to_float(
                        requests['cpu'])
                # Parse memory
                if 'memory' in requests:
                    pod_allocated_memory_gb += parse_memory_resource(
                        requests['memory'], unit='G')

        if pod_allocated_qty > 0:
            allocated_qty_by_node[pod.spec.node_name] += pod_allocated_qty
        if pod_allocated_cpu > 0 or pod_allocated_memory_gb > 0:
            current_cpu, current_memory = allocated_cpu_memory_by_node[
                pod.spec.node_name]
            allocated_cpu_memory_by_node[pod.spec.node_name] = (
                current_cpu + pod_allocated_cpu,
                current_memory + pod_allocated_memory_gb)
    return allocated_qty_by_node, allocated_cpu_memory_by_node


def get_allocated_qty_by_node_and_key(
    *,
    context: Optional[str] = None,
    consistency: reads.Consistency = reads.FRESH,
) -> Dict[str, Dict[str, int]]:
    """Gets the quantity of each extended resource that Running and Pending
    pods request on each node, keyed by node name and then resource key."""
    if context is None:
        context = get_current_kube_config_context_name()
    pods = reads.list_objects(context,
                              reads.PODS,
                              consistency=consistency,
                              convert=V1Pod.from_dict).items
    return sum_requested_qty_by_node_and_key(pods)


def sum_requested_qty_by_node_and_key(
        pods: Iterable[V1Pod]) -> Dict[str, Dict[str, int]]:
    """Sums the extended resources pods request on each node.

    See get_allocated_qty_by_node_and_key().
    """
    qty_by_node_and_key: Dict[str, Dict[str, int]] = (
        collections.defaultdict(lambda: collections.defaultdict(int)))
    for pod in pods:
        if pod.status.phase not in _ALLOCATING_POD_PHASES:
            continue
        if should_exclude_pod_from_gpu_allocation(pod):
            continue
        if not pod.spec.node_name:
            continue
        for container in pod.spec.containers:
            for key, value in (container.resources.requests or {}).items():
                if '/' not in key:
                    continue
                qty_by_node_and_key[pod.spec.node_name][key] += int(
                    parse_cpu_or_gpu_resource(value))
    return qty_by_node_and_key


def get_allocated_gpu_qty_by_node(
    *,
    context: Optional[str] = None,
    consistency: reads.Consistency = reads.FRESH,
) -> Dict[str, int]:
    """Gets allocated GPU quantity by each node by fetching pods in
    all namespaces in kubernetes cluster indicated by context.

    Note: For better performance when you also need CPU/memory allocation,
    use get_allocated_resources_by_node() instead.
    """
    allocated_qty_by_node, _ = get_allocated_resources_by_node(
        context=context, consistency=consistency)
    return allocated_qty_by_node


def read_node_snapshot(
    context: str, snapshot: plugin_extensions.KubernetesNodeSnapshot
) -> Optional[Tuple[List[V1Node], str, Dict[str, int]]]:
    """Reads the accelerator availability inputs from a node snapshot.

    Returns:
        The same values as get_kubernetes_nodes(), get_gpu_resource_key() and
        get_allocated_gpu_qty_by_node() for the context, computed from the
        snapshot without calling the Kubernetes API, or None if the snapshot
        is malformed.
    """
    try:
        nodes = [V1Node.from_dict(node) for node in snapshot.nodes]
        gpu_resource_key = get_gpu_resource_key_from_nodes(nodes, context)
        allocated_qty_by_node, _ = _sum_allocated_resources_by_node(
            (V1Pod.from_dict(pod) for pod in snapshot.pods),
            context,
            gpu_resource_key=gpu_resource_key)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Ignoring a malformed node snapshot for context '
                       f'{context}: {common_utils.format_exception(e)}')
        return None
    return (_filter_allowed_nodes(nodes, context), gpu_resource_key,
            allocated_qty_by_node)


def get_node_snapshot_label_keys(context: str) -> List[str]:
    """Returns the node label keys that accelerator availability reads.

    These are the GPU label formatters' keys, the GKE TPU keys that
    is_multi_host_tpu() reads, the GKE node pool key (which multi-host TPU
    slice a node belongs to), and the allowed_nodes label_selector keys.
    Formatters match label keys exactly, so nodes with only these labels give
    the same result as the full node objects.
    """
    keys = {
        key for formatter in LABEL_FORMATTER_REGISTRY
        for key in formatter.get_label_keys()
    }
    keys.update(
        (GKELabelFormatter.TPU_TOPOLOGY_LABEL_KEY,
         GKELabelFormatter.ACCELERATOR_COUNT_LABEL_KEY, GKE_NODEPOOL_LABEL_KEY))
    allowed_nodes = get_allowed_nodes_config(context) or {}
    keys.update(allowed_nodes.get('label_selector') or {})
    return sorted(keys)


@dataclasses.dataclass
class AcceleratorNodeFilterResult:
    """Nodes of a cluster partitioned by an accelerator request.

    Attributes:
        labeled_nodes: Nodes carrying the requested accelerator's node
            label -- the accelerator type is present on them. For a
            multi-host TPU slice request, the ready VMs of a slice of the
            requested shape.
        candidate_nodes: The subset of labeled_nodes that can host the
            requested accelerator count: at least acc_count for GPUs,
            exactly acc_count chips for a single-host TPU request (which
            never lands on one VM of a multi-host slice). For a multi-host
            slice request, the same nodes as labeled_nodes.
        acc_type: The accelerator type after TPU name normalization.
        acc_count: The accelerator count after TPU name normalization.
    """
    labeled_nodes: List['V1Node']
    candidate_nodes: List['V1Node']
    acc_type: str
    acc_count: int


@dataclasses.dataclass(frozen=True)
class AcceleratorRequest:
    """What a pod requests for an accelerator from an AcceleratorSource.

    Attributes:
        name: The accelerator the request resolved to, e.g.
            'H100-MIG-2g.20gb' for a request of 'H100:0.25'.
        resource_key: The extended resource the pod requests.
        count: The quantity of resource_key the pod requests.
        label_key: The node label the pod's node affinity requires.
        label_values: The values of label_key the pod may land on.
        fraction: The share of its parent accelerator each unit of
            resource_key is, or None for a whole accelerator.
    """
    name: str
    resource_key: str
    count: int
    label_key: str
    label_values: List[str]
    fraction: Optional[float] = None

    @property
    def share(self) -> float:
        """The number of whole accelerators the request amounts to."""
        if self.fraction is None:
            return self.count
        return self.count * self.fraction


def get_node_accelerators(
        context: Optional[str],
        node: 'V1Node') -> Optional[List[plugin_extensions.NodeAccelerator]]:
    """Returns the accelerators the registered AcceleratorSource lists for a
    node, or None if no source is registered or it has none for the node."""
    if not plugin_extensions.AcceleratorSource.is_registered():
        return None
    if context is None:
        context = get_current_kube_config_context_name()
    assert context is not None
    return plugin_extensions.AcceleratorSource.list_node_accelerators(
        context, node.metadata.labels or {}, node.status.capacity or {},
        node.status.allocatable or {})


def _is_accelerator_name(acc_type: str, name: str) -> bool:
    """Returns whether acc_type is the accelerator name or its alias."""
    requested, listed = acc_type.lower(), name.lower()
    return (requested == listed or _ACCELERATOR_NAME_ALIASES.get(
        requested, requested) == _ACCELERATOR_NAME_ALIASES.get(listed, listed))


def _names_accelerator(acc_type: str, name: str) -> bool:
    """Returns whether a request for acc_type names the accelerator name: the
    name itself, its alias, or a longer name that starts with it.

    'H100' names 'H100-80GB', while 'H100-80GB-MIG-1g.10gb' does not.
    """
    return (_is_accelerator_name(acc_type, name) or
            name.lower().startswith(f'{acc_type.lower()}-'))


def _default_inventory_serves(context: Optional[str], node: 'V1Node',
                              acc_type: str, accelerator: str) -> bool:
    """Returns whether the default inventory serves acc_type on a node whose
    GPU label maps to accelerator.

    It does on a node the AcceleratorSource returns None for. On a node the
    source lists accelerators for, it does only if acc_type names accelerator.
    """
    return (get_node_accelerators(context, node) is None or
            _names_accelerator(acc_type, accelerator))


def resolve_accelerator_request(
        context: Optional[str],
        acc_type: str,
        acc_count: Union[int, float],
        nodes: Optional[List['V1Node']] = None) -> Optional[AcceleratorRequest]:
    """Resolves acc_type:acc_count against the AcceleratorSource inventory.

    A count of at least 1 of an accelerator the source lists by name is
    requested as is, rounded up. A count below 1 of an accelerator the source
    lists parts of is served by one of the smallest parts whose fraction is at
    least acc_count, with the fewest compute units. An accelerator the source
    lists with zero capacity and zero allocatable does not exist on the node.

    For example, if the source lists 'H100-80GB-MIG-1g.10gb' (fraction 0.125),
    'H100-80GB-MIG-1g.20gb' (0.25, 1 compute unit) and
    'H100-80GB-MIG-2g.20gb' (0.25, 2 compute units), all with parent
    'H100-80GB':
      - 'H100:0.25' is served by one 'H100-80GB-MIG-1g.20gb'.
      - 'H100-80GB-MIG-1g.10gb:2' is served by two 'H100-80GB-MIG-1g.10gb'.
      - 'H100:1' returns None: the source lists no accelerator named 'H100',
        so the default inventory serves it with whole GPUs.

    Returns:
        The request, or None if no source is registered or the source lists
        no accelerator that serves acc_type:acc_count, in which case the
        default resolution applies.
    """
    if not plugin_extensions.AcceleratorSource.is_registered():
        return None
    if nodes is None:
        nodes = get_kubernetes_nodes(context=context, consistency=reads.CACHED)

    # Collect the listed accelerators that can serve the request, across all
    # nodes: for a count of at least 1, the ones named acc_type; for a count
    # below 1, the parts of acc_type whose fraction is at least acc_count.
    named: List[plugin_extensions.NodeAccelerator] = []
    parts: List[plugin_extensions.NodeAccelerator] = []
    for node in nodes:
        for acc in get_node_accelerators(context, node) or []:
            if acc.capacity <= 0 and acc.allocatable <= 0:
                continue
            if acc_count >= 1:
                if _is_accelerator_name(acc_type, acc.name):
                    named.append(acc)
            elif (acc_count < 1 and acc.parent is not None and
                  acc.fraction is not None and acc.fraction >= acc_count and
                  _names_accelerator(acc_type, acc.parent)):
                parts.append(acc)
    if parts:
        # The smallest fraction that serves the request, so a larger part stays
        # free for a request that needs it.
        smallest = min(acc.fraction for acc in parts if acc.fraction)
        candidates = [acc for acc in parts if acc.fraction == smallest]
        # Of the parts with that fraction, the ones with the fewest compute
        # units, e.g. 1g.20gb over 2g.20gb. Only parts with allocatable units
        # count, so a 1g.20gb with none allocatable does not rule out 2g.20gb.
        units = [
            acc.compute_units
            for acc in candidates
            if acc.compute_units is not None and acc.allocatable > 0
        ]
        if units:
            candidates = [
                acc for acc in candidates if acc.compute_units == min(units)
            ]
        count = 1
    elif named:
        # A request names a listed accelerator, e.g. 'H100-80GB-MIG-1g.10gb:2'.
        # Listed accelerators are whole units of their resource key, so 1.5 is
        # rounded up to 2.
        candidates, count = named, math.ceil(acc_count)
    else:
        # The source lists nothing that serves the request. The caller falls
        # back to the default inventory, or, for a count below 1 or a name
        # the source claims, treats the request as unserved (see
        # is_unserved_request).
        return None
    # A pod requests one resource key and matches one label key, so pick the
    # (name, resource key, label key) group that has a node with count
    # allocatable, then the most allocatable.
    groups: Dict[Tuple[str, str, str],
                 List[plugin_extensions.NodeAccelerator]] = (
                     collections.defaultdict(list))
    for acc in candidates:
        groups[(acc.name, acc.resource_key, acc.label_key)].append(acc)
    (name, resource_key,
     label_key), group = max(groups.items(),
                             key=lambda item:
                             (max(acc.allocatable for acc in item[1]) >= count,
                              sum(acc.allocatable for acc in item[1]), item[0]))
    return AcceleratorRequest(name=name,
                              resource_key=resource_key,
                              count=count,
                              label_key=label_key,
                              label_values=sorted(
                                  {acc.label_value for acc in group}),
                              fraction=group[0].fraction)


def is_unserved_request(context: Optional[str], acc_type: str,
                        acc_count: Union[int, float]) -> bool:
    """Returns whether acc_type:acc_count is a request only an
    AcceleratorSource serves, and no accelerator the source lists serves it.

    Once a source is registered, a count below 1 is served only by a part, and
    a name the source claims only by an accelerator the source lists. Neither
    is served by a whole accelerator of the default inventory.
    """
    source = plugin_extensions.AcceleratorSource
    return (source.is_registered() and
            (0 < acc_count < 1 or source.claims_name(acc_type)) and
            resolve_accelerator_request(context, acc_type, acc_count) is None)


def _filter_nodes_by_accelerator(
    context: Optional[str],
    nodes: List['V1Node'],
    acc_type: Optional[str],
    acc_count: Optional[Union[int, float]],
    tpu_multi_host_shape: Optional[TPUMultiHostShape] = None,
) -> AcceleratorNodeFilterResult:
    """Filters nodes down to the ones a pod requesting acc_type:acc_count
    can actually schedule on.

    This is the candidate-node selection shared by check_instance_fits()
    and adjust_resources_to_allocatable(): a node must carry the
    accelerator's node label, and must have enough of the accelerator
    resource -- at least acc_count for GPUs, exactly acc_count chips for
    a single-host TPU request (which never lands on one VM of a
    multi-host slice).

    The caller is expected to pass nodes that are scheduling candidates
    already (e.g. ready nodes); this function does not filter on
    readiness, so that callers can decide how to treat cordoned or
    not-ready nodes.

    Raises:
        exceptions.ResourcesUnavailableError: The accelerator type is
            not present on the cluster at all, or its node labels are
            missing.
    """
    if tpu_multi_host_shape is not None:
        # A multi-host slice request runs one pod per VM of the slice, so
        # the candidates are the VMs of a slice of that shape.
        shape = tpu_multi_host_shape
        slice_nodes = [
            node for node in nodes if node.metadata.labels.get(
                GKELabelFormatter.TPU_LABEL_KEY) == shape.accelerator and
            node.metadata.labels.get(GKELabelFormatter.TPU_TOPOLOGY_LABEL_KEY)
            == shape.topology and node.metadata.labels.get(
                GKELabelFormatter.ACCELERATOR_COUNT_LABEL_KEY) == str(
                    shape.chips_per_vm)
        ]
        return AcceleratorNodeFilterResult(labeled_nodes=slice_nodes,
                                           candidate_nodes=slice_nodes,
                                           acc_type=shape.accelerator,
                                           acc_count=shape.chips_per_vm)
    assert acc_type is not None and acc_count is not None, (acc_type, acc_count)
    if is_tpu_on_gke(acc_type):
        # Nodes carry the GKE label value (e.g. tpu-v6e-slice), so a GCP
        # TPU name (e.g. tpu-v6e-4) must be normalized before the label
        # lookup below, or no node matches.
        acc_type, acc_count = normalize_tpu_accelerator(acc_type, acc_count)
    request = resolve_accelerator_request(context, acc_type, acc_count)
    if request is not None:
        labeled_nodes = []
        candidate_nodes = []
        for node in nodes:
            matching = [
                acc for acc in get_node_accelerators(context, node) or []
                if acc.name == request.name and
                acc.resource_key == request.resource_key
            ]
            if not matching:
                continue
            labeled_nodes.append(node)
            if max(acc.allocatable for acc in matching) >= request.count:
                candidate_nodes.append(node)
        return AcceleratorNodeFilterResult(labeled_nodes=labeled_nodes,
                                           candidate_nodes=candidate_nodes,
                                           acc_type=request.name,
                                           acc_count=request.count)
    if is_unserved_request(context, acc_type, acc_count):
        if acc_count < 1:
            raise exceptions.ResourcesUnavailableError(
                f'No part of {acc_type} that is at least {acc_count} of it '
                'found on the cluster.')
        raise exceptions.ResourcesUnavailableError(
            f'No {acc_type} found on the cluster.')
    acc_count = math.ceil(acc_count)
    gpu_label_key, gpu_label_values, _, _ = (get_accelerator_label_key_values(
        context, acc_type, acc_count))
    if gpu_label_key is None or gpu_label_values is None:
        return AcceleratorNodeFilterResult(labeled_nodes=[],
                                           candidate_nodes=[],
                                           acc_type=acc_type,
                                           acc_count=acc_count)
    labeled_nodes = [
        node for node in nodes if gpu_label_key in node.metadata.labels and
        node.metadata.labels[gpu_label_key] in gpu_label_values
    ]
    if plugin_extensions.AcceleratorSource.is_registered():
        label_formatter, _ = detect_gpu_label_formatter_from_nodes(nodes)
        if label_formatter is not None:
            labeled_nodes = [
                node for node in labeled_nodes if _default_inventory_serves(
                    context, node, acc_type,
                    label_formatter.get_accelerator_from_label_value(
                        node.metadata.labels[gpu_label_key]))
            ]
    if is_tpu_on_gke(acc_type):
        # A single-host TPU request needs a node with exactly acc_count
        # chips, and never runs on one VM of a multi-host slice.
        candidate_nodes = [
            node for node in labeled_nodes
            if not is_multi_host_tpu(node.metadata.labels) and int(
                node.metadata.labels.get(
                    GKELabelFormatter.ACCELERATOR_COUNT_LABEL_KEY, '0')) ==
            acc_count
        ]
    else:
        candidate_nodes = [
            node for node in labeled_nodes if get_node_accelerator_count(
                context, node.status.allocatable) >= acc_count
        ]
    return AcceleratorNodeFilterResult(labeled_nodes=labeled_nodes,
                                       candidate_nodes=candidate_nodes,
                                       acc_type=acc_type,
                                       acc_count=acc_count)


def adjust_resources_to_allocatable(
    cpus: float,
    mem: float,
    context: Optional[str],
    dryrun: bool = False,
    accelerator_type: Optional[str] = None,
    accelerator_count: Optional[Union[int, float]] = None,
    tpu_multi_host_shape: Optional[TPUMultiHostShape] = None,
) -> Tuple[float, float]:
    """Clamps resource requests to the minimum allocatable values across
    nodes that can host the pod.

    Each K8s node reserves resources for system services (kubelet,
    kube-system pods, eviction thresholds). When a user requests
    resources that match a node's total capacity -- or fall between its
    allocatable and its capacity -- the pod fails to schedule because
    the allocatable amount is less than the request.

    Only nodes the pod can actually schedule on take part in the check:
    nodes that are ready, and -- when the request asks for accelerators --
    nodes matching the requested accelerator type and count. On a
    heterogeneous cluster (e.g. CPU-only nodes next to GPU nodes, or
    mixed GPU SKUs with different CPU/memory capacities), a larger node
    the pod can never land on must not vouch for the request fitting
    without clamping. A cordoned node cannot prove the pod fits either --
    it accepts no new pods -- but it still informs the clamp, since its
    capacity-to-allocatable overhead is a static property of the node's
    shape that holds again once it is uncordoned.

    If any candidate node can fit the unclamped request within its
    allocatable CPU and memory, the request is returned unchanged: the
    user gets the full resources they asked for. Otherwise, a node
    contributes to the clamp only if its capacity can accommodate the
    request in both dimensions -- a node too small to ever host the pod
    is not a target -- and it contributes for each resource whose
    request exceeds its allocatable. The final clamped values are the
    minimums across all contributing nodes for each resource, ensuring
    the pod can schedule on the node with the most system overhead. A
    resource no candidate node is big enough to host is never clamped:
    the pod then cannot schedule however small it is shrunk, and the
    unmodified request must be allowed to fail over to other clouds.

    Args:
        cpus: Requested CPU count.
        mem: Requested memory in GB.
        context: Kubernetes context.
        dryrun: Is a dry run.
        accelerator_type: The accelerator type requested by the pod, if any.
        accelerator_count: The number of accelerators requested by the pod.
        tpu_multi_host_shape: The multi-host TPU slice shape requested, if
            any.

    Returns:
        Tuple of (adjusted_cpus, adjusted_mem).
    """
    if dryrun:
        return cpus, mem
    nodes = get_kubernetes_nodes(context=context, consistency=reads.CACHED)
    # A pod does not schedule on a node that is not ready, so such a node
    # says nothing about whether the request fits.
    candidate_nodes = [n for n in nodes if n.is_ready()]
    if accelerator_type is not None:
        assert accelerator_count is not None, (accelerator_type,
                                               accelerator_count)
        try:
            candidate_nodes = _filter_nodes_by_accelerator(
                context, candidate_nodes, accelerator_type, accelerator_count,
                tpu_multi_host_shape).candidate_nodes
        except exceptions.KubeAPIUnreachableError:
            raise
        except exceptions.ResourcesUnavailableError:
            # The accelerator is not on the cluster at all (or its node
            # labels are missing), so no node can host the pod.
            candidate_nodes = []
    if not candidate_nodes:
        # No node can host the pod right now (e.g. the accelerator nodes
        # are yet to be autoscaled), so there is nothing to base a clamp
        # on.
        return cpus, mem

    # If any node can fit the unclamped request within its allocatable
    # CPU and memory with slack to spare, the scheduler can place the
    # pod there without clamping. Note allocatable, not capacity: a
    # request that falls in the gap between the two does not fit even
    # though the node is nominally bigger. And note the slack: an exact
    # fit (allocatable == request) leaves no room for the system daemon
    # pods allocatable does not account for, so it must clamp like any
    # other shortfall. A cordoned node accepts no new pods, so it cannot
    # vouch for the request fitting -- but it is still part of the
    # clamping below.
    min_clamp_cpu: Optional[float] = None
    min_clamp_mem: Optional[float] = None
    for node in candidate_nodes:
        node_cap_cpu = parse_cpu_or_gpu_resource_to_float(
            node.status.capacity.get('cpu', '0'))
        node_cap_mem = parse_memory_resource(
            node.status.capacity.get('memory', '0'),
            unit='G',
        )
        node_alloc_cpu = parse_cpu_or_gpu_resource_to_float(
            node.status.allocatable.get('cpu', '0'))
        node_alloc_mem = parse_memory_resource(node.status.allocatable.get(
            'memory', '0'),
                                               unit='G')
        if (not node.is_cordoned() and node_alloc_cpu > cpus + 0.01 and
                node_alloc_mem > mem + 0.01):
            return cpus, mem
        # A node too small to ever host the pod is not a target, so it
        # does not inform the clamp.
        if (node_cap_cpu < cpus - 0.01 or node_cap_mem < mem - 0.01):
            continue
        # Collect allocatable values independently: a node contributes
        # its clamp for each resource whose request does not fit within
        # its allocatable with slack to spare. This covers exact capacity
        # matches, exact allocatable fits, and requests falling between
        # allocatable and capacity. Clamps are rounded to millicpu
        # precision: Kubernetes quantities carry at most three decimal
        # places, and floating-point subtraction artifacts (e.g.
        # 115.15999999999999) would otherwise leak into the pod spec --
        # where a limit rounded back to three decimals can land below
        # the request, which the API server rejects. A node so heavily
        # reserved that the headroom alone consumes its allocatable
        # cannot host anything meaningful, so it does not inform the
        # clamp either.
        if node_alloc_cpu <= cpus + 0.01:
            clamp_cpu = round(node_alloc_cpu - node_cap_cpu * 0.1, 3)
            if clamp_cpu > 0.0 and (min_clamp_cpu is None or
                                    clamp_cpu < min_clamp_cpu):
                min_clamp_cpu = clamp_cpu
        if node_alloc_mem <= mem + 0.01:
            clamp_mem = round(node_alloc_mem - node_cap_mem * 0.05, 3)
            if clamp_mem > 0.0 and (min_clamp_mem is None or
                                    clamp_mem < min_clamp_mem):
                min_clamp_mem = clamp_mem

    adjusted_cpus = min_clamp_cpu or cpus
    adjusted_mem = min_clamp_mem or mem

    assert adjusted_cpus > 0.0, 'Adjusted cpu should be greater than 0.'
    assert adjusted_mem > 0.0, 'Adjusted memory should be greater than 0.'

    if adjusted_cpus < cpus or adjusted_mem < mem:
        logger.info(f'Clamping resource request to node allocatable capacity. '
                    f'Requested: {cpus} CPUs, {mem}G memory. '
                    f'Adjusted: {adjusted_cpus} CPUs, {adjusted_mem}G memory.')

    return adjusted_cpus, adjusted_mem


def check_instance_fits(
    context: Optional[str],
    instance: str,
    ephemeral_storage_gb: Optional[float] = None,
    tpu_multi_host_shape: Optional[TPUMultiHostShape] = None,
) -> Tuple[bool, Optional[str]]:
    """Checks if the instance fits on the Kubernetes cluster.

    If the instance has GPU requirements, checks if the GPU type is
    available on the cluster and if enough CPU/memory is available on any node
    with the GPU type.

    Args:
        instance: str, the instance type to check.
        ephemeral_storage_gb: Optional[float], the amount of ephemeral (local)
            storage in GB requested by the instance, if any.

    Returns:
        bool: True if the instance fits on the cluster, False otherwise.
        Optional[str]: Error message if the instance does not fit.
    """

    def check_cpu_mem_fits(candidate_instance_type: 'KubernetesInstanceType',
                           node_list: List[Any]) -> Tuple[bool, Optional[str]]:
        """Checks if the instance fits on the cluster based on resources.

        Checks CPU, memory and (if requested) ephemeral storage. We check only
        capacity, not allocatable, because availability can change during
        scheduling, and we want to let the Kubernetes scheduler handle that.
        """
        # We log the max resources found on a single node for debugging.
        max_cpu = 0.0
        max_mem = 0.0
        max_ephemeral_storage_gb = 0.0

        for node in node_list:
            node_cpus = parse_cpu_or_gpu_resource(node.status.capacity['cpu'])
            node_memory_gb = parse_memory_resource(
                node.status.capacity['memory'], unit='G')
            node_ephemeral_storage_gb = parse_memory_resource(
                node.status.capacity.get('ephemeral-storage', '0'), unit='G')
            if node_cpus > max_cpu:
                max_cpu = node_cpus
                max_mem = node_memory_gb
                max_ephemeral_storage_gb = node_ephemeral_storage_gb
            if (node_cpus >= candidate_instance_type.cpus and
                    node_memory_gb >= candidate_instance_type.memory and
                (ephemeral_storage_gb is None or
                 node_ephemeral_storage_gb >= ephemeral_storage_gb)):
                return True, None
        return False, (
            'Maximum resources found on a single node: '
            f'{max_cpu} CPUs, {common_utils.format_float(max_mem)}G Memory, '
            f'{common_utils.format_float(max_ephemeral_storage_gb)}G '
            'Ephemeral Storage')

    def check_tpu_fits(acc_type: str, acc_count: int,
                       node_list: List[Any]) -> Tuple[bool, Optional[str]]:
        """Checks if the instance fits on the cluster based on requested TPU.

        It checks if the TPU type and count on each node match the required
        number of TPU chips for the instance. In the case of multi-host TPU
        podslice, the function ensures that the number of TPU chips on a single
        node (node_tpu_chip_count) and the total TPU chips across the entire
        podslice (topology_chip_count) are correctly handled.
        """
        tpu_list_in_cluster = []
        for node in node_list:
            if acc_type == node.metadata.labels[
                    GKELabelFormatter.TPU_LABEL_KEY]:
                # A single-host request never runs on one VM of a
                # multi-host slice (slices are checked separately).
                if is_multi_host_tpu(node.metadata.labels):
                    continue
                node_tpu_chip_count = int(node.metadata.labels[
                    GKELabelFormatter.ACCELERATOR_COUNT_LABEL_KEY])
                tpu_type = f'{acc_type}:{node_tpu_chip_count}'
                tpu_list_in_cluster.append(tpu_type)
                if node_tpu_chip_count == acc_count:
                    return True, None
        tpu_list_in_cluster_str = ','.join(tpu_list_in_cluster)
        # TODO(Doyoung): Update the error message raised with the multi-host
        # TPU support.
        return False, ('Requested TPU type was not found in the cluster. TPU '
                       'types found in the cluster: '
                       f'{tpu_list_in_cluster_str}. Note that multi-host TPU '
                       'podslices are currently not unsupported.')

    nodes = get_kubernetes_nodes(context=context, consistency=reads.CACHED)
    k8s_instance_type = KubernetesInstanceType.from_instance_type(instance)
    acc_type = k8s_instance_type.accelerator_type
    acc_count = k8s_instance_type.accelerator_count
    ready_nodes = [node for node in nodes if node.is_ready()]
    if tpu_multi_host_shape is not None or acc_type is not None:
        try:
            filter_result = _filter_nodes_by_accelerator(
                context,
                ready_nodes,
                acc_type,
                acc_count,
                tpu_multi_host_shape=tpu_multi_host_shape)
        except exceptions.KubeAPIUnreachableError:
            raise
        except exceptions.ResourcesUnavailableError as e:
            # If GPU not found, return empty list and error message.
            return False, str(e)
    if tpu_multi_host_shape is not None:
        shape = tpu_multi_host_shape
        candidate_nodes = filter_result.candidate_nodes
        if not candidate_nodes:
            return False, (
                f'No ready nodes of a multi-host {shape.accelerator} '
                f'{shape.topology} slice ({shape.chips_per_vm} '
                'chips per VM) found in the cluster.')
        not_fit_reason_prefix = (
            f'Nodes of the {shape.topology} {shape.accelerator} slice do not '
            f'have enough CPU (>= {k8s_instance_type.cpus} CPUs) and/or '
            f'memory (>= {k8s_instance_type.memory} G). ')
    elif acc_type is not None:
        # If GPU/TPUs are requested, check if GPU/TPU type is available, and
        # if so, check if CPU and memory requirements on the specific node are
        # met.
        assert acc_count is not None, (acc_type, acc_count)
        acc_type = filter_result.acc_type
        acc_count = filter_result.acc_count
        # Nodes carrying the accelerator's label.
        gpu_nodes = filter_result.labeled_nodes
        if not gpu_nodes:
            return False, f'No ready GPU nodes found with {acc_type} on the cluster'
        if is_tpu_on_gke(acc_type):
            # If requested accelerator is a TPU type, check if the cluster
            # has sufficient TPU resource to meet the requirement.
            fits, reason = check_tpu_fits(acc_type, acc_count, gpu_nodes)
            if reason is not None:
                return fits, reason
        else:
            # Check if any of the GPU nodes have sufficient number of GPUs.
            gpu_nodes = filter_result.candidate_nodes
            if not gpu_nodes:
                return False, (
                    f'No GPU nodes found with {acc_count} or more GPUs.')

        candidate_nodes = gpu_nodes
        ephemeral_storage_reason = (
            f' and/or ephemeral storage (>= {ephemeral_storage_gb} G)'
            if ephemeral_storage_gb is not None else '')
        not_fit_reason_prefix = (
            f'GPU nodes with {acc_type} do not have '
            f'enough CPU (>= {k8s_instance_type.cpus} CPUs) and/or '
            f'memory (>= {k8s_instance_type.memory} G)'
            f'{ephemeral_storage_reason}. ')
    else:
        candidate_nodes = ready_nodes
        if not candidate_nodes:
            return False, 'No ready nodes found in the cluster.'
        ephemeral_storage_reason = (
            f' and/or ephemeral storage (>= {ephemeral_storage_gb} G)'
            if ephemeral_storage_gb is not None else '')
        not_fit_reason_prefix = (f'No nodes found with enough '
                                 f'CPU (>= {k8s_instance_type.cpus} CPUs) '
                                 'and/or memory '
                                 f'(>= {k8s_instance_type.memory} G)'
                                 f'{ephemeral_storage_reason}. ')
    # Check if CPU and memory requirements are met on at least one
    # candidate node.
    fits, reason = check_cpu_mem_fits(k8s_instance_type, candidate_nodes)
    if not fits:
        if reason is not None:
            reason = not_fit_reason_prefix + reason
        return fits, reason
    else:
        return fits, reason


def get_node_affinity(
    acc_label_key: Optional[str],
    acc_label_values: Optional[List[str]],
    avoid_label_keys: Optional[List[str]],
) -> Optional[Dict[str, Any]]:
    """Builds the pod ``nodeAffinity`` for accelerator scheduling.

    Two independent terms, either of which may be absent:

    * When an accelerator label key/values are given, a required term pins the
      pod to nodes whose ``acc_label_key`` is one of ``acc_label_values``.
    * When ``avoid_label_keys`` are given (a CPU-only task), a preferred term
      steers the pod away from accelerator nodes so they stay free for GPU/TPU
      work.

    Args:
        acc_label_key: Node label key identifying the accelerator type, or None.
        acc_label_values: Accepted values for ``acc_label_key``, or None.
        avoid_label_keys: Node label keys the pod should prefer not to have set,
            or None.

    Returns:
        A ``nodeAffinity`` dict, or None when neither term applies.
    """
    node_affinity: Dict[str, Any] = {}
    if acc_label_key is not None and acc_label_values is not None:
        node_affinity['requiredDuringSchedulingIgnoredDuringExecution'] = {
            'nodeSelectorTerms': [{
                'matchExpressions': [{
                    'key': acc_label_key,
                    'operator': 'In',
                    'values': list(acc_label_values),
                }],
            }],
        }
    if avoid_label_keys is not None:
        node_affinity['preferredDuringSchedulingIgnoredDuringExecution'] = [{
            'weight': 1,
            'preference': {
                'matchExpressions': [{
                    'key': avoid_label_key,
                    'operator': 'DoesNotExist',
                } for avoid_label_key in avoid_label_keys],
            },
        }]
    return node_affinity or None


def get_node_selector(
    topology_label_key: Optional[str],
    topology_label_value: Optional[str],
    spot_label_key: Optional[str],
    spot_label_value: Optional[str],
    enable_flex_start: bool,
    tpu_chips_per_vm: Optional[int] = None,
) -> Optional[Dict[str, str]]:
    """Builds the pod ``nodeSelector``.

    Three independent entries, any of which may be absent:

    * An accelerator topology label, pinning the pod to nodes of the requested
      slice shape (e.g. ``cloud.google.com/gke-tpu-topology: 2x2``).
    * The spot label, pinning the pod to preemptible nodes. The pod also
      tolerates the matching taint; see get_spot_toleration().
    * ``cloud.google.com/gke-flex-start``, selecting GKE nodes provisioned
      through flex-start.

    Args:
        topology_label_key: Node label key of the accelerator slice topology,
            or None.
        topology_label_value: Requested value for ``topology_label_key``, or
            None.
        spot_label_key: Node label key of preemptible nodes, or None.
        spot_label_value: Value ``spot_label_key`` carries on preemptible
            nodes, or None.
        enable_flex_start: Whether the pod schedules onto flex-start nodes.
        tpu_chips_per_vm: For a multi-host GKE TPU slice, the chips on each
            VM. Pins the pod to the slice's VMs, since the topology label
            alone also matches a single-host VM of the same shape.

    Returns:
        A ``nodeSelector`` dict, or None when no entry applies.
    """
    node_selector: Dict[str, str] = {}
    if topology_label_key is not None and topology_label_value is not None:
        node_selector[topology_label_key] = topology_label_value
    if spot_label_key is not None and spot_label_value is not None:
        node_selector[spot_label_key] = spot_label_value
    if enable_flex_start:
        node_selector['cloud.google.com/gke-flex-start'] = 'true'
    if tpu_chips_per_vm is not None:
        node_selector[GKELabelFormatter.ACCELERATOR_COUNT_LABEL_KEY] = str(
            tpu_chips_per_vm)
    return node_selector or None


def get_spot_toleration(
    spot_label_key: Optional[str],
    spot_label_value: Optional[str],
) -> Optional[Dict[str, str]]:
    """Builds the toleration for the taint preemptible nodes carry.

    Args:
        spot_label_key: See get_node_selector().
        spot_label_value: See get_node_selector().

    Returns:
        A toleration dict, or None when the cluster has no spot label.
    """
    if spot_label_key is None or spot_label_value is None:
        return None
    return {
        'key': spot_label_key,
        'operator': 'Equal',
        'value': spot_label_value,
        'effect': 'NoSchedule',
    }


def get_pod_fields(
    *,
    acc_label_key: Optional[str],
    acc_label_values: Optional[List[str]],
    avoid_label_keys: Optional[List[str]],
    topology_label_key: Optional[str],
    topology_label_value: Optional[str],
    spot_label_key: Optional[str],
    spot_label_value: Optional[str],
    enable_flex_start: bool,
    tpu_chips_per_vm: Optional[int] = None,
) -> Dict[str, Any]:
    """Builds the pod fields that SkyPilot computes in Python.

    combine_pod_fields() merges the result, a partial pod manifest, into the
    pod the cluster template renders.

    Args:
        acc_label_key: See get_node_affinity().
        acc_label_values: See get_node_affinity().
        avoid_label_keys: See get_node_affinity().
        topology_label_key: See get_node_selector().
        topology_label_value: See get_node_selector().
        spot_label_key: See get_node_selector() and get_spot_toleration().
        spot_label_value: See get_node_selector() and get_spot_toleration().
        enable_flex_start: See get_node_selector().
        tpu_chips_per_vm: See get_node_selector().

    Returns:
        A partial pod manifest, empty when no field applies.
    """
    spec: Dict[str, Any] = {}
    node_selector = get_node_selector(topology_label_key, topology_label_value,
                                      spot_label_key, spot_label_value,
                                      enable_flex_start, tpu_chips_per_vm)
    if node_selector is not None:
        spec['nodeSelector'] = node_selector
    node_affinity = get_node_affinity(acc_label_key, acc_label_values,
                                      avoid_label_keys)
    if node_affinity is not None:
        spec['affinity'] = {'nodeAffinity': node_affinity}
    spot_toleration = get_spot_toleration(spot_label_key, spot_label_value)
    if spot_toleration is not None:
        spec['tolerations'] = [spot_toleration]
    return {'spec': spec} if spec else {}


def get_accelerator_label_keys(context: Optional[str],) -> List[str]:
    """Returns the label keys that should be avoided for scheduling
    CPU-only tasks.
    """
    label_formatter, _ = detect_gpu_label_formatter(context)
    if label_formatter is None:
        return []
    return label_formatter.get_label_keys()


def get_accelerator_label_key_values(
    context: Optional[str],
    acc_type: str,
    acc_count: int,
    check_mode=False
) -> Tuple[Optional[str], Optional[List[str]], Optional[str], Optional[str]]:
    """Returns the label key and value for the given GPU/TPU type.

    Args:
        acc_type: The GPU/TPU type required by the task.
        acc_count: Number of GPU/TPUs required by the task.
        check_mode: If True, only checks if the cluster has GPU/TPU resources
            and labels are setup on the cluster. acc_type is ignore does not
            return the label key and value. Useful for checking if GPUs are
            configured correctly on the cluster without explicitly requesting
            a acc_type.
    Returns:
        A tuple of the accelerator label key, value, topology label key, and
        topology value. The topology label key and value are populated only if
        the requested accelerator type is TPU. Returns None if check_mode is
        True.
    Raises:
        ResourcesUnavailableError: Can be raised from the following conditions:
            - The cluster does not have GPU/TPU resources
                (amd.com/gpu, nvidia.com/gpu, google.com/tpu)
            - The cluster has GPU/TPU resources, but no node in the cluster has
              an accelerator label.
            - The cluster has a node with an invalid accelerator label value.
            - The cluster doesn't have any nodes with acc_type GPU/TPU
    """
    # Check if the cluster has GPU resources
    # TODO(romilb): This assumes the accelerator is a amd/nvidia GPU. We
    #  need to support TPUs and other accelerators as well.
    # TODO(romilb): Currently, we broadly disable all GPU checks if autoscaling
    #  is configured in config.yaml since the cluster may be scaling up from
    #  zero nodes and may not have any GPU nodes yet. In the future, we should
    #  support pollingthe clusters for autoscaling information, such as the
    #  node pools configured etc.

    is_ssh_node_pool = context.startswith('ssh-') if context else False
    cloud_name = 'SSH Node Pool' if is_ssh_node_pool else 'Kubernetes cluster'
    context_display_name = common_utils.removeprefix(
        context, 'ssh-') if (context and is_ssh_node_pool) else context

    autoscaler_type = skypilot_config.get_effective_region_config(
        cloud='ssh' if is_ssh_node_pool else 'kubernetes',
        region=context,
        keys=('autoscaler',),
        default_value=None)
    if autoscaler_type is not None:
        # If autoscaler is set in config.yaml, override the label key and value
        # to the autoscaler's format and bypass the GPU checks.
        if check_mode:
            # If check mode is enabled and autoscaler is set, we can return
            # early since we assume the cluster autoscaler will handle GPU
            # node provisioning.
            return None, None, None, None
        autoscaler = AUTOSCALER_TYPE_TO_AUTOSCALER.get(
            kubernetes_enums.KubernetesAutoscalerType(autoscaler_type))
        assert autoscaler is not None, ('Unsupported autoscaler type:'
                                        f' {autoscaler_type}')
        formatter = autoscaler.label_formatter
        tpu_topology_label_key = None
        tpu_topology_label_value = None
        if is_tpu_on_gke(acc_type):
            assert formatter == GKELabelFormatter, formatter
            tpu_topology_label_key = formatter.get_tpu_topology_label_key()
            tpu_topology_label_value = formatter.get_tpu_topology_label_value(
                acc_type, acc_count)
        return formatter.get_label_key(acc_type), formatter.get_label_values(
            acc_type), tpu_topology_label_key, tpu_topology_label_value

    if not check_mode:
        request = resolve_accelerator_request(context, acc_type, acc_count)
        if request is not None:
            return request.label_key, request.label_values, None, None

    has_gpus, cluster_resources = detect_accelerator_resource(context)
    if has_gpus:
        # Check if the cluster has GPU labels setup correctly
        label_formatter, node_labels = \
            detect_gpu_label_formatter(context)
        if label_formatter is None:
            # If none of the GPU labels from LABEL_FORMATTER_REGISTRY are
            # detected, raise error
            with ux_utils.print_exception_no_traceback():
                supported_formats = ', '.join([
                    key for f in LABEL_FORMATTER_REGISTRY
                    for key in f.get_label_keys()
                ])
                suffix = ''
                if env_options.Options.SHOW_DEBUG_INFO.get():
                    suffix = f' Found node labels: {node_labels}'
                msg = (f'Could not detect GPU labels in {cloud_name}.')
                if not is_ssh_node_pool:
                    msg += (' Run `sky check ssh` to debug.')
                else:
                    msg += (
                        ' If this cluster has GPUs, please ensure GPU nodes have '
                        'node labels of either of these formats: '
                        f'{supported_formats}. Please refer to '
                        'the documentation on how to set up node labels.')
                msg += f'{suffix}'
                raise exceptions.ResourcesUnavailableError(msg)
        else:
            # Validate the label value on all nodes labels to ensure they are
            # correctly setup and will behave as expected.
            for node_name, label_list in node_labels.items():
                for label, value in label_list:
                    if label_formatter.match_label_key(label):
                        is_valid, reason = label_formatter.validate_label_value(
                            value)
                        if not is_valid:
                            raise exceptions.ResourcesUnavailableError(
                                f'Node {node_name!r} in {cloud_name} has '
                                f'invalid GPU label: {label}={value}. {reason}')
            if check_mode:
                # If check mode is enabled and we reached so far, we can
                # conclude that the cluster is setup correctly and return.
                return None, None, None, None
            nodes_by_name = {}
            if plugin_extensions.AcceleratorSource.is_registered():
                nodes_by_name = {
                    node.metadata.name: node
                    for node in get_kubernetes_nodes(context=context,
                                                     consistency=reads.CACHED)
                }
            # Search in node_labels to see if any node has the requested
            # GPU type.
            # Note - this only checks if the label is available on a
            # node. It does not (and should not) check if the resource
            # quantity is available since that is dynamic and can change
            # during scheduling.
            # With an AcceleratorSource registered, a GPU request matches the
            # label values of every node whose label maps to the same
            # accelerator as the first matching node, e.g. both
            # NVIDIA-H100-80GB-HBM3 and NVIDIA-H100-80GB-HBM3-MIG-1g.10gb for
            # 'H100'. Without one, it matches the first matching node's value.
            gpu_label_key: Optional[str] = None
            gpu_accelerator: Optional[str] = None
            gpu_label_values: List[str] = []
            for node_name, label_list in node_labels.items():
                node_metadata_labels = dict(label_list)
                # A single-host request never runs on one VM of a
                # multi-host slice (slices are checked separately).
                if is_multi_host_tpu(node_metadata_labels):
                    continue
                for label, value in label_list:
                    if label_formatter.match_label_key(label):
                        # Match either canonicalized name or raw name.
                        # Use _accelerator_name_matches for backward compatibility
                        # with GPU name changes (e.g., H200-SXM-80GB -> H200).
                        accelerator = (label_formatter.
                                       get_accelerator_from_label_value(value))
                        viable = [value.lower(), accelerator.lower()]
                        if not _accelerator_name_matches(acc_type, viable):
                            continue
                        if (node_name in nodes_by_name and
                                not _default_inventory_serves(
                                    context, nodes_by_name[node_name], acc_type,
                                    accelerator)):
                            continue
                        if is_tpu_on_gke(acc_type):
                            assert isinstance(label_formatter,
                                              GKELabelFormatter)
                            if node_metadata_labels.get(
                                    label_formatter.TPU_LABEL_KEY) == acc_type:
                                topology_label_key = (
                                    label_formatter.get_tpu_topology_label_key(
                                    ))
                                # Instead of using get_tpu_topology_label_value,
                                # we use the node's label value to determine the
                                # topology. This is to make sure the node's
                                # available topology matches our request.
                                topology_value = node_metadata_labels.get(
                                    topology_label_key)
                                assert topology_value is not None
                                tpu_topology_chip_count = reduce_tpu_topology(
                                    topology_value)
                                # For single-host TPUs, there aren't multiple
                                # different topologies that maps to identical
                                # number of TPU chips.
                                if tpu_topology_chip_count == acc_count:
                                    return (label, [value], topology_label_key,
                                            topology_value)
                                else:
                                    continue
                        else:
                            if not plugin_extensions.AcceleratorSource.\
                                    is_registered():
                                return label, [value], None, None
                            if gpu_label_key is None:
                                gpu_label_key, gpu_accelerator = (label,
                                                                  accelerator)
                            if (label == gpu_label_key and
                                    accelerator == gpu_accelerator and
                                    value not in gpu_label_values):
                                gpu_label_values.append(value)
            if gpu_label_key is not None:
                return gpu_label_key, gpu_label_values, None, None

            # If no node is found with the requested acc_type, raise error
            with ux_utils.print_exception_no_traceback():
                suffix = ''
                if env_options.Options.SHOW_DEBUG_INFO.get():
                    all_labels = []
                    for node_name, label_list in node_labels.items():
                        all_labels.extend(label_list)
                    acc_available = set(v for k, v in all_labels
                                        if label_formatter.match_label_key(k))
                    suffix = (' Available GPU/TPUs on the cluster: '
                              f'{acc_available}')
                # TODO(Doyoung): Update the error message raised with the
                # multi-host TPU support.
                raise exceptions.ResourcesUnavailableError(
                    f'Could not find any node in the {cloud_name} '
                    f'with {acc_type}. Please ensure at least one node in the '
                    f'cluster has {acc_type} and node labels are setup '
                    'correctly. Please refer to the documentation for more. '
                    f'{suffix}. Note that multi-host TPU podslices are '
                    'currently not unsupported.')
    else:
        # If GPU resources are not detected, raise error
        with ux_utils.print_exception_no_traceback():
            suffix = ''
            if env_options.Options.SHOW_DEBUG_INFO.get():
                suffix = (' Available resources on the cluster: '
                          f'{cluster_resources}')
            if is_ssh_node_pool:
                msg = (
                    f'Could not detect GPUs in SSH Node Pool '
                    f'\'{context_display_name}\'. If this cluster contains '
                    'GPUs, please ensure GPU drivers are installed on the node '
                    'and re-run '
                    f'`sky ssh up --infra {context_display_name}`. {suffix}')
            else:
                msg = (
                    f'Could not detect GPU/TPU resources ({SUPPORTED_GPU_RESOURCE_KEYS["amd"]!r}, '
                    f'{SUPPORTED_GPU_RESOURCE_KEYS["nvidia"]!r} or '
                    f'{TPU_RESOURCE_KEY!r}) in Kubernetes cluster. If this cluster'
                    ' contains GPUs, please ensure GPU drivers are installed on '
                    'the node. Check if the GPUs are setup correctly by running '
                    '`kubectl describe nodes` and looking for the '
                    f'{SUPPORTED_GPU_RESOURCE_KEYS["amd"]!r}, '
                    f'{SUPPORTED_GPU_RESOURCE_KEYS["nvidia"]!r} or '
                    f'{TPU_RESOURCE_KEY!r} resource. '
                    'Please refer to the documentation on how to set up GPUs.'
                    f'{suffix}')
            raise exceptions.ResourcesUnavailableError(msg)
    assert False, 'This should not be reached'


def get_head_ssh_port(cluster_name: str, namespace: str,
                      context: Optional[str]) -> int:
    svc_name = f'{cluster_name}-head-ssh'
    return get_port(svc_name, namespace, context)


def get_port(svc_name: str, namespace: str, context: Optional[str]) -> int:
    """Gets the nodeport of the specified service.

    Args:
        svc_name (str): Name of the kubernetes service. Note that this may be
            different from the cluster name.
        namespace (str): Kubernetes namespace to look for the service in.
        context (str): Kubernetes context to use.
    """
    # The cluster's SSH port: a cache may still hold a deleted service of the
    # same name.
    head_service = reads.core_api(
        context,
        consistency=reads.FRESH).read_namespaced_service(svc_name, namespace)
    return head_service.spec.ports[0].node_port


def check_credentials(context: Optional[str],
                      timeout: int = kubernetes.API_TIMEOUT,
                      run_optional_checks: bool = False,
                      cloud: str = 'kubernetes') -> \
        Tuple[bool, Optional[str]]:
    """Check if the credentials in kubeconfig file are valid

    The RBAC probe ``list_namespaced_pod`` is issued against the
    workspace-resolved namespace (via ``get_namespace``) rather than the
    raw kubeconfig context default, so a user who only has access to
    their workspace's configured namespace is not reported as broken.

    Args:
        context (Optional[str]): The Kubernetes context to use. If none, uses
            in-cluster auth to check credentials, if available.
        timeout (int): Timeout in seconds for the test API call
        run_optional_checks (bool): Whether to run additional soft checks
            (exec-based auth, GPU labels) after the credential probe.
        cloud (str): Top-level config key the namespace resolver consults
            (e.g. ``'kubernetes'`` vs ``'ssh'``).

    Returns:
        bool: True if credentials are valid, False otherwise
        str: Error message if credentials are invalid, None otherwise
    """
    try:
        namespace = get_namespace(context=context, cloud=cloud)
        reads.core_api(context, consistency=reads.FRESH).list_namespaced_pod(
            namespace, limit=1, _request_timeout=timeout)
        # This call is "free" because this function is a cached call,
        # and it will not be called again in this function.
        get_kubernetes_nodes(context=context)
    except ImportError:
        # TODO(romilb): Update these error strs to also include link to docs
        #  when docs are ready.
        return False, ('`kubernetes` package is not installed. '
                       'Install it with: pip install kubernetes')
    except kubernetes.api_exception() as e:
        # Check if the error is due to invalid credentials
        if e.status == 401:
            return False, 'Invalid credentials - do you have permission ' \
                          'to access the cluster?'
        else:
            return False, f'Failed to communicate with the cluster: {str(e)}'
    except kubernetes.config_exception() as e:
        return False, f'Invalid configuration file: {str(e)}'
    except kubernetes.max_retry_error() as e:
        if not api_errors.is_timeout(e):
            return False, f'Failed to communicate with the cluster: {e}'
        return False, ('Failed to communicate with the cluster - timeout. '
                       'Check if your cluster is running and your network '
                       'is stable.')
    except ValueError as e:
        return False, common_utils.format_exception(e)
    except Exception as e:  # pylint: disable=broad-except
        return False, ('An error occurred: '
                       f'{common_utils.format_exception(e, use_bracket=True)}')

    # Check if $KUBECONFIG envvar consists of multiple paths. We run this before
    # optional checks.
    try:
        _ = get_kubeconfig_paths()
    except ValueError as e:
        return False, f'{common_utils.format_exception(e, use_bracket=True)}'

    # If we reach here, the credentials are valid and Kubernetes cluster is up.
    if not run_optional_checks:
        return True, None

    # We now do softer checks to check if exec based auth is used and to
    # see if the cluster is GPU-enabled.
    _, exec_msg = is_kubeconfig_exec_auth(context)

    # We now check if GPUs are available and labels are set correctly on the
    # cluster, and if not we return hints that may help debug any issues.
    # This early check avoids later surprises for user when they try to run
    # `sky launch --gpus <gpu>` and the optimizer does not list Kubernetes as a
    # provider if their cluster GPUs are not setup correctly.
    gpu_msg = ''
    unlabeled_nodes = get_unlabeled_accelerator_nodes(context)
    if unlabeled_nodes:
        gpu_msg = (f'Cluster has {len(unlabeled_nodes)} nodes with '
                   f'accelerators that are not labeled. '
                   f'To label the nodes, run '
                   f'`sky gpus label --context {context}`')
    else:
        try:
            # This function raises a ResourcesUnavailableError in three cases:
            # 1. If no node in cluster has GPU/TPU resource in its capacity.
            #    (e.g. google.com/tpu, nvidia.com/gpu)
            # 2. If at least one node in cluster has GPU/TPU resource in its
            #    capacity, but no node in the cluster has an accelerator label.
            # 3. If an accelerator label on a node is invalid.
            # Exception 2 is a special case of a cluster having at least one
            # unlabelled node, which is caught in
            # `get_unlabeled_accelerator_nodes`.
            # Therefore, if `get_unlabeled_accelerator_nodes` detects unlabelled
            # nodes, we skip this check.
            get_accelerator_label_key_values(context,
                                             acc_type='',
                                             acc_count=0,
                                             check_mode=True)
        except exceptions.ResourcesUnavailableError as e:
            # If GPUs are not available, we return cluster as enabled
            # (since it can be a CPU-only cluster) but we also return the
            # exception message which serves as a hint for how to enable
            # GPU access.
            gpu_msg = str(e)
    if exec_msg and gpu_msg:
        return True, f'{gpu_msg}\n    Additionally, {exec_msg}'
    elif gpu_msg:
        return True, gpu_msg
    elif exec_msg:
        return True, exec_msg
    else:
        return True, None


class PodValidator:
    """Validates Kubernetes pod configs against the OpenAPI spec.

    Adapted from kubernetes.client.ApiClient:
    https://github.com/kubernetes-client/python/blob/0c56ef1c8c4b50087bc7b803f6af896fb973309e/kubernetes/client/api_client.py#L33

    We needed to adapt it because the original implementation ignores
    unknown fields, whereas we want to raise an error so that users
    are aware of the issue.
    """
    PRIMITIVE_TYPES = (int, float, bool, str)
    NATIVE_TYPES_MAPPING = {
        'int': int,
        'float': float,
        'str': str,
        'bool': bool,
        'date': datetime.date,
        'datetime': datetime.datetime,
        'object': object,
    }

    @classmethod
    def validate(cls, data):
        return cls.__validate(data, kubernetes_models.V1Pod)

    @classmethod
    def __validate(cls, data, klass):
        """Deserializes dict, list, str into an object.

        :param data: dict, list or str.
        :param klass: class literal, or string of class name.

        :return: object.
        """
        if data is None:
            return None

        if isinstance(klass, str):
            # The legacy generator uses list[T]/dict(K, V), v36 uses
            # dict[K, V], and the v37 Pydantic generator uses List/Dict.
            if klass.lower().startswith('list['):
                match = re.match(r'[Ll]ist\[(.*)\]', klass)
                if match is None:
                    raise ValueError(f'Invalid list type format: {klass}')
                sub_kls = match.group(1)
                return [cls.__validate(sub_data, sub_kls) for sub_data in data]

            if klass.lower().startswith(('dict(', 'dict[')):
                match = re.match(r'[Dd]ict[\[(]([^,]*), (.*)[\])]', klass)
                if match is None:
                    raise ValueError(f'Invalid dict type format: {klass}')
                sub_kls = match.group(2)
                return {k: cls.__validate(v, sub_kls) for k, v in data.items()}

            # convert str to class
            if klass in cls.NATIVE_TYPES_MAPPING:
                klass = cls.NATIVE_TYPES_MAPPING[klass]
            else:
                klass = getattr(kubernetes_models, klass)

        if klass in cls.PRIMITIVE_TYPES:
            return cls.__validate_primitive(data, klass)
        elif klass == object:
            return cls.__validate_object(data)
        elif klass == datetime.date:
            return cls.__validate_date(data)
        elif klass == datetime.datetime:
            return cls.__validate_datetime(data)
        else:
            return cls.__validate_model(data, klass)

    @classmethod
    def __validate_primitive(cls, data, klass):
        """Deserializes string to primitive type.

        :param data: str.
        :param klass: class literal.

        :return: int, long, float, str, bool.
        """
        try:
            return klass(data)
        except UnicodeEncodeError:
            return str(data)
        except TypeError:
            return data

    @classmethod
    def __validate_object(cls, value):
        """Return an original value.

        :return: object.
        """
        return value

    @classmethod
    def __validate_date(cls, string):
        """Deserializes string to date.

        :param string: str.
        :return: date.
        """
        try:
            return dateutil_parser.parse(string).date()
        except ValueError as exc:
            raise ValueError(
                f'Failed to parse `{string}` as date object') from exc

    @classmethod
    def __validate_datetime(cls, string):
        """Deserializes string to datetime.

        The string should be in iso8601 datetime format.

        :param string: str.
        :return: datetime.
        """
        try:
            return dateutil_parser.parse(string)
        except ValueError as exc:
            raise ValueError(
                f'Failed to parse `{string}` as datetime object') from exc

    @classmethod
    def __validate_model(cls, data, klass):
        """Deserializes list or dict to model.

        :param data: dict, list.
        :param klass: class literal.
        :return: model object.
        """

        if not klass.openapi_types and not hasattr(klass,
                                                   'get_real_child_model'):
            return data

        kwargs = {}
        try:
            if (data is not None and klass.openapi_types is not None and
                    isinstance(data, (list, dict))):
                # attribute_map is a dict that maps field names in snake_case
                # to camelCase.
                reverse_attribute_map = {
                    v: k for k, v in klass.attribute_map.items()
                }
                for k, v in data.items():
                    field_name = reverse_attribute_map.get(k, None)
                    if field_name is None:
                        raise ValueError(
                            f'Unknown field `{k}`. Please ensure '
                            'pod_config follows the Kubernetes '
                            'Pod schema: '
                            'https://github.com/kubernetes/kubernetes/blob/master/api/openapi-spec/v3/api__v1_openapi.json'
                        )
                    kwargs[field_name] = cls.__validate(
                        v, klass.openapi_types[field_name])
        except exceptions.KubernetesValidationError as e:
            raise exceptions.KubernetesValidationError([k] + e.path,
                                                       str(e)) from e
        except Exception as e:
            raise exceptions.KubernetesValidationError([k], str(e)) from e

        instance = klass(**kwargs)

        if hasattr(instance, 'get_real_child_model'):
            klass_name = instance.get_real_child_model(data)
            if klass_name:
                instance = cls.__validate(data, klass_name)
        return instance

def check_pod_config(pod_config: dict) \
    -> Tuple[bool, Optional[str]]:
    """Check if the pod_config is a valid pod config.

    Uses the deserialize API from the kubernetes client library.

    This is a client-side validation, meant to catch common errors like
    unknown/misspelled fields, and missing required fields.

    The full validation however is done later on by the Kubernetes API server
    when the pod creation request is sent.

    Returns:
        bool: True if pod_config is valid.
        str: Error message about why the pod_config is invalid, None otherwise.
    """
    try:
        PodValidator.validate(pod_config)
    except exceptions.KubernetesValidationError as e:
        return False, f'Validation error in {".".join(e.path)}: {str(e)}'
    except Exception as e:  # pylint: disable=broad-except
        return False, f'Unexpected error: {str(e)}'
    return True, None


def is_kubeconfig_exec_auth(
        context: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """Checks if the kubeconfig file uses exec-based authentication

    Exec-based auth is commonly used for authenticating with cloud hosted
    Kubernetes services, such as GKE. Here is an example snippet from a
    kubeconfig using exec-based authentication for a GKE cluster:
    - name: mycluster
      user:
        exec:
          apiVersion: client.authentication.k8s.io/v1beta1
          command: /Users/romilb/google-cloud-sdk/bin/gke-gcloud-auth-plugin
          installHint: Install gke-gcloud-auth-plugin ...
          provideClusterInfo: true


    Using exec-based authentication is problematic when used in conjunction
    with kubernetes.remote_identity = LOCAL_CREDENTIAL in ~/.sky/config.yaml.
    This is because the exec-based authentication may not have the relevant
    dependencies installed on the remote cluster or may have hardcoded paths
    that are not available on the remote cluster.

    Returns:
        bool: True if exec-based authentication is used and LOCAL_CREDENTIAL
            mode is used for remote_identity in ~/.sky/config.yaml.
        str: Error message if exec-based authentication is used, None otherwise
    """
    k8s = kubernetes.kubernetes
    if context == kubernetes.in_cluster_context_name():
        # If in-cluster config is used, exec-based auth is not used.
        return False, None
    try:
        k8s.config.load_kube_config()
    except kubernetes.config_exception():
        # Using service account token or other auth methods, continue
        return False, None

    # Get active context and user from kubeconfig using k8s api
    all_contexts, current_context = kubernetes.list_kube_config_contexts()
    context_obj = current_context
    if context is not None:
        for c in all_contexts:
            if c['name'] == context:
                context_obj = c
                break
        else:
            raise ValueError(f'Kubernetes context {context!r} not found.')
    target_username = context_obj['context']['user']

    # Load the kubeconfig for the context
    kubeconfig_text = _get_kubeconfig_text_for_context(context)
    kubeconfig = yaml_utils.safe_load(kubeconfig_text)

    # Get the user details
    user_details = kubeconfig['users']

    # Find user matching the target username
    user_details = next(
        user for user in user_details if user['name'] == target_username)

    remote_identity = skypilot_config.get_effective_workspace_region_config(
        cloud='kubernetes',
        region=context,
        keys=('remote_identity',),
        default_value=schemas.get_default_remote_identity('kubernetes'))
    if ('exec' in user_details.get('user', {}) and
            schemas.canonical_remote_identity(remote_identity)
            == schemas.RemoteIdentityOptions.LOCAL_CREDENTIALS.value):
        ctx_name = context_obj['name']
        exec_msg = ('exec-based authentication is used for '
                    f'Kubernetes context {ctx_name!r}. '
                    'Make sure that the corresponding cloud provider is '
                    'also enabled through `sky check` (e.g.: GCP for GKE). '
                    'Alternatively, configure SkyPilot to create a service '
                    'account for running pods by setting the following in '
                    '~/.sky/config.yaml:\n'
                    '    kubernetes:\n'
                    '      remote_identity: SERVICE_ACCOUNT\n'
                    '    More: https://docs.skypilot.co/en/latest/'
                    'reference/config.html')
        return True, exec_msg
    return False, None


def _get_kubeconfig_text_for_context(context: Optional[str] = None) -> str:
    """Get the kubeconfig text for the given context.

    The kubeconfig might be multiple files, this function use kubectl to
    handle merging automatically.
    """
    # An argument list, not a shell string: a context name may contain any
    # character, including ones a shell would interpret.
    command = ['kubectl', 'config', 'view', '--minify']
    if context is not None:
        command.append(f'--context={context}')

    # Ensure subprocess inherits the current environment properly
    # This fixes the issue where kubectl can't find ~/.kube/config in API server context
    env = os.environ.copy()

    try:
        proc = subprocess.run(command,
                              check=False,
                              env=env,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE)
    except OSError as e:
        # E.g. kubectl is not installed. Raise the same error type as a
        # failed kubectl run, as the shell did when it could not find it.
        raise RuntimeError(
            f'Failed to get kubeconfig text for context {context}: {e}') from e
    if proc.returncode != 0:
        raise RuntimeError(
            f'Failed to get kubeconfig text for context {context}: {proc.stderr.decode("utf-8")}'
        )
    return proc.stdout.decode('utf-8')


@annotations.lru_cache(scope='request')
def get_current_kube_config_context_name() -> Optional[str]:
    """Get the current kubernetes context from the kubeconfig file

    Returns:
        str | None: The current kubernetes context if it exists, None otherwise
    """
    k8s = kubernetes.kubernetes
    try:
        _, current_context = kubernetes.list_kube_config_contexts()
        return current_context['name']
    except k8s.config.config_exception.ConfigException:
        # If kubeconfig is not available, check if running in-cluster and
        # return the in-cluster context name. This is needed when kubeconfig
        # is not uploaded to the pod (e.g., remote_identity: SERVICE_ACCOUNT)
        # but we still need to know the context name for operations like
        # port mode detection.
        if is_incluster_config_available():
            return kubernetes.in_cluster_context_name()
        return None


def is_incluster_config_available() -> bool:
    """Check if in-cluster auth is available.

    Note: We cannot use load_incluster_config() to check if in-cluster config
    is available because it will load the in-cluster config (if available)
    and modify the current global kubernetes config. We simply check if the
    service account token file exists to determine if in-cluster config may
    be available.
    """
    return os.path.exists('/var/run/secrets/kubernetes.io/serviceaccount/token')


def get_all_kube_context_names() -> List[str]:
    """Get all kubernetes context names available in the environment.

    Fetches context names from the kubeconfig file and in-cluster auth, if any.

    If running in-cluster and IN_CLUSTER_CONTEXT_NAME_ENV_VAR is not set,
    returns the default in-cluster kubernetes context name.

    Returns:
        List[Optional[str]]: The list of kubernetes context names if
            available, an empty list otherwise.
    """
    k8s = kubernetes.kubernetes
    context_names = []
    try:
        all_contexts, _ = kubernetes.list_kube_config_contexts()
        # all_contexts will always have at least one context. If kubeconfig
        # does not have any contexts defined, it will raise ConfigException.
        context_names = [context['name'] for context in all_contexts]
    except k8s.config.config_exception.ConfigException:
        # If no config found, continue
        pass
    if is_incluster_config_available():
        context_names.append(kubernetes.in_cluster_context_name())
    return context_names


# kube-system exists in every cluster and is never recreated, so its UID
# identifies the cluster a context points at, whatever the credentials or the
# route (direct, proxy, tunnel) used to reach it.
CLUSTER_IDENTITY_NAMESPACE = 'kube-system'
_CLUSTER_UID_READ_TIMEOUT_SECONDS = 5
_CLUSTER_UID_CACHE_TTL_SECONDS = 300
_CLUSTER_UID_FAILURE_CACHE_TTL_SECONDS = 30
# context -> (kubeconfig fingerprint, uid or None, expiry as time.monotonic()).
_cluster_uid_cache: Dict[Optional[str], Tuple[Tuple[Any, ...], Optional[str],
                                              float]] = {}
_cluster_uid_cache_lock = threading.Lock()


def read_cluster_uid(core, timeout: float) -> Optional[str]:
    """Reads the kube-system namespace UID through the given read API, e.g.
    reads.core_api(context, consistency=reads.FRESH)."""
    namespace = core.read_namespace(CLUSTER_IDENTITY_NAMESPACE,
                                    _request_timeout=timeout)
    if namespace is None or namespace.metadata is None:
        return None
    return namespace.metadata.uid


def get_cluster_uid(context: Optional[str],
                    use_cache: bool = True) -> Optional[str]:
    """Returns the UID of the cluster `context` points at.

    Returns None when kube-system cannot be read (e.g. no RBAC grant, the
    cluster is unreachable). Results are cached per process until a file on
    KUBECONFIG changes, since a rewritten kubeconfig may point `context` at
    another cluster.
    """
    now = time.monotonic()
    fingerprint = kubernetes.kubeconfig_fingerprint()
    if use_cache:
        with _cluster_uid_cache_lock:
            cached = _cluster_uid_cache.get(context)
        if (cached is not None and cached[0] == fingerprint and
                now < cached[2]):
            return cached[1]
    uid: Optional[str] = None
    try:
        # The in-cluster name, unlike None, never falls back to kubeconfig.
        uid = read_cluster_uid(reads.core_api(context, consistency=reads.FRESH),
                               _CLUSTER_UID_READ_TIMEOUT_SECONDS)
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to read the {CLUSTER_IDENTITY_NAMESPACE!r} '
                     f'namespace UID of context {context!r}: {e}')
    ttl = (_CLUSTER_UID_CACHE_TTL_SECONDS
           if uid else _CLUSTER_UID_FAILURE_CACHE_TTL_SECONDS)
    with _cluster_uid_cache_lock:
        _cluster_uid_cache[context] = (fingerprint, uid, time.monotonic() + ttl)
    return uid


@annotations.lru_cache(scope='request')
def get_kube_config_context_namespace(
        context_name: Optional[str] = None) -> str:
    """Get the current kubernetes context namespace from the kubeconfig file

    Returns:
        str: The current kubernetes context namespace if it exists, else
            the default namespace.
    """
    k8s = kubernetes.kubernetes
    ns_path = '/var/run/secrets/kubernetes.io/serviceaccount/namespace'
    # If using in-cluster context, first check for the environment variable,
    # then fall back to the service account namespace file. Uses the same logic
    # as adaptors.kubernetes._load_config() to stay consistent with in-cluster
    # config loading.
    if (context_name == kubernetes.in_cluster_context_name() or
            context_name is None):
        # First check for environment variable. We allow the env var to take
        # effect only when using in-cluster auth because the recommended way to
        # set the namespace when using kubeconfig is to change the namespace
        # configured in the context.
        env_namespace = os.getenv(
            kubernetes_constants.KUBERNETES_IN_CLUSTER_NAMESPACE_ENV_VAR)
        if env_namespace:
            return env_namespace
        # Fall back to service account namespace file
        if os.path.exists(ns_path):
            with open(ns_path, encoding='utf-8') as f:
                return f.read().strip()
    # If not in-cluster, get the namespace from kubeconfig
    try:
        contexts, current_context = kubernetes.list_kube_config_contexts()
        if context_name is None:
            context = current_context
        else:
            context = next((c for c in contexts if c['name'] == context_name),
                           None)
            if context is None:
                return DEFAULT_NAMESPACE

        if 'namespace' in context['context']:
            return context['context']['namespace']
        else:
            return DEFAULT_NAMESPACE
    except k8s.config.config_exception.ConfigException:
        return DEFAULT_NAMESPACE


def get_namespace(context: Optional[str] = None,
                  workspace: Optional[str] = None,
                  override_configs: Optional[Dict[str, Any]] = None,
                  cloud: str = 'kubernetes') -> str:
    """Resolve the Kubernetes namespace for ``context``, with fallback.

    Calls ``skypilot_config.get_effective_namespace`` to resolve the
    namespace from config; on miss, falls back to
    ``get_kube_config_context_namespace(context)`` (then ``"default"``).

    Drop-in replacement for ``get_kube_config_context_namespace`` at
    sites that have a workspace in scope.

    ``cloud`` selects the top-level config key the resolver consults
    (e.g. ``'kubernetes'`` vs ``'ssh'``).
    """
    config_namespace = skypilot_config.get_effective_namespace(
        cloud=cloud,
        region=context,
        workspace=workspace,
        override_configs=override_configs,
    )
    if config_namespace is not None:
        return config_namespace
    return get_kube_config_context_namespace(context)


def parse_cpu_or_gpu_resource_to_float(resource_str: str) -> float:
    if not resource_str:
        return 0.0
    if resource_str[-1] == 'm':
        return float(resource_str[:-1]) / 1000
    else:
        return float(resource_str)


def parse_cpu_or_gpu_resource(resource_qty_str: str) -> Union[int, float]:
    resource_str = str(resource_qty_str)
    if resource_str[-1] == 'm':
        # For example, '500m' rounds up to 1.
        return math.ceil(int(resource_str[:-1]) / 1000)
    else:
        return float(resource_str)


def parse_memory_resource(resource_qty_str: str,
                          unit: str = 'B') -> Union[int, float]:
    """Returns memory size in chosen units given a resource quantity string."""
    if unit not in MEMORY_SIZE_UNITS:
        valid_units = ', '.join(MEMORY_SIZE_UNITS.keys())
        raise ValueError(
            f'Invalid unit: {unit}. Valid units are: {valid_units}')

    resource_str = str(resource_qty_str)
    bytes_value: Union[int, float]
    try:
        bytes_value = int(resource_str)
    except ValueError:
        memory_size = re.sub(r'([KMGTPBm]+)', r' \1', resource_str)
        number, unit_index = [item.strip() for item in memory_size.split()]
        unit_index = unit_index[0]
        bytes_value = float(number) * MEMORY_SIZE_UNITS[unit_index]
    return bytes_value / MEMORY_SIZE_UNITS[unit]


class KubernetesInstanceType:
    """Class to represent the "Instance Type" in a Kubernetes.
    Since Kubernetes does not have a notion of instances, we generate
    virtual instance types that represent the resources requested by a
    pod ("node").
    This name captures the following resource requests:
        - CPU
        - Memory
        - Accelerators
    The name format is "{n}CPU--{k}GB" where n is the number of vCPUs and
    k is the amount of memory in GB. Accelerators can be specified by
    appending "--{type}:{a}" where type is the accelerator type and a
    is the number of accelerators.
    CPU and memory can be specified as floats. Accelerator count must be int.
    Examples:
        - 4CPU--16GB
        - 0.5CPU--1.5GB
        - 4CPU--16GB--V100:1
    """

    def __init__(self,
                 cpus: float,
                 memory: float,
                 accelerator_count: Optional[Union[int, float]] = None,
                 accelerator_type: Optional[str] = None):
        self.cpus = cpus
        self.memory = memory
        self.accelerator_count = accelerator_count
        self.accelerator_type = accelerator_type

    @property
    def name(self) -> str:
        """Returns the name of the instance."""
        assert self.cpus is not None
        assert self.memory is not None
        name = (f'{common_utils.format_float(self.cpus)}CPU--'
                f'{common_utils.format_float(self.memory)}GB')
        if self.accelerator_count:
            # Replace spaces with underscores in accelerator type to make it a
            # valid logical instance type name.
            assert self.accelerator_type is not None, self.accelerator_count
            acc_name = self.accelerator_type.replace(' ', '_')
            name += f'--{acc_name}:{self.accelerator_count}'
        return name

    @staticmethod
    def is_valid_instance_type(name: str) -> bool:
        """Returns whether the given name is a valid instance type."""
        pattern = re.compile(
            r'^(\d+(\.\d+)?CPU--\d+(\.\d+)?GB)(--[\w\d.-]+:\d+(\.\d+)?)?$')
        return bool(pattern.match(name))

    @classmethod
    def _parse_instance_type(
        cls, name: str
    ) -> Tuple[float, float, Optional[Union[int, float]], Optional[str]]:
        """Parses and returns resources from the given InstanceType name
        Returns:
            cpus | float: Number of CPUs
            memory | float: Amount of memory in GB
            accelerator_count | float: Number of accelerators
            accelerator_type | str: Type of accelerator
        """
        pattern = re.compile(
            r'^(?P<cpus>\d+(\.\d+)?)CPU--(?P<memory>\d+(\.\d+)?)GB(?:--(?P<accelerator_type>[\w\d.-]+):(?P<accelerator_count>\d+(\.\d+)?))?$'  # pylint: disable=line-too-long
        )
        match = pattern.match(name)
        if match:
            cpus = float(match.group('cpus'))
            memory = float(match.group('memory'))
            accelerator_count = match.group('accelerator_count')
            accelerator_type = match.group('accelerator_type')
            if accelerator_count:
                accelerator_count = (int(accelerator_count)
                                     if accelerator_count.isdigit() else
                                     float(accelerator_count))
                accelerator_type = str(accelerator_type)
            else:
                accelerator_count = None
                accelerator_type = None
            return cpus, memory, accelerator_count, accelerator_type
        else:
            raise ValueError(f'Invalid instance name: {name}')

    @classmethod
    def from_instance_type(cls, name: str) -> 'KubernetesInstanceType':
        """Returns an instance name object from the given name."""
        if not cls.is_valid_instance_type(name):
            raise ValueError(f'Invalid instance name: {name}')
        cpus, memory, accelerator_count, accelerator_type = \
            cls._parse_instance_type(name)
        return cls(cpus=cpus,
                   memory=memory,
                   accelerator_count=accelerator_count,
                   accelerator_type=accelerator_type)

    @classmethod
    def from_resources(cls,
                       cpus: float,
                       memory: float,
                       accelerator_count: Union[float, int] = 0,
                       accelerator_type: str = '') -> 'KubernetesInstanceType':
        """Returns an instance name object from the given resources.
        If accelerator_count is not an int, it will be rounded up since GPU
        requests in Kubernetes must be int.
        """
        name = f'{cpus}CPU--{memory}GB'
        # Round up accelerator_count if it is not an int, unless an
        # AcceleratorSource may serve the fraction with a part of the
        # accelerator (see resolve_accelerator_request).
        if (float(accelerator_count).is_integer() or
                not plugin_extensions.AcceleratorSource.is_registered()):
            accelerator_count = math.ceil(accelerator_count)
        if accelerator_count > 0:
            name += f'--{accelerator_type}:{accelerator_count}'
        return cls(cpus=cpus,
                   memory=memory,
                   accelerator_count=accelerator_count,
                   accelerator_type=accelerator_type)

    def __str__(self):
        return self.name


def construct_ssh_jump_command(private_key_path: str,
                               ssh_jump_ip: str,
                               ssh_jump_port: Optional[int] = None,
                               ssh_jump_user: str = 'sky',
                               proxy_cmd_path: Optional[str] = None,
                               proxy_cmd_target_pod: Optional[str] = None,
                               current_kube_context: Optional[str] = None,
                               current_kube_namespace: Optional[str] = None,
                               host_network: bool = False) -> str:
    ssh_jump_proxy_command = (f'ssh -tt -i {private_key_path} '
                              '-o StrictHostKeyChecking=no '
                              '-o UserKnownHostsFile=/dev/null '
                              f'-o IdentitiesOnly=yes '
                              r'-W \[%h\]:%p '
                              f'{ssh_jump_user}@{ssh_jump_ip}')
    if ssh_jump_port is not None:
        ssh_jump_proxy_command += f' -p {ssh_jump_port} '
    if proxy_cmd_path is not None:
        proxy_cmd_path = os.path.expanduser(proxy_cmd_path)
        # adding execution permission to the proxy command script
        os.chmod(proxy_cmd_path, os.stat(proxy_cmd_path).st_mode | 0o111)
        proxy_cmd_args = [proxy_cmd_path]
        if current_kube_context is not None:
            proxy_cmd_args += ['-c', current_kube_context]
        if current_kube_namespace is not None:
            proxy_cmd_args += ['-n', current_kube_namespace]
        # Pass hostNetwork as a flag: it's known statically here, so the
        # proxy script avoids a per-connection `kubectl get pod` probe
        # (zero extra kubectl calls on the common non-hostNetwork path).
        if host_network:
            proxy_cmd_args.append('-N')
        proxy_cmd_args.append(str(proxy_cmd_target_pod))
        # ssh runs the ProxyCommand with a shell, and the context name may
        # contain shell syntax, so quote each argument and then the whole
        # option value. For names without shell syntax this produces the
        # same string as before.
        proxy_cmd = ' '.join(shlex.quote(arg) for arg in proxy_cmd_args)
        ssh_jump_proxy_command += f' -o ProxyCommand={shlex.quote(proxy_cmd)}'
    return ssh_jump_proxy_command


def get_ssh_proxy_command(
    pod_name: str,
    private_key_path: str,
    context: Optional[str],
    namespace: str,
    host_network: bool = False,
) -> str:
    """Generates the SSH proxy command to connect to the pod.

    Uses a direct port-forwarding.

    By default, establishing an SSH connection creates a communication
    channel to a remote node by setting up a TCP connection. When a
    ProxyCommand is specified, this default behavior is overridden. The command
    specified in ProxyCommand is executed, and its standard input and output
    become the communication channel for the SSH session.

    Pods within a Kubernetes cluster have internal IP addresses that are
    typically not accessible from outside the cluster. Since the default TCP
    connection of SSH won't allow access to these pods, we employ a
    ProxyCommand to establish the required communication channel.

    'kubectl port-forward' sets up a tunnel between a local port
    (127.0.0.1:23100) and port 22 of the provisioned pod. Then we establish TCP
    connection to the local end of this tunnel, 127.0.0.1:23100, using 'socat'.
    All of this is done in a ProxyCommand script. Any stdin provided on the
    local machine is forwarded through this tunnel to the application
    (SSH server) listening in the pod. Similarly, any output from the
    application in the pod is tunneled back and displayed in the terminal on
    the local machine.

    Args:
        pod_name: str; The Kubernetes pod name that will be used as the
            target for SSH.
        private_key_path: str; Path to the private key to use for SSH.
            This key must be authorized to access the SSH jump pod.
        namespace: Kubernetes namespace to use.
        host_network: bool; Whether the target pod runs with
            ``hostNetwork: true``. When True the proxy script reads the
            pod's assigned sshd port off the pod spec; when False it
            skips that lookup and uses port 22. Passed as a flag so the
            common path makes no kubectl call at all -- the port itself
            cannot be passed, since this command is built during auth
            setup, before the pod exists.
    """
    ssh_jump_ip = '127.0.0.1'  # Local end of the port-forward tunnel
    assert private_key_path is not None, 'Private key path must be provided'
    ssh_jump_proxy_command_path = create_proxy_command_script()
    ssh_jump_proxy_command = construct_ssh_jump_command(
        private_key_path,
        ssh_jump_ip,
        ssh_jump_user=constants.SKY_SSH_USER_PLACEHOLDER,
        proxy_cmd_path=ssh_jump_proxy_command_path,
        proxy_cmd_target_pod=pod_name,
        # We embed both the current context and namespace to the SSH proxy
        # command to make sure SSH still works when the current
        # context/namespace is changed by the user.
        current_kube_context=context,
        current_kube_namespace=namespace,
        host_network=host_network)
    return ssh_jump_proxy_command


def create_proxy_command_script() -> str:
    """Creates a ProxyCommand script that uses kubectl port-forward to setup
    a tunnel between a local port and the SSH server in the pod.

    Returns:
        str: Path to the ProxyCommand script.
    """
    port_fwd_proxy_cmd_path = os.path.expanduser(PORT_FORWARD_PROXY_CMD_PATH)
    os.makedirs(os.path.dirname(port_fwd_proxy_cmd_path),
                exist_ok=True,
                mode=0o700)

    root_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    template_path = os.path.join(root_dir, 'templates',
                                 PORT_FORWARD_PROXY_CMD_TEMPLATE)
    # Copy the template to the proxy command path. We create a copy to allow
    # different users sharing the same SkyPilot installation to have their own
    # proxy command scripts.
    shutil.copy(template_path, port_fwd_proxy_cmd_path)
    # Set the permissions to 700 to ensure only the owner can read, write,
    # and execute the file.
    os.chmod(port_fwd_proxy_cmd_path, 0o700)
    # Return the path to the proxy command script without expanding the user
    # home directory to be compatible when a SSH is called from a client in
    # client-server mode.
    return PORT_FORWARD_PROXY_CMD_PATH


def check_port_forward_mode_dependencies(
        raise_error: bool = True) -> Optional[List[str]]:
    """Checks if 'socat' and 'nc' are installed

    Args:
        raise_error: set to true when the dependencies need to be present.
            set to false for `sky check`, where reason strings are compiled
            at the end.

    Returns: the reasons list if there are missing dependencies.
    """

    # errors
    socat_message = (
        '`socat` is required to setup Kubernetes cloud with '
        f'`{kubernetes_enums.KubernetesNetworkingMode.PORTFORWARD.value}` '  # pylint: disable=line-too-long
        'default networking mode and it is not installed. ')
    netcat_default_message = (
        '`nc` is required to setup Kubernetes cloud with '
        f'`{kubernetes_enums.KubernetesNetworkingMode.PORTFORWARD.value}` '  # pylint: disable=line-too-long
        'default networking mode and it is not installed. ')
    netcat_macos_message = (
        'The default MacOS `nc` is installed. However, for '
        f'`{kubernetes_enums.KubernetesNetworkingMode.PORTFORWARD.value}` '  # pylint: disable=line-too-long
        'default networking mode, GNU netcat is required. ')

    # save
    reasons = []
    required_binaries = []

    # Ensure socat is installed
    try:
        subprocess.run(['socat', '-V'],
                       stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL,
                       check=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        required_binaries.append('socat')
        reasons.append(socat_message)

    # Ensure netcat is installed
    #
    # In some cases, the user may have the default MacOS nc installed, which
    # does not support the -z flag. To use the -z flag for port scanning,
    # they need GNU nc installed. We check for this case and raise an error.
    try:
        netcat_output = subprocess.run(['nc', '-h'],
                                       capture_output=True,
                                       check=False)
        nc_mac_installed = netcat_output.returncode == 1 and 'apple' in str(
            netcat_output.stderr)

        if nc_mac_installed:
            required_binaries.append('netcat')
            reasons.append(netcat_macos_message)
        elif netcat_output.returncode != 0:
            required_binaries.append('netcat')
            reasons.append(netcat_default_message)

    except FileNotFoundError:
        required_binaries.append('netcat')
        reasons.append(netcat_default_message)

    if required_binaries:
        reasons.extend([
            'On Debian/Ubuntu, install the missing dependenc(ies) with:',
            f'  $ sudo apt install {" ".join(required_binaries)}',
            'On MacOS, install with: ',
            f'  $ brew install {" ".join(required_binaries)}',
        ])
        if raise_error:
            with ux_utils.print_exception_no_traceback():
                raise RuntimeError('\n'.join(reasons))
        return reasons
    return None


def get_endpoint_debug_message(context: Optional[str] = None) -> str:
    """ Returns a string message for user to debug Kubernetes port opening

    Polls the configured ports mode on Kubernetes to produce an
    appropriate error message with debugging hints.

    Also checks if the
    """
    port_mode = network_utils.get_port_mode(None, context)
    if port_mode == kubernetes_enums.KubernetesPortMode.INGRESS:
        endpoint_type = 'Ingress'
        debug_cmd = 'kubectl describe ingress && kubectl describe ingressclass'
    elif port_mode == kubernetes_enums.KubernetesPortMode.LOADBALANCER:
        endpoint_type = 'LoadBalancer'
        debug_cmd = 'kubectl describe service'
    elif port_mode == kubernetes_enums.KubernetesPortMode.PODIP:
        endpoint_type = 'PodIP'
        debug_cmd = 'kubectl describe pod'
    return ENDPOINTS_DEBUG_MESSAGE.format(endpoint_type=endpoint_type,
                                          debug_cmd=debug_cmd)


# Sidecar container names.
_DIND_CONTAINER_NAME = 'dind'
_BUILDKITD_CONTAINER_NAME = 'buildkitd'
# Cache subPath prefixes (used to isolate per-pod cache in a shared PVC).
_DIND_CACHE_SUBPATH_PREFIX = 'var_lib_docker'
_BUILDKIT_CACHE_SUBPATH_PREFIX = 'buildkit_cache'


class DockerMode(str, enum.Enum):
    """Modes for the ``enable_docker`` config."""
    ALL = 'ALL'
    BUILD = 'BUILD'


@dataclasses.dataclass(frozen=True)
class DockerSidecarDefaults:
    """Default image and volume names for a Docker sidecar mode."""
    image: str
    cli_image: str
    cache_vol_name: str
    cache_mount: str


@dataclasses.dataclass(frozen=True)
class DockerConfig:
    """Normalized ``enable_docker`` config produced by
    :func:`normalize_enable_docker_config`."""
    mode: DockerMode
    cache_volume: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a plain dict (for YAML round-trip via provider)."""
        return {'mode': self.mode.value, 'cache_volume': self.cache_volume}

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> 'DockerConfig':
        """Reconstruct from a dict (e.g. read back from provider config)."""
        return cls(mode=DockerMode(d['mode']),
                   cache_volume=d.get('cache_volume'))


# Default images for each enable_docker mode.
DOCKER_SIDECAR_DEFAULTS: Dict[DockerMode, DockerSidecarDefaults] = {
    DockerMode.ALL: DockerSidecarDefaults(
        image='docker:29.3-dind',
        cli_image='docker:29.3-cli',
        cache_vol_name='dind-storage',
        cache_mount='/var/lib/docker',
    ),
    DockerMode.BUILD: DockerSidecarDefaults(
        image='moby/buildkit:v0.28.0-rootless',
        cli_image='docker:29.3-cli',
        cache_vol_name='buildkit-cache',
        cache_mount='/home/user/.local/share/buildkit',
    ),
}


def normalize_enable_docker_config(
    raw: Union[bool, str, Dict[str, Any], None],) -> Optional[DockerConfig]:
    """Normalize ``enable_docker`` config into a :class:`DockerConfig`.

    Returns ``None`` when disabled.
    """
    if raw is None or raw is False:
        return None
    if raw is True or raw == DockerMode.ALL:
        return DockerConfig(mode=DockerMode.ALL)
    if raw == DockerMode.BUILD:
        return DockerConfig(mode=DockerMode.BUILD)
    if isinstance(raw, dict):
        if 'mode' not in raw:
            # Empty dict or dict without 'mode' key (e.g. default_value
            # from config lookup) — treat as disabled.
            return None
        mode_val = raw['mode']
        if mode_val is False:
            return None
        mode = DockerMode(mode_val)
        return DockerConfig(mode=mode, cache_volume=raw.get('cache_volume'))
    raise ValueError(f'Invalid enable_docker value: {raw!r}')


def inject_docker_cache_volume(
    pod_spec: Dict[str, Any],
    docker_config: DockerConfig,
    pvc_name: Optional[str],
    context: Optional[str],
    namespace: str,
) -> None:
    """Inject a cache volume + volumeMount into the Docker sidecar container.

    Mutates *pod_spec* in place.

    * If *pvc_name* is set, a PVC-backed volume with a per-pod ``subPath``
      is added (for persistent cache).  For BuildKit the pod-level
      ``securityContext.fsGroup`` is set so the rootless daemon (uid 1000)
      can write to the PVC.
    * Otherwise an ``emptyDir`` is added so the builder avoids writing to
      the container overlay (nested overlayfs causes perf/stability issues
      for DinD).
    * If the user already mounted something at the cache path via
      ``pod_config``, this function is a no-op.
    """
    mode = docker_config.mode
    defaults = DOCKER_SIDECAR_DEFAULTS[mode]
    ctr_name = (_DIND_CONTAINER_NAME
                if mode == DockerMode.ALL else _BUILDKITD_CONTAINER_NAME)
    cache_vol_name = defaults.cache_vol_name
    cache_mount = defaults.cache_mount

    # Check if the user already mounted a volume at the cache path
    # via pod_config (e.g. manual emptyDir or hostPath).
    for ctr in pod_spec['spec'].get('containers', []):
        if ctr['name'] == ctr_name:
            for vm in ctr.get('volumeMounts', []):
                if vm.get('mountPath') == cache_mount:
                    return  # User-provided mount takes precedence.
            break

    if pvc_name:
        # PVC path: per-pod subPath for isolation.
        # For rootless buildkitd (uid/gid 1000), set fsGroup so the PVC
        # mount is writable.
        if mode == DockerMode.BUILD:
            pod_sec = pod_spec['spec'].setdefault('securityContext', {})
            pod_sec.setdefault('fsGroup', 1000)
            pod_sec.setdefault('fsGroupChangePolicy', 'OnRootMismatch')

        prefix = (_DIND_CACHE_SUBPATH_PREFIX
                  if mode == DockerMode.ALL else _BUILDKIT_CACHE_SUBPATH_PREFIX)
        pod_name = pod_spec['metadata']['name']
        hash_key = f'{context or ""}:{namespace}:{pod_name}'
        sub_path = (f'{prefix}_'
                    f'{hashlib.sha256(hash_key.encode()).hexdigest()[:12]}')

        # Reuse an existing volume entry for this PVC if one already exists
        # (avoids duplicate spec.volumes entries).
        existing_vol = next((
            v['name']
            for v in pod_spec['spec'].get('volumes', [])
            if v.get('persistentVolumeClaim', {}).get('claimName') == pvc_name),
                            None)
        if existing_vol:
            vol_name = existing_vol
        else:
            vol_name = cache_vol_name
            pod_spec['spec'].setdefault('volumes', []).append({
                'name': vol_name,
                'persistentVolumeClaim': {
                    'claimName': pvc_name
                },
            })

        for ctr in pod_spec['spec'].get('containers', []):
            if ctr['name'] == ctr_name:
                ctr.setdefault('volumeMounts', []).append({
                    'name': vol_name,
                    'mountPath': cache_mount,
                    'subPath': sub_path,
                })
    else:
        # No PVC: add an emptyDir so the builder doesn't write to the
        # container overlay layer.
        pod_spec['spec'].setdefault('volumes', []).append({
            'name': cache_vol_name,
            'emptyDir': {},
        })
        for ctr in pod_spec['spec'].get('containers', []):
            if ctr['name'] == ctr_name:
                ctr.setdefault('volumeMounts', []).append({
                    'name': cache_vol_name,
                    'mountPath': cache_mount,
                })


# Capabilities a task/requester-supplied pod_config may add: the Kubernetes
# Pod Security Standards baseline add-list, plus IPC_LOCK, which RDMA /
# InfiniBand workloads (and SkyPilot's own template) need to pin registration
# memory. Everything else (SYS_ADMIN, NET_ADMIN, SYS_PTRACE, ...) can reach
# the node or other tenants.
_TASK_ALLOWED_CAPABILITIES = frozenset({
    'AUDIT_WRITE',
    'CHOWN',
    'DAC_OVERRIDE',
    'FOWNER',
    'FSETID',
    'IPC_LOCK',
    'KILL',
    'MKNOD',
    'NET_BIND_SERVICE',
    'SETFCAP',
    'SETGID',
    'SETPCAP',
    'SETUID',
    'SYS_CHROOT',
})


@dataclasses.dataclass(frozen=True)
class TaskEscalationAllowlist:
    """The escalation shapes an admin lets task pod_config set.

    All shapes default to off. An admin opts a context in through
    ``kubernetes.allow_task_escalations`` in the API server's own config
    (see :func:`get_task_escalation_allowlist`); every field outside these
    shapes stays rejected.
    """
    # runAsUser: 0, at the pod level or on any container.
    run_as_user_zero: bool = False
    # privileged: true on any container (which also permits
    # allowPrivilegeEscalation, implied for a privileged container).
    privileged: bool = False
    # hostPath volumes whose path is under one of these absolute prefixes.
    # Such a volume must be mounted readOnly: a task with a writable mount
    # under an allowed prefix can plant a symlink there for the next task
    # (the PodSecurityPolicy allowedHostPaths caveat).
    host_path_prefixes: Tuple[str, ...] = ()
    # Prefixes whose hostPath volumes may also be mounted read-write.
    # A writable prefix is equivalent to root on the node.
    writable_host_path_prefixes: Tuple[str, ...] = ()
    # Capabilities a task may add beyond _TASK_ALLOWED_CAPABILITIES.
    capabilities: FrozenSet[str] = frozenset()
    # Audiences of projected serviceAccountToken volumes a task may request.
    # A projection with no audience targets the Kubernetes API and is never
    # allowed.
    service_account_token_audiences: Tuple[str, ...] = ()

    @classmethod
    def from_config(cls, raw: Any) -> 'TaskEscalationAllowlist':
        """Parses the ``kubernetes.allow_task_escalations`` config value.

        The config schema types the value; this only normalizes (capability
        names to uppercase, empty strings dropped). ``None``/``{}`` parse to
        the all-off default.
        """
        if raw is None or raw is False or raw == {}:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError(f'Invalid allow_task_escalations value: {raw!r}')

        def _strings(key: str) -> Tuple[str, ...]:
            # Drop empty/blank entries: an empty audience would match a
            # projection whose audience Kubernetes defaults to the API
            # server's, and an empty prefix matches nothing anyway.
            return tuple(entry for entry in raw.get(key) or []
                         if isinstance(entry, str) and entry.strip())

        capabilities = _strings('capabilities')
        return cls(
            run_as_user_zero=raw.get('run_as_user_zero') is True,
            privileged=raw.get('privileged') is True,
            host_path_prefixes=_strings('host_path_prefixes'),
            writable_host_path_prefixes=_strings('writable_host_path_prefixes'),
            capabilities=frozenset(str(cap).upper() for cap in capabilities),
            service_account_token_audiences=_strings(
                'service_account_token_audiences'))


def get_task_escalation_allowlist(
        cloud_str: str, context: Optional[str]) -> TaskEscalationAllowlist:
    """The admin's opt-in for escalation fields in task pod_config.

    Read from the API server's own CURRENT config
    (``get_current_server_region_config``), so neither a task override nor
    a client config can turn it on — the key is in
    ``SKIPPED_CLIENT_OVERRIDE_KEYS`` and is not task-overridable — and a
    job whose submit-time config predates the opt-in still picks it up on
    its next retry (a consolidated controller replays that older config as
    its loaded config). The all-off default keeps every escalation field
    rejected. A controller on its own cluster cannot read the main server's
    config; jobs there need a resubmit after the opt-in.

    Only Kubernetes has the opt-in. SSH node pools share the pod_config
    plumbing but keep the default.

    Per the established Kubernetes config semantics, list values from a
    context are APPENDED to the global ones, while a boolean set in a
    context REPLACES the global one.
    """
    if cloud_str != 'kubernetes':
        return TaskEscalationAllowlist()
    raw = skypilot_config.get_current_server_region_config(
        cloud=cloud_str, keys=('allow_task_escalations',), region=context)
    return TaskEscalationAllowlist.from_config(raw)


def _host_path_access(path: Any, read_only: Tuple[str, ...],
                      writable: Tuple[str, ...]) -> Optional[str]:
    """A hostPath ``path``'s access under the admin's prefixes.

    Returns ``'rw'`` when the path falls under a writable prefix, ``'ro'``
    when under a read-only one, ``None`` otherwise. Fails closed: anything
    that is not an absolute, ``..``-free path under a prefix gets ``None``
    (the Kubernetes API server rejects ``..`` in a hostPath; this check
    does not lean on that). Prefix matching is on path boundaries, so
    ``/etc/nccl`` covers ``/etc/nccl/topo.xml`` but not ``/etc/nccl2``.

    Spelling only: the API server cannot resolve symlinks on the target
    node, and kubelet follows them at mount time. Opting a prefix in is the
    admin vouching for that subtree on the node — the same trust the
    server-global ``pod_config`` hostPath already requires. A writable
    prefix goes further: a task can plant a symlink under it for the next
    task, so a writable prefix is equivalent to root on the node.
    """
    if not isinstance(path, str) or not path.startswith('/'):
        return None
    if '..' in path.split('/'):
        return None

    def _under(prefixes: Tuple[str, ...]) -> bool:
        for prefix in prefixes:
            if not isinstance(prefix, str) or not prefix.startswith('/'):
                continue
            if '..' in prefix.split('/'):
                continue
            boundary = prefix.rstrip('/')
            if path == boundary or path.startswith(boundary + '/'):
                return True
        return False

    if _under(writable):
        return 'rw'
    if _under(read_only):
        return 'ro'
    return None


def _projected_service_account_tokens(volume: Dict[str, Any]) -> List[Any]:
    """The serviceAccountToken projections of a pod_config volume."""
    sources = (volume.get('projected') or {}).get('sources') or []
    return [
        src['serviceAccountToken']
        for src in sources
        if isinstance(src, dict) and 'serviceAccountToken' in src
    ]


def _pod_spec_identity_key_conflicts(spec: Dict[str, Any]) -> List[str]:
    """The pod_config spec fields that hand the pod the API identity itself.

    ``serviceAccountName`` / ``serviceAccount`` (value-qualified: volumes
    and specs patch-merge by name, so a requester must not redefine an
    admin's setting) and ``automountServiceAccountToken``.
    """
    conflicts = [
        f'pod_config.spec.{key}={spec[key]!r}' for key in ('serviceAccountName',
                                                           'serviceAccount')
        if key in spec
    ]
    if spec.get('automountServiceAccountToken') is True:
        conflicts.append('pod_config.spec.automountServiceAccountToken')
    return conflicts


def _projected_token_volume_conflicts(
    spec: Dict[str, Any], allowed_audiences: Tuple[str, ...] = ()) -> List[str]:
    """The projected serviceAccountToken volumes a spec must not keep.

    The violation string carries the token projections, so a requester
    cannot redefine an admin's volume name with a different projection. A
    volume is exempt when every one of its projections targets an
    admin-approved audience — such a token cannot talk to the Kubernetes
    API (it is an outbound identity, e.g. GCP workload identity
    federation). A projection with no audience targets the API and is never
    exempt.
    """
    conflicts = []
    for volume in spec.get('volumes') or []:
        if not isinstance(volume, dict):
            continue
        tokens = _projected_service_account_tokens(volume)
        if not tokens:
            continue
        if all(
                isinstance(token, dict) and isinstance(token.get(
                    'audience'), str) and token['audience'] in allowed_audiences
                for token in tokens):
            continue
        conflicts.append(f'pod_config.spec.volumes[{volume.get("name")}]'
                         f' (projected serviceAccountToken={tokens!r})')
    return conflicts


# Points at the admin opt-in when what got rejected is allowlist-shaped.
_ESCALATION_ALLOWLIST_HINT = (
    ' An admin can permit some of these fields in task pod_config by '
    'setting `kubernetes.allow_task_escalations` in the API server\'s own '
    'config.')


def _escalation_allowlist_hint(violations: List[str]) -> str:
    joined = ' '.join(violations)
    if any(marker in joined
           for marker in ('runAsUser=0', '.privileged', 'hostPath',
                          'capabilities.add', 'projected serviceAccountToken')):
        return _ESCALATION_ALLOWLIST_HINT
    return ''


def task_pod_config_escalation_violations(
        pod_config: Dict[str, Any],
        allowed: Optional[TaskEscalationAllowlist] = None) -> List[str]:
    """The privilege-escalation fields present in a ``pod_config``'s spec.

    The strings qualify by value or name where two configs could set the same
    field differently (nodeName, serviceAccountName, capabilities), so that
    ``check_client_pod_config_no_escalation`` can tell an admin's own setting
    from one a requester layered on top of it.

    ``allowed`` is the admin's :class:`TaskEscalationAllowlist`; the shapes
    it names are not reported. ``None`` (the default) rejects everything,
    the behavior without an opt-in.
    """
    if allowed is None:
        allowed = TaskEscalationAllowlist()
    spec = (pod_config or {}).get('spec') or {}
    if not isinstance(spec, dict):
        # Schema validity is checked separately by check_pod_config(); nothing
        # to scan here for a malformed spec.
        return []
    violations: List[str] = []

    # Pinning to an arbitrary node bypasses the scheduler and its placement
    # controls (e.g. landing on a control-plane node).
    if spec.get('nodeName'):
        violations.append(f'pod_config.spec.nodeName={spec["nodeName"]!r}')
    # Sharing host namespaces exposes host processes / network / IPC.
    for key in ('hostNetwork', 'hostPID', 'hostIPC'):
        if spec.get(key) is True:
            violations.append(f'pod_config.spec.{key}')
    # hostPath mounts arbitrary node paths (e.g. '/') into the pod. The
    # violation carries the whole hostPath dict: volumes patch-merge by
    # name, so a requester must not redefine an admin's volume name with a
    # different path. An admin may open specific path prefixes
    # through allow_task_escalations.host_path_prefixes; a volume under a
    # read-only prefix must be mounted readOnly, unless the prefix is also
    # in writable_host_path_prefixes (a writable prefix is equivalent to
    # root on the node: a task can plant a symlink under it for the next
    # task).
    def _volume_mounts(volume_name: str) -> List[Dict[str, Any]]:
        mounts = []
        for containers in (spec.get('containers'), spec.get('initContainers'),
                           spec.get('ephemeralContainers')):
            for ctr in containers or []:
                if not isinstance(ctr, dict):
                    continue
                for mount in ctr.get('volumeMounts') or []:
                    if (isinstance(mount, dict) and
                            mount.get('name') == volume_name):
                        mounts.append(mount)
        return mounts

    for volume in spec.get('volumes') or []:
        if isinstance(volume, dict) and volume.get('hostPath'):
            host_path = volume.get('hostPath')
            path = host_path.get('path') if isinstance(host_path,
                                                       dict) else None
            name = volume.get('name', '<unnamed>')
            access = _host_path_access(path, allowed.host_path_prefixes,
                                       allowed.writable_host_path_prefixes)
            if access is None:
                violations.append(f'pod_config.spec.volumes[{name}].hostPath='
                                  f'{volume["hostPath"]!r}')
            elif access == 'ro':
                # A mount this layer writes for a read-only-prefix volume
                # must say readOnly: true -- a read-write one would let a
                # task plant a symlink under the prefix for the next task.
                # Omission is refused too: the provenance of this layer is
                # lost once a managed job reaches a dedicated controller
                # (its shipped config is read as server config there), so
                # the rendered check cannot be relied on to catch it. Mounts
                # from other layers (the template, the server's pod_config)
                # are not this layer's and are judged on the rendered pod.
                if any(
                        mount.get('readOnly') is not True
                        for mount in _volume_mounts(name)):
                    violations.append(
                        f'pod_config.spec.volumes[{name}].hostPath'
                        ' (read-write mount of a read-only prefix)')

    # Pod-level securityContext running as root.
    pod_sc = spec.get('securityContext') or {}
    if (isinstance(pod_sc, dict) and pod_sc.get('runAsUser') == 0 and
            not allowed.run_as_user_zero):
        violations.append('pod_config.spec.securityContext.runAsUser=0')

    # Per-container escalation, across every container kind.
    def _check_containers(containers: Any, kind: str) -> None:
        for ctr in containers or []:
            if not isinstance(ctr, dict):
                continue
            name = ctr.get('name', '<unnamed>')
            sc = ctr.get('securityContext') or {}
            if not isinstance(sc, dict):
                continue
            base = f'pod_config.spec.{kind}[{name}].securityContext'
            if sc.get('privileged') is True and not allowed.privileged:
                violations.append(f'{base}.privileged')
            # Kubernetes treats allowPrivilegeEscalation as always true for
            # a privileged container, so the privileged opt-in covers it.
            if (sc.get('allowPrivilegeEscalation') is True and
                    not allowed.privileged):
                violations.append(f'{base}.allowPrivilegeEscalation')
            caps = sc.get('capabilities') or {}
            if isinstance(caps, dict) and caps.get('add'):
                added = [
                    str(cap)
                    for cap in caps['add']
                    if str(cap).upper() not in _TASK_ALLOWED_CAPABILITIES and
                    str(cap).upper() not in allowed.capabilities
                ]
                if added:
                    violations.append(
                        f'{base}.capabilities.add[{",".join(added)}]')
            if sc.get('runAsUser') == 0 and not allowed.run_as_user_zero:
                violations.append(f'{base}.runAsUser=0')

    _check_containers(spec.get('containers'), 'containers')
    _check_containers(spec.get('initContainers'), 'initContainers')
    _check_containers(spec.get('ephemeralContainers'), 'ephemeralContainers')

    # Attaching or re-mounting a ServiceAccount identity (e.g. the API
    # server's own skypilot-api-sa, whose ClusterRole holds cluster-wide
    # RBAC) would run the pod under that identity -- a cluster takeover
    # (GHSA-4p22 Sink B). These are the same fields `remote_identity: NONE`
    # refuses, so reuse that list. `remote_identity` itself is guarded
    # separately (Kubernetes._refuse_task_fixed_service_account).
    # serviceAccountName / serviceAccount / automountServiceAccountToken
    # hand the pod the API identity itself; they have no allowlist shape.
    violations.extend(_pod_spec_identity_key_conflicts(spec))
    # A projected serviceAccountToken volume is exempt when every one of its
    # projections targets an admin-approved audience: such a token cannot
    # talk to the Kubernetes API (it is an outbound identity, e.g. GCP
    # workload identity federation). A projection with no audience targets
    # the API and is never exempt.
    violations.extend(
        _projected_token_volume_conflicts(
            spec, allowed.service_account_token_audiences))
    return violations


def check_task_pod_config_no_escalation(
        pod_config: Dict[str, Any],
        allowed: Optional[TaskEscalationAllowlist] = None) -> None:
    """Rejects privilege-escalating fields in a *task-supplied* pod_config.

    A task's ``config.kubernetes.pod_config`` is untrusted input: the API
    server merges it into the pod it then creates with its own Kubernetes
    credentials. Without a check, a plain ``user``-role caller could set
    ``privileged`` + ``hostPath: /`` + ``nodeName`` and land a pod that is
    root on a node (GHSA-4p22). This rejects the dangerous fields, mirroring
    the Kubernetes Pod Security Standards baseline/restricted profiles.

    Only the untrusted task override is passed here -- never the merged
    result and never the trusted server-global ``kubernetes.pod_config``,
    which SkyPilot admins legitimately use to emit ``privileged`` (FUSE
    daemonset) and ``hostPath`` (volumes feature). Benign fields
    (tolerations, nodeSelector, resources, imagePullSecrets, ...) are not
    listed and pass through untouched.

    ``allowed`` is the admin's ``kubernetes.allow_task_escalations`` (see
    :func:`get_task_escalation_allowlist`); the shapes it names are
    permitted, everything else stays rejected.

    Raises:
        exceptions.InvalidSkyPilotConfigError: if any escalation field is set.
    """
    violations = task_pod_config_escalation_violations(pod_config, allowed)
    if violations:
        raise exceptions.InvalidSkyPilotConfigError(
            'The task config.kubernetes.pod_config contains fields that '
            'would let the task pod escalate to the node / host or run under '
            'another identity, which is not allowed for task-supplied '
            'overrides: ' + ', '.join(violations) +
            '. These fields are only permitted in the admin-managed '
            'server-global kubernetes.pod_config. Remove them, or use the '
            'dedicated features (e.g. volumes) instead.' +
            _escalation_allowlist_hint(violations))


def check_client_pod_config_no_escalation(
        effective_pod_config: Dict[str, Any],
        server_pod_config: Dict[str, Any],
        allowed: Optional[TaskEscalationAllowlist] = None) -> None:
    """Rejects escalation fields a requester's config layered over the
    server's own pod_config.

    On the API server, the loaded config during a request already carries the
    requester's client config (``override_skypilot_config`` in the request
    executor), and ``kubernetes.pod_config`` is not among the skipped client
    override keys -- so the "server-global" pod_config is not fully trusted
    either (GHSA-4p22). This diffs the effective pod_config against the
    server's own (``get_server_region_config``) and rejects escalation fields
    the requester introduced or changed. A field the admin's own config
    already sets, with the same value, is left alone.

    ``allowed`` is the admin's ``kubernetes.allow_task_escalations``; the
    shapes it names are exempt on both sides of the diff.

    Raises:
        exceptions.InvalidSkyPilotConfigError: if the requester's layer
            introduced or changed an escalation field.
    """
    server_violations = set(
        task_pod_config_escalation_violations(server_pod_config, allowed))
    extra = [
        violation for violation in task_pod_config_escalation_violations(
            effective_pod_config, allowed) if violation not in server_violations
    ]
    if extra:
        raise exceptions.InvalidSkyPilotConfigError(
            'Your SkyPilot config\'s kubernetes.pod_config contains fields '
            'that would let the task pod escalate to the node / host or run '
            'under another identity: ' + ', '.join(extra) +
            '. These fields can only be set by an admin, in the API server\'s '
            'config. Remove them from your ~/.sky/config.yaml, or use the '
            'dedicated features (e.g. volumes) instead.' +
            _escalation_allowlist_hint(extra))


def check_request_pod_config_no_escalation(context: Optional[str]) -> None:
    """Submit-time counterpart of the client-config pod_config check.

    For managed jobs and services, the requester's config travels with the
    request and is read as the controller's server config, so the launch-time
    diff in ``resolve_effective_pod_config`` cannot tell the layers apart
    there. This runs on the main API server, where they are still distinct
    (GHSA-4p22). It also checks the references an admin restricts.
    """
    effective = skypilot_config.get_effective_region_config(
        cloud='kubernetes',
        region=context,
        keys=('pod_config',),
        default_value={})
    server = skypilot_config.get_server_region_config(
        cloud='kubernetes', keys=('pod_config',), region=context) or {}
    check_client_pod_config_no_escalation(
        effective, server, get_task_escalation_allowlist('kubernetes', context))
    check_client_pod_config_references(effective, server, 'kubernetes', context)


@dataclasses.dataclass(frozen=True)
class TaskReferenceRestriction:
    """The existing objects a task's pod_config may reference.

    Set by an admin through ``kubernetes.restrict_task_references``. Each field
    holds the allowed names (a trailing ``*`` matches a prefix), or ``None``
    when that kind is not restricted.
    """
    secrets: Optional[Tuple[str, ...]] = None
    config_maps: Optional[Tuple[str, ...]] = None
    persistent_volume_claims: Optional[Tuple[str, ...]] = None

    @classmethod
    def from_config(cls, raw: Any) -> 'TaskReferenceRestriction':
        """Parses the ``kubernetes.restrict_task_references`` config value."""
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError(f'Invalid restrict_task_references value: {raw!r}')
        kinds = [field.name for field in dataclasses.fields(cls)]
        return cls(**{
            kind: tuple(raw[kind])
            for kind in kinds
            if raw.get(kind) is not None
        })

    @property
    def active(self) -> bool:
        return self != TaskReferenceRestriction()

    def allows(self, kind: str, name: Any) -> bool:
        allowed = getattr(self, kind)
        if allowed is None:
            return True
        # A reference without a name may complete one from another config
        # layer, e.g. pick another key of an admin's Secret.
        if not isinstance(name, str) or not name:
            return False
        return any(
            name.startswith(entry[:-1]) if entry.endswith('*') else name ==
            entry for entry in allowed)

    def describe(self) -> str:
        kinds = []
        for field in dataclasses.fields(self):
            allowed = getattr(self, field.name)
            if allowed is not None:
                kinds.append(f'{field.name}: {", ".join(allowed) or "none"}')
        return '; '.join(kinds)


def get_task_reference_restriction(
        cloud_str: str, context: Optional[str]) -> TaskReferenceRestriction:
    """The admin's restriction on the objects a task's pod_config references.

    Read like :func:`get_task_escalation_allowlist`: from the API server's own
    current config, for Kubernetes only, with a context's names appended to the
    global ones.
    """
    if cloud_str != 'kubernetes':
        return TaskReferenceRestriction()
    raw = skypilot_config.get_current_server_region_config(
        cloud=cloud_str, keys=('restrict_task_references',), region=context)
    return TaskReferenceRestriction.from_config(raw)


# Volume sources that cannot reference a Secret, ConfigMap or PVC.
_VOLUME_SOURCES_WITHOUT_REFERENCES = frozenset({
    'awsElasticBlockStore',
    'azureDisk',
    'downwardAPI',
    'emptyDir',
    'fc',
    'gcePersistentDisk',
    'gitRepo',
    'glusterfs',
    'hostPath',
    'image',
    'nfs',
    'photonPersistentDisk',
    'portworxVolume',
    'quobyte',
    'flocker',
    'vsphereVolume',
})
# Volume sources that name a Secret in this field: a dict with a `name`, or the
# name itself.
_VOLUME_SOURCE_SECRET_FIELDS = {
    'azureFile': 'secretName',
    'cephfs': 'secretRef',
    'cinder': 'secretRef',
    'csi': 'nodePublishSecretRef',
    'flexVolume': 'secretRef',
    'iscsi': 'secretRef',
    'rbd': 'secretRef',
    'scaleIO': 'secretRef',
    'storageos': 'secretRef',
}
_PROJECTED_SOURCES_WITHOUT_REFERENCES = frozenset({
    'clusterTrustBundle',
    'downwardAPI',
    'podCertificate',
    'serviceAccountToken',
})


def _as_dict(value: Any) -> Dict[Any, Any]:
    # A malformed value is reported by check_pod_config().
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _normalized(value: Any) -> Any:
    """``value`` with sorted keys and no repeated list items, at every level."""
    if isinstance(value, dict):
        return {k: _normalized(value[k]) for k in sorted(value, key=repr)}
    if not isinstance(value, list):
        return value
    items: List[Any] = []
    for item in map(_normalized, value):
        if item not in items:
            items.append(item)
    return items


def _volume_references(
        volume: Dict[str, Any]) -> Iterator[Tuple[Optional[str], Any, str]]:
    """Yields (kind, name, description) for each object a volume references.

    The kind is None for a source this function does not know: it may reference
    anything.
    """
    for source, value in volume.items():
        if (source == 'name' or value is None or
                source in _VOLUME_SOURCES_WITHOUT_REFERENCES):
            continue
        body = _as_dict(value)
        # The description has the whole reference, so that a change to an
        # admin's own reference (e.g. another key) counts as a new one.
        described = f'{source}={value!r}'
        if source == 'secret':
            yield 'secrets', body.get('secretName'), described
        elif source == 'configMap':
            yield 'config_maps', body.get('name'), described
        elif source == 'persistentVolumeClaim':
            yield 'persistent_volume_claims', body.get('claimName'), described
        elif source == 'projected':
            for projection in _as_list(body.get('sources')):
                if not isinstance(projection, dict):
                    continue
                for key, item in projection.items():
                    if key in _PROJECTED_SOURCES_WITHOUT_REFERENCES:
                        continue
                    kind = {
                        'secret': 'secrets',
                        'configMap': 'config_maps'
                    }.get(key)
                    name = _as_dict(item).get('name')
                    yield kind, name, f'projected.{key}={item!r}'
        elif source == 'ephemeral':
            template = _as_dict(body.get('volumeClaimTemplate'))
            claim = _as_dict(template.get('spec'))
            for key in ('volumeName', 'selector'):
                if claim.get(key):
                    # Binds to an existing volume, whose claim is not known.
                    yield ('persistent_volume_claims', None,
                           f'ephemeral.{key}={claim[key]!r}')
            for key in ('dataSource', 'dataSourceRef'):
                origin = claim.get(key)
                if not origin:
                    continue
                # A new volume filled from another one exposes that one's
                # data. Only a PVC of the same namespace can be allowed by name.
                origin_dict = _as_dict(origin)
                is_own_pvc = (origin_dict.get('kind') == 'PersistentVolumeClaim'
                              and not origin_dict.get('namespace'))
                name = origin_dict.get('name') if is_own_pvc else None
                yield ('persistent_volume_claims', name,
                       f'ephemeral.{key}={origin!r}')
        elif source in _VOLUME_SOURCE_SECRET_FIELDS:
            ref = body.get(_VOLUME_SOURCE_SECRET_FIELDS[source])
            if ref is not None:
                name = ref.get('name') if isinstance(ref, dict) else ref
                yield 'secrets', name, described
            # Some CSI drivers take the Secret as attributes. One in another
            # namespace, or behind a SecretProviderClass, has no name that an
            # admin could have allowed.
            for key, attribute in _as_dict(
                    body.get('volumeAttributes')).items():
                attribute_name = str(key).lower()
                if attribute_name.endswith('secretname'):
                    yield 'secrets', attribute, described
                elif attribute_name.endswith(
                    ('secretnamespace', 'secretproviderclass')):
                    yield 'secrets', None, described
        else:
            yield None, None, described


def _container_references(
        container: Dict[str, Any]) -> Iterator[Tuple[str, Any, str]]:
    """Yields (kind, name, description) for each object a container's
    environment references."""
    for env in _as_list(container.get('env')):
        if not isinstance(env, dict):
            continue
        value_from = _as_dict(env.get('valueFrom'))
        for key, kind in (('secretKeyRef', 'secrets'), ('configMapKeyRef',
                                                        'config_maps')):
            ref = value_from.get(key)
            if ref is not None:
                name = _as_dict(ref).get('name')
                yield kind, name, f'env[{env.get("name")}].{key}={ref!r}'
    for env_from in _as_list(container.get('envFrom')):
        if not isinstance(env_from, dict):
            continue
        for key, kind in (('secretRef', 'secrets'), ('configMapRef',
                                                     'config_maps')):
            ref = env_from.get(key)
            if ref is not None:
                name = _as_dict(ref).get('name')
                yield kind, name, f'envFrom.{key}={ref!r}'


def task_pod_config_reference_violations(
        pod_config: Dict[str, Any],
        restriction: TaskReferenceRestriction) -> List[str]:
    """The references in a ``pod_config``'s spec that an admin did not allow.

    ``imagePullSecrets`` is not included: only the kubelet reads those Secrets,
    not the pod.
    """
    if not restriction.active:
        return []
    spec = (pod_config or {}).get('spec') or {}
    if not isinstance(spec, dict):
        return []
    # Merging a config over itself, as a launch from a consolidated controller
    # does, repeats the items of plain lists. That is not a new reference.
    spec = _normalized(spec)
    violations = []
    for volume in _as_list(spec.get('volumes')):
        if not isinstance(volume, dict):
            continue
        for kind, name, described in _volume_references(volume):
            if kind is None or not restriction.allows(kind, name):
                violations.append(f'pod_config.spec.volumes'
                                  f'[{volume.get("name")}].{described}')
    for containers in ('containers', 'initContainers', 'ephemeralContainers'):
        for container in _as_list(spec.get(containers)):
            if not isinstance(container, dict):
                continue
            for kind, name, described in _container_references(container):
                if not restriction.allows(kind, name):
                    violations.append(f'pod_config.spec.{containers}'
                                      f'[{container.get("name")}].{described}')
    return violations


def _raise_for_references(source: str, violations: List[str],
                          restriction: TaskReferenceRestriction,
                          context: Optional[str]) -> None:
    where = f' on context {context!r}' if context is not None else ''
    # Not InvalidSkyPilotConfigError: a launch fails over from this one to a
    # context that allows the references.
    raise exceptions.InvalidCloudConfigs(
        f'{source} references objects that are not allowed{where}: '
        f'{", ".join(violations)}. Allowed names: {restriction.describe()}. '
        'Remove the references, or ask an admin to add the names to '
        '`kubernetes.restrict_task_references` in the API server\'s config.')


def _added_reference_violations(
        before: Dict[str, Any], after: Dict[str, Any],
        restriction: TaskReferenceRestriction) -> List[str]:
    existing = set(task_pod_config_reference_violations(before, restriction))
    return [
        violation for violation in task_pod_config_reference_violations(
            after, restriction) if violation not in existing
    ]


def check_task_pod_config_references(task_pod_config: Dict[str, Any],
                                     base_pod_config: Dict[str,
                                                           Any], cloud_str: str,
                                     context: Optional[str]) -> None:
    """Rejects references that a task's pod_config adds to the
    ``base_pod_config`` it is merged into, and that an admin did not allow.

    The merged result is checked, since a task can change an admin's volume and
    keep its Secret, e.g. point an azureFile volume at another share.

    Raises:
        exceptions.InvalidCloudConfigs: if there is one.
    """
    restriction = get_task_reference_restriction(cloud_str, context)
    if not restriction.active or not task_pod_config:
        return
    merged = copy.deepcopy(base_pod_config)
    config_utils.merge_k8s_configs(merged, task_pod_config)
    added = _added_reference_violations(base_pod_config, merged, restriction)
    if added:
        _raise_for_references('The task config.kubernetes.pod_config', added,
                              restriction, context)


def check_client_pod_config_references(effective_pod_config: Dict[str, Any],
                                       server_pod_config: Dict[str, Any],
                                       cloud_str: str,
                                       context: Optional[str]) -> None:
    """Rejects references that a requester's config added to the server's own
    pod_config and that an admin did not allow.

    See ``check_client_pod_config_no_escalation`` for the two layers.

    Raises:
        exceptions.InvalidCloudConfigs: if there is one.
    """
    restriction = get_task_reference_restriction(cloud_str, context)
    added = _added_reference_violations(server_pod_config, effective_pod_config,
                                        restriction)
    if added:
        _raise_for_references('Your SkyPilot config\'s kubernetes.pod_config',
                              added, restriction, context)


def check_rendered_pod_identity(node_config: Dict[str, Any],
                                expected_service_account_name: Optional[str],
                                expected_automount: bool) -> None:
    """Rejects a rendered pod whose service identity SkyPilot did not choose.

    The identity fields (``serviceAccountName`` / ``serviceAccount`` /
    ``automountServiceAccountToken``) decide which Kubernetes RBAC a cluster
    pod runs under; ``remote_identity: NONE`` turns them off so the pod gets no
    API token. The template sets them only from its own variables, so a
    rendered value that differs was injected through an untrusted string (e.g.
    ``image_id``, a queue name, a volume path) that broke out of its YAML
    scalar and dedented sibling keys into the pod spec -- the template-render
    counterpart of the pod_config escalation guarded by
    :func:`check_task_pod_config_no_escalation`, which never sees this path.
    Run this on the freshly rendered pod, before any pod_config merge, so an
    admin's legitimate serviceAccountName override is not mistaken for one.

    Raises:
        exceptions.InvalidSkyPilotConfigError: if an identity field was
            overridden in the rendered pod.
    """
    spec = (node_config or {}).get('spec') or {}
    if not isinstance(spec, dict):
        return
    mismatches = []
    actual_sa = spec.get('serviceAccountName')
    if actual_sa != expected_service_account_name:
        mismatches.append(f'serviceAccountName={actual_sa!r} (expected '
                          f'{expected_service_account_name!r})')
    # The template never emits the serviceAccount alias; its presence is an
    # injected key.
    if 'serviceAccount' in spec:
        mismatches.append(f'serviceAccount={spec["serviceAccount"]!r}')
    actual_automount = spec.get('automountServiceAccountToken')
    if actual_automount != expected_automount:
        mismatches.append(
            f'automountServiceAccountToken={actual_automount!r} (expected '
            f'{expected_automount!r})')
    # hostPID / hostIPC share the host's process / IPC namespace. The template
    # never emits them (unlike hostNetwork, privileged or hostPath, which it
    # does emit under their own guards and so cannot be checked here), so their
    # presence is an injected key. This is a backstop for the host-breakout
    # class should a future user-controlled value reach the pod spec unescaped;
    # the escaping (L1) is the primary guard.
    for host_namespace in ('hostPID', 'hostIPC'):
        if spec.get(host_namespace) is True:
            mismatches.append(f'{host_namespace}=True')
    if mismatches:
        raise exceptions.InvalidSkyPilotConfigError(
            'The rendered Kubernetes pod carries a privileged field SkyPilot '
            'did not set: ' + ', '.join(mismatches) + '. This usually means an '
            'untrusted value (e.g. image_id, a queue name, or a volume path) '
            'contains a character that broke out of its YAML field. Remove the '
            'offending character from the task.')


def resolve_effective_pod_config(
    cluster_config_overrides: Dict[str, Any],
    cloud: Optional[clouds.Cloud] = None,
    context: Optional[str] = None,
    check_references: bool = True,
) -> Dict[str, Any]:
    """Resolves the effective ``kubernetes.pod_config`` (global + overrides).

    This is the same pod_config that combine_pod_config_fields() folds into
    the rendered cluster YAML. make_deploy_resources_variables() needs it
    before the template is rendered (to detect ``hostNetwork``), so both
    resolve it here to stay in agreement on the SSH cloud/context handling.

    ``check_references=False`` skips ``kubernetes.restrict_task_references``,
    for callers that create no pod from the result.
    """
    # We don't use override_configs in `get_effective_region_config`, as
    # merging the pod config requires special handling.
    cloud_str = 'ssh' if isinstance(cloud, clouds.SSH) else 'kubernetes'
    context_str = context
    if isinstance(cloud, clouds.SSH) and context is not None:
        assert context.startswith('ssh-'), 'SSH context must start with "ssh-"'
        context_str = context[len('ssh-'):]
    kubernetes_config = skypilot_config.get_effective_region_config(
        cloud=cloud_str,
        region=context_str,
        keys=('pod_config',),
        default_value={})
    # The loaded config on the API server already carries the requester's
    # client config (override_skypilot_config in the request executor), and
    # pod_config is not among the skipped client-override keys -- so
    # kubernetes_config is not fully trusted either. Diff it against the
    # server's own pod_config and reject escalation fields the requester
    # introduced or changed (GHSA-4p22). Off-server the two reads come from
    # the same config, so this is a no-op for local use. The admin's
    # escalation allowlist is read from the server's own config too, so a
    # task or client config can never widen it.
    server_pod_config = skypilot_config.get_server_region_config(
        cloud=cloud_str, keys=('pod_config',), region=context_str) or {}
    allowlist = get_task_escalation_allowlist(cloud_str, context_str)
    check_client_pod_config_no_escalation(kubernetes_config, server_pod_config,
                                          allowlist)
    if check_references:
        check_client_pod_config_references(kubernetes_config, server_pod_config,
                                           cloud_str, context_str)
    override_pod_config = config_utils.get_cloud_config_value_from_dict(
        dict_config=cluster_config_overrides,
        cloud=cloud_str,
        region=context_str,
        keys=('pod_config',),
        default_value={})
    # The task override is untrusted: reject privilege-escalating fields
    # before folding it into the pod the API server creates with its own
    # credentials (GHSA-4p22).
    check_task_pod_config_no_escalation(override_pod_config, allowlist)
    if check_references:
        check_task_pod_config_references(override_pod_config, kubernetes_config,
                                         cloud_str, context_str)
    config_utils.merge_k8s_configs(kubernetes_config, override_pod_config)
    return kubernetes_config


def pod_spec_identity_conflicts(spec: Dict[str, Any]) -> List[str]:
    """The settings in a ``pod_config`` spec that hand the pod an API identity.

    ``remote_identity: NONE`` refuses any of them, so callers that decide
    whether NONE can apply share this one list.
    """
    return (_pod_spec_identity_key_conflicts(spec) +
            _projected_token_volume_conflicts(spec))


def combine_pod_fields(cluster_yaml_obj: Dict[str, Any],
                       pod_fields: Dict[str, Any]) -> Dict[str, Any]:
    """Adds the pod fields from get_pod_fields() to the rendered pod.

    Obeys the same add or update semantics as combine_pod_config_fields().
    """
    merged_cluster_yaml_obj = copy.deepcopy(cluster_yaml_obj)
    config_utils.merge_k8s_configs(
        merged_cluster_yaml_obj['available_node_types']['ray_head_default']
        ['node_config'], copy.deepcopy(pod_fields))
    return merged_cluster_yaml_obj


# Hooks that edit a rendered cluster config after combine_pod_config_fields()
# has merged the user's pod_config into it. Each is called with the merged
# cluster config, the task's cluster_config_overrides and the context, and
# edits the node configs in place. Empty by default -- nothing in core
# registers one.
PodConfigHook = Callable[[Dict[str, Any], Dict[str, Any], Optional[str]], None]
_POD_CONFIG_HOOKS: List[PodConfigHook] = []


def register_pod_config_hook(hook: PodConfigHook) -> None:
    """Register a hook that edits every rendered Kubernetes cluster config.

    Hooks run in registration order, last in combine_pod_config_fields(). A
    hook must be idempotent: on relaunch, the stored config of an existing
    cluster is combined again and compared with the stored one.

    Idempotent, so a module that registers on import keeps one registration
    across the several process contexts that may import it.
    """
    if hook not in _POD_CONFIG_HOOKS:
        _POD_CONFIG_HOOKS.append(hook)


def _spec_volume_mounts(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    mounts: List[Dict[str, Any]] = []
    for key in ('containers', 'initContainers'):
        for container in spec.get(key) or []:
            if isinstance(container, dict):
                mounts.extend(m for m in container.get('volumeMounts') or []
                              if isinstance(m, dict))
    return mounts


def cross_layer_read_write_mount_violations(
        server_pod_config: Dict[str, Any], untrusted_pod_config: Dict[str, Any],
        allowed: TaskEscalationAllowlist) -> List[str]:
    """Read-write mounts of read-only-prefix volumes across untrusted layers.

    The per-layer check sees a volume and its mount only when one layer has
    both. A requester can split them: the hostPath volume in its client
    config, a mount of it without ``readOnly`` in the task. This checks the
    MERGED untrusted pod_config (server + client config + task override):
    a hostPath volume under a read-only allowlist prefix that the server does
    not define with that same hostPath, mounted by a mount the server does
    not define verbatim, must be mounted ``readOnly: true``. Mounts the
    server defines verbatim are the admin's (e.g. a subPath patch relying on
    the template's readOnly) and are left to the rendered check.
    """
    if not allowed.host_path_prefixes:
        return []
    server_spec = (server_pod_config or {}).get('spec') or {}
    spec = (untrusted_pod_config or {}).get('spec') or {}
    if not isinstance(spec, dict):
        return []
    if not isinstance(server_spec, dict):
        server_spec = {}
    server_host_paths = {
        v.get('name'): v.get('hostPath')
        for v in server_spec.get('volumes') or []
        if isinstance(v, dict)
    }
    read_only_names = set()
    for volume in spec.get('volumes') or []:
        if not (isinstance(volume, dict) and volume.get('hostPath')):
            continue
        name = volume.get('name')
        if (name in server_host_paths and
                server_host_paths[name] == volume.get('hostPath')):
            continue
        host_path = volume.get('hostPath')
        path = host_path.get('path') if isinstance(host_path, dict) else None
        if _host_path_access(path, allowed.host_path_prefixes,
                             allowed.writable_host_path_prefixes) == 'ro':
            read_only_names.add(name)
    if not read_only_names:
        return []
    server_mounts = _spec_volume_mounts(server_spec)
    violations = []
    for mount in _spec_volume_mounts(spec):
        if mount.get('name') not in read_only_names or mount in server_mounts:
            continue
        if mount.get('readOnly') is not True:
            violations.append(f'pod_config.spec.volumes[{mount.get("name")}]'
                              '.hostPath (read-write mount of a read-only '
                              'prefix)')
    return sorted(set(violations))


def check_task_pod_config_no_cross_layer_rw_mounts(
        cluster_config_overrides: Dict[str, Any],
        contexts: List[Optional[str]]) -> None:
    """Submit-time check of the client config and the task override together.

    For managed jobs and services, the controller reads the submit-time
    config snapshot as its server config, so it cannot tell a client-config
    volume from an admin's. This runs on the main API server, where the
    layers are still distinct, for every context the task may land on.

    Raises:
        exceptions.InvalidSkyPilotConfigError: on a violation.
    """
    for context in contexts:
        allowed = get_task_escalation_allowlist('kubernetes', context)
        if not allowed.host_path_prefixes:
            continue
        merged = copy.deepcopy(
            skypilot_config.get_effective_region_config(cloud='kubernetes',
                                                        region=context,
                                                        keys=('pod_config',),
                                                        default_value={}) or {})
        override = config_utils.get_cloud_config_value_from_dict(
            dict_config=cluster_config_overrides or {},
            cloud='kubernetes',
            region=context,
            keys=('pod_config',),
            default_value={}) or {}
        config_utils.merge_k8s_configs(merged, copy.deepcopy(override))
        server = skypilot_config.get_server_region_config(
            cloud='kubernetes', keys=('pod_config',), region=context) or {}
        violations = cross_layer_read_write_mount_violations(
            server, merged, allowed)
        if violations:
            raise exceptions.InvalidSkyPilotConfigError(
                'The task config and your SkyPilot config together mount a '
                'hostPath volume under a read-only allowlist prefix '
                'read-write: ' + ', '.join(violations) + '. Set '
                '`readOnly: true` on the mount; read-write mounts need the '
                'prefix in '
                '`kubernetes.allow_task_escalations.writable_host_path_prefixes`.'
            )


def _refuse_rendered_rw_mounts(rendered_node_config: Dict[str, Any],
                               combined_pod_config: Dict[str, Any],
                               context: Optional[str]) -> None:
    """Raises if a read-only-prefix volume renders with a read-write mount.

    A hostPath volume under a ``host_path_prefixes`` prefix that an
    untrusted layer (task override or client config) introduced must be
    mounted ``readOnly`` in the final, rendered pod: a read-write mount
    would let a task plant a symlink under the prefix for the next task.
    Only the rendered pod can decide this -- a patch mount that omits
    ``readOnly`` inherits it from the rendered template, and a mount from a
    layer the patch alone cannot see pairs with the volume only after the
    merge -- so this runs in ``combine_pod_config_fields``, after every
    layer has merged. Volumes the server's own config defines are the
    admin's and are not checked.

    Raises:
        exceptions.InvalidSkyPilotConfigError: if such a volume is mounted
            read-write in the rendered pod.
    """
    allowlist = get_task_escalation_allowlist('kubernetes', context)
    if not allowlist.host_path_prefixes:
        return
    # The server's CURRENT pod_config: on a consolidated controller the loaded
    # config is the job's submit-time snapshot, which already carries the
    # requester's client config, so a client volume would pass as the admin's.
    # (A dedicated controller only has that snapshot; the submit-time
    # check_task_pod_config_no_cross_layer_rw_mounts covers it.)
    server_pod_config = skypilot_config.get_current_server_region_config(
        cloud='kubernetes', keys=('pod_config',), region=context) or {}
    server_spec = (server_pod_config or {}).get('spec') or {}
    # A volume is the admin's only if the server's pod_config defines it
    # with this very hostPath: a task can reuse the NAME of an admin volume
    # (whose mount is read-write) and repoint it at a read-only prefix.
    server_host_paths = {
        volume.get('name'): volume.get('hostPath')
        for volume in (server_spec.get('volumes') or [] if isinstance(
            server_spec, dict) else [])
        if isinstance(volume, dict)
    }
    combined_spec = (combined_pod_config or {}).get('spec') or {}
    if not isinstance(combined_spec, dict):
        return
    read_only_names = set()
    for volume in combined_spec.get('volumes') or []:
        if not (isinstance(volume, dict) and volume.get('hostPath')):
            continue
        name = volume.get('name')
        if not isinstance(name, str):
            continue
        if (name in server_host_paths and
                server_host_paths[name] == volume.get('hostPath')):
            continue
        host_path = volume.get('hostPath')
        path = host_path.get('path') if isinstance(host_path, dict) else None
        if _host_path_access(path, allowlist.host_path_prefixes,
                             allowlist.writable_host_path_prefixes) == 'ro':
            read_only_names.add(name)
    if not read_only_names:
        return
    rendered_spec = (rendered_node_config or {}).get('spec') or {}
    if not isinstance(rendered_spec, dict):
        return
    for containers in (rendered_spec.get('containers'),
                       rendered_spec.get('initContainers'),
                       rendered_spec.get('ephemeralContainers')):
        for ctr in containers or []:
            if not isinstance(ctr, dict):
                continue
            for mount in ctr.get('volumeMounts') or []:
                if (isinstance(mount, dict) and
                        mount.get('name') in read_only_names and
                        mount.get('readOnly') is not True):
                    raise exceptions.InvalidSkyPilotConfigError(
                        'The task config.kubernetes.pod_config introduces '
                        f'the hostPath volume {mount.get("name")!r} under a '
                        'read-only allowlist prefix, and the rendered pod '
                        'mounts it read-write. Read-write mounts need the '
                        'prefix in `kubernetes.allow_task_escalations.'
                        'writable_host_path_prefixes`.')


def combine_pod_config_fields(
    cluster_yaml_obj: Dict[str, Any],
    cluster_config_overrides: Dict[str, Any],
    cloud: Optional[clouds.Cloud] = None,
    context: Optional[str] = None,
) -> Dict[str, Any]:
    """Adds or updates fields in the YAML with fields from the
    ~/.sky/config.yaml's kubernetes.pod_spec dict.
    This can be used to add fields to the YAML that are not supported by
    SkyPilot yet, or require simple configuration (e.g., adding an
    imagePullSecrets field).
    Note that new fields are added and existing ones are updated. Nested fields
    are not completely replaced, instead their objects are merged. Similarly,
    if a list is encountered in the config, it will be appended to the
    destination list.
    For example, if the YAML has the following:
        ```
        ...
        node_config:
            spec:
                containers:
                    - name: ray
                    image: rayproject/ray:nightly
        ```
    and the config has the following:
        ```
        kubernetes:
            pod_config:
                spec:
                    imagePullSecrets:
                        - name: my-secret
        ```
    then the resulting YAML will be:
        ```
        ...
        node_config:
            spec:
                containers:
                    - name: ray
                    image: rayproject/ray:nightly
                imagePullSecrets:
                    - name: my-secret
        ```
    Then runs the hooks registered with register_pod_config_hook() on the
    result.
    """
    merged_cluster_yaml_obj = copy.deepcopy(cluster_yaml_obj)
    kubernetes_config = resolve_effective_pod_config(cluster_config_overrides,
                                                     cloud, context)

    # Merge the kubernetes config into the YAML for both head and worker nodes.
    config_utils.merge_k8s_configs(
        merged_cluster_yaml_obj['available_node_types']['ray_head_default']
        ['node_config'], kubernetes_config)
    # Whether a mount is read-write can only be decided on the RENDERED pod:
    # merge_k8s_configs preserves fields a patch omits, so a mount that omits
    # readOnly inherits it from the rendered template (e.g. GPUDirect TCPX's
    # read-only libraries mounts). Volumes under a read-only allowlist prefix
    # that an untrusted layer introduced are re-checked here, after every
    # layer has merged.
    # Kubernetes only: SSH node pools have no opt-in, and reading the
    # Kubernetes policy for them would refuse admin-set SSH mounts.
    if not isinstance(cloud, clouds.SSH):
        _refuse_rendered_rw_mounts(
            merged_cluster_yaml_obj['available_node_types']['ray_head_default']
            ['node_config'], kubernetes_config, context)
    for hook in _POD_CONFIG_HOOKS:
        hook(merged_cluster_yaml_obj, cluster_config_overrides, context)
    return merged_cluster_yaml_obj


def combine_metadata_fields(cluster_yaml_obj: Dict[str, Any],
                            cluster_config_overrides: Dict[str, Any],
                            context: Optional[str] = None) -> Dict[str, Any]:
    """Updates the metadata for all Kubernetes objects created by SkyPilot with
    fields from the ~/.sky/config.yaml's kubernetes.custom_metadata dict.

    Obeys the same add or update semantics as combine_pod_config_fields().
    """
    merged_cluster_yaml_obj = copy.deepcopy(cluster_yaml_obj)
    context, cloud_str = get_cleaned_context_and_cloud_str(context)

    # Get custom_metadata from global config
    custom_metadata = skypilot_config.get_effective_region_config(
        cloud=cloud_str,
        region=context,
        keys=('custom_metadata',),
        default_value={})

    # Get custom_metadata from task-level config overrides
    override_custom_metadata = config_utils.get_cloud_config_value_from_dict(
        dict_config=cluster_config_overrides,
        cloud=cloud_str,
        region=context,
        keys=('custom_metadata',),
        default_value={})

    # Merge task-level overrides with global config
    config_utils.merge_k8s_configs(custom_metadata, override_custom_metadata)

    # List of objects in the cluster YAML to be updated
    combination_destinations = [
        # Service accounts
        merged_cluster_yaml_obj['provider']['autoscaler_service_account']
        ['metadata'],
        merged_cluster_yaml_obj['provider']['autoscaler_role']['metadata'],
        merged_cluster_yaml_obj['provider']['autoscaler_role_binding']
        ['metadata'],
        merged_cluster_yaml_obj['provider']['autoscaler_service_account']
        ['metadata'],
        # Pod spec
        merged_cluster_yaml_obj['available_node_types']['ray_head_default']
        ['node_config']['metadata'],
        # Services for pods
        *[
            svc['metadata']
            for svc in merged_cluster_yaml_obj['provider']['services']
        ]
    ]

    for destination in combination_destinations:
        config_utils.merge_k8s_configs(destination, custom_metadata)

    return merged_cluster_yaml_obj


def combine_pod_config_fields_and_metadata(
        cluster_yaml_obj: Dict[str, Any],
        cluster_config_overrides: Dict[str, Any],
        cloud: Optional[clouds.Cloud] = None,
        context: Optional[str] = None) -> Dict[str, Any]:
    """Combines pod config fields and metadata fields"""
    combined_yaml_obj = combine_pod_config_fields(cluster_yaml_obj,
                                                  cluster_config_overrides,
                                                  cloud, context)
    combined_yaml_obj = combine_metadata_fields(combined_yaml_obj,
                                                cluster_config_overrides,
                                                context)
    return combined_yaml_obj


def merge_custom_metadata(
        original_metadata: Dict[str, Any],
        context: Optional[str] = None,
        cluster_config_overrides: Optional[Dict[str, Any]] = None) -> None:
    """Merges original metadata with custom_metadata from config

    Merge is done in-place, so return is not required
    """
    context, cloud_str = get_cleaned_context_and_cloud_str(context)

    # Get custom_metadata from global config
    custom_metadata = skypilot_config.get_effective_region_config(
        cloud=cloud_str,
        region=context,
        keys=('custom_metadata',),
        default_value={})

    # Get custom_metadata from task-level config overrides if available
    if cluster_config_overrides is not None:
        override_custom_metadata = config_utils.get_cloud_config_value_from_dict(
            dict_config=cluster_config_overrides,
            cloud=cloud_str,
            region=context,
            keys=('custom_metadata',),
            default_value={})
        # Merge task-level overrides with global config
        config_utils.merge_k8s_configs(custom_metadata,
                                       override_custom_metadata)

    config_utils.merge_k8s_configs(original_metadata, custom_metadata)


@_retry_on_error(resource_type='runtimeclass')
def check_nvidia_runtime_class(*, context: Optional[str] = None) -> bool:
    """Checks if the 'nvidia' RuntimeClass exists in the cluster"""
    # Fetch the list of available RuntimeClasses
    runtime_classes = reads.node_api(
        context, consistency=reads.FRESH).list_runtime_class()

    # Check if 'nvidia' RuntimeClass exists
    nvidia_exists = any(
        rc.metadata.name == 'nvidia' for rc in runtime_classes.items)
    return nvidia_exists


def check_secret_exists(secret_name: str, namespace: str,
                        context: Optional[str]) -> bool:
    """Checks if a secret exists in a namespace

    Args:
        secret_name: Name of secret to check
        namespace: Namespace to check
    """

    try:
        reads.core_api(context, consistency=reads.FRESH).read_namespaced_secret(
            secret_name, namespace, _request_timeout=kubernetes.API_TIMEOUT)
    except kubernetes.api_exception() as e:
        if e.status == 404:
            return False
        raise
    else:
        return True


def create_namespace(namespace: str, context: Optional[str]) -> None:
    """Creates a namespace in the cluster.

    If the namespace already exists, logs a message and does nothing.

    Args:
        namespace: Name of the namespace to create
        context: Name of the context to use. Can be none to use default context.
    """
    kubernetes_client = kubernetes.kubernetes.client
    try:
        reads.core_api(context,
                       consistency=reads.FRESH).read_namespace(namespace)
    except kubernetes.api_exception() as e:
        if e.status != 404:
            raise
    else:
        return

    ns_metadata = dict(name=namespace, labels={'parent': 'skypilot'})
    merge_custom_metadata(ns_metadata, context)
    namespace_obj = kubernetes_client.V1Namespace(metadata=ns_metadata)
    try:
        kubernetes.core_api(context).create_namespace(namespace_obj)
    except kubernetes.api_exception() as e:
        if e.status == 409:
            logger.info(f'Namespace {namespace} already exists in the cluster.')
        else:
            raise


def get_head_pod_name(cluster_name_on_cloud: str):
    """Returns the pod name of the head pod for the given cluster name on cloud

    Args:
        cluster_name_on_cloud: Name of the cluster on cloud

    Returns:
        str: Pod name of the head pod
    """
    # We could have iterated over all pods in the namespace and checked for the
    # label, but since we know the naming convention, we can directly return the
    # head pod name.
    return f'{cluster_name_on_cloud}-head'


def get_custom_config_k8s_contexts() -> List[str]:
    """Returns the list of context names from the config"""
    contexts = skypilot_config.get_effective_region_config(
        cloud='kubernetes',
        region=None,
        keys=('context_configs',),
        default_value={})
    return [*contexts] or []


def get_context_display_names() -> Dict[str, str]:
    """Returns the configured display names, keyed by context name.

    Display names are set with `kubernetes.context_configs.<ctx>.display_name`.
    Contexts without a display name are not included.
    """
    context_configs = skypilot_config.get_nested(
        ('kubernetes', 'context_configs'), {})
    if not isinstance(context_configs, dict):
        return {}
    display_names = {}
    for context, context_config in context_configs.items():
        if not isinstance(context_config, dict):
            continue
        display_name = context_config.get('display_name')
        if isinstance(display_name, str) and display_name:
            display_names[context] = display_name
    return display_names


def get_context_display_name(context: Optional[str]) -> Optional[str]:
    """Returns the configured display name of a context, if any."""
    if context is None:
        return None
    return get_context_display_names().get(context)


def get_region_display_name(cloud: Any, region: Optional[str]) -> Optional[str]:
    """Returns the display name of a region, if it is a Kubernetes context.

    Args:
        cloud: A cloud object or cloud name. Display names only apply to
            Kubernetes; for any other cloud, None is returned.
        region: The region, which is the context name for Kubernetes.
    """
    if cloud is None or str(cloud).lower() != 'kubernetes':
        return None
    return get_context_display_name(region)


def is_region_display_name_ambiguous(cloud: Any, region: Optional[str]) -> bool:
    """Returns whether another context has the display name of this region.

    A display name shared by several contexts does not tell them apart, so
    it is shown together with the context name. All configured display names
    are compared, which only reads the config.
    """
    display_name = get_region_display_name(cloud, region)
    if display_name is None:
        return False
    return any(
        other_display_name == display_name and context != region
        for context, other_display_name in get_context_display_names().items())


def get_shadowed_display_name(
        context: str, shadowing_contexts: Iterable[str]) -> Optional[str]:
    """Returns the display name of a context if a context name shadows it.

    A context name takes precedence over a display name, so a display name
    that is also the name of another context selects that context instead,
    e.g. in `--infra k8s/<name>`.

    Args:
        context: The context whose display name is checked.
        shadowing_contexts: The context names the display name is compared
            with. A result tells that one of them exists, so pass only the
            contexts that whoever gets the result may see.
    """
    display_name = get_context_display_name(context)
    if (display_name is None or display_name == context or
            display_name not in shadowing_contexts):
        return None
    return display_name


def format_context_with_display_name(context: str) -> str:
    """Formats a context for people: `<display name> (<context>)`."""
    display_name = get_context_display_name(context)
    if display_name is None:
        return context
    return f'{display_name} ({context})'


class AmbiguousContextDisplayNameError(ValueError):
    """A display name that several candidate contexts have."""


def resolve_context_name(
    name: str, all_contexts: Iterable[str],
    candidate_contexts: Union[Iterable[str], Callable[[], Iterable[str]]]
) -> Optional[str]:
    """Resolves a context name or a display name to a context name.

    This is the only place a display name is matched: callers differ in the
    contexts they pass and in how they report a name that does not resolve.

    A context name always takes precedence over a display name, including
    the name of a context that is not a candidate: it is returned as is, for
    the caller to allow or reject, and never resolved to another context that
    has it as its display name.

    Args:
        name: A context name or a display name.
        all_contexts: All context names that exist.
        candidate_contexts: The contexts whose display names can be used,
            i.e. the ones the caller may use or read. Only these are named
            in the error. A callable is called only if `name` is not a
            context name, for candidates that are costly to list.

    Returns:
        The context name, or None if `name` is neither a context name nor
        the display name of a candidate context.

    Raises:
        AmbiguousContextDisplayNameError: if `name` is the display name of
            several candidates. It is a ValueError, and the only error.
    """
    if name in all_contexts:
        return name
    if callable(candidate_contexts):
        candidate_contexts = candidate_contexts()
    display_names = get_context_display_names()
    matches = sorted(context for context in candidate_contexts
                     if display_names.get(context) == name)
    if len(matches) > 1:
        raise AmbiguousContextDisplayNameError(
            f'Display name {name!r} is used by multiple contexts: '
            f'{", ".join(matches)}. Specify the context name instead, '
            f'e.g. --infra k8s/{matches[0]}')
    if matches:
        return matches[0]
    return None


# Mapping of known spot label keys and values for different cluster types
# Add new cluster types here if they support spot instances along with the
# corresponding spot label key and value.
SPOT_LABEL_MAP = {
    kubernetes_enums.KubernetesAutoscalerType.GKE.value:
        ('cloud.google.com/gke-spot', 'true'),
    # Karpenter satisfies a pod's capacity-type node requirement by choosing the
    # capacity type, so a `karpenter.sh/capacity-type: spot` node selector routes
    # the pod to a spot NodePool.
    kubernetes_enums.KubernetesAutoscalerType.KARPENTER.value:
        ('karpenter.sh/capacity-type', 'spot'),
}


def get_autoscaler_type(
    context: Optional[str] = None
) -> Optional[kubernetes_enums.KubernetesAutoscalerType]:
    """Returns the autoscaler type by reading from config"""
    is_ssh_node_pool = context.startswith('ssh-') if context else False
    autoscaler_type = skypilot_config.get_effective_region_config(
        cloud='ssh' if is_ssh_node_pool else 'kubernetes',
        region=context,
        keys=('autoscaler',),
        default_value=None)
    if autoscaler_type is not None:
        autoscaler_type = kubernetes_enums.KubernetesAutoscalerType(
            autoscaler_type)
    return autoscaler_type


def get_spot_label(
        context: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Get the spot label key and value for using spot instances, if supported.

    Checks if the underlying cluster supports spot instances by checking nodes
    for known spot label keys and values. If found, returns the spot label key
    and value. If not, checks if autoscaler is configured and returns
    appropriate labels. If neither are found, returns None.

    Returns:
        Tuple[str, str]: Tuple containing the spot label key and value. Returns
            None if spot instances are not supported.
    """
    # Check if the cluster supports spot instances by checking nodes for known
    # spot label keys and values
    for node in get_kubernetes_nodes(context=context, consistency=reads.CACHED):
        for _, (key, value) in SPOT_LABEL_MAP.items():
            if key in node.metadata.labels and node.metadata.labels[
                    key] == value:
                return key, value

    # Check if autoscaler is configured. Allow spot instances if the autoscaler
    # type is known to support them (i.e. has an entry in SPOT_LABEL_MAP).
    autoscaler_type = get_autoscaler_type(context=context)
    if (autoscaler_type is not None and
            autoscaler_type.value in SPOT_LABEL_MAP):
        return SPOT_LABEL_MAP[autoscaler_type.value]

    return None, None


def dict_to_k8s_object(object_dict: Dict[str, Any], object_type: 'str') -> Any:
    """Converts a dictionary to a Kubernetes object.

    Useful for comparing two Kubernetes objects.

    Args:
        object_dict: Dictionary representing the Kubernetes object
        object_type: Type of the Kubernetes object. E.g., 'V1Pod', 'V1Service'.
    """
    # ApiClient.deserialize() takes a response; this is the step after it
    # parses the response's JSON.
    # pylint: disable-next=protected-access
    return _deserializing_api_client()._ApiClient__deserialize(
        object_dict, object_type)


@functools.lru_cache(maxsize=None)
def k8s_object_converter(object_type: str) -> Callable[[Dict[str, Any]], Any]:
    """A convert for reads that makes kubernetes client objects.

    The same function is returned for the same type, so reads that convert
    alike share their in-flight requests.

    Args:
        object_type: Kubernetes client model name, e.g. 'CoreV1Event'.

    Raises:
        ValueError: The Kubernetes client has no such model.
    """
    if not hasattr(kubernetes.kubernetes.client.models, object_type):
        raise ValueError(f'No Kubernetes client model {object_type!r}.')
    return functools.partial(dict_to_k8s_object, object_type=object_type)


def k8s_pod_from_dict(pod: Dict[str, Any]) -> Any:
    """Converts a pod in Kubernetes API JSON to a kubernetes client V1Pod."""
    return dict_to_k8s_object(pod, 'V1Pod')


def k8s_node_from_dict(node: Dict[str, Any]) -> Any:
    """Converts a node in Kubernetes API JSON to a kubernetes client V1Node."""
    return dict_to_k8s_object(node, 'V1Node')


@annotations.lru_cache(scope='global', maxsize=1)
def _deserializing_api_client() -> Any:
    # Deserializing needs no cluster configuration.
    return kubernetes.kubernetes.client.ApiClient(
        kubernetes.kubernetes.client.Configuration())


def normalize_pod_resource_quantities(pod_spec: Dict[str, Any]) -> None:
    """Normalize resource quantities in a PodSpec in place before sending.

    Kubernetes accepts numeric quantities, but the v37 Python client validates
    request bodies with Pydantic and requires strings. Keep the internal
    provisioning config numeric; normalize only the final outgoing pod spec.
    """

    def normalize_quantity_map(quantities):
        for name, value in quantities.items():
            # Do not turn invalid null/bool values into strings.
            if type(value) in (int, float):
                quantities[name] = str(value)

    def normalize_resource_field_ref(owner):
        selector = owner.get('resourceFieldRef') or {}
        divisor = selector.get('divisor')
        if type(divisor) in (int, float):
            selector['divisor'] = str(divisor)

    normalize_quantity_map(pod_spec.get('overhead') or {})
    resource_owners = [pod_spec]
    for field in ('containers', 'initContainers', 'ephemeralContainers'):
        containers = pod_spec.get(field) or []
        resource_owners.extend(containers)
        for container in containers:
            for env in container.get('env') or []:
                normalize_resource_field_ref(env.get('valueFrom') or {})
    for volume in pod_spec.get('volumes') or []:
        # Downward API resource selectors can appear in standalone volumes or
        # within projected volumes, as well as in container environment vars.
        downward_apis = [volume.get('downwardAPI') or {}]
        projected = volume.get('projected') or {}
        downward_apis.extend(
            source.get('downwardAPI') or {}
            for source in projected.get('sources') or [])
        for downward_api in downward_apis:
            for item in downward_api.get('items') or []:
                normalize_resource_field_ref(item)
        empty_dir = volume.get('emptyDir')
        if empty_dir is not None:
            size_limit = empty_dir.get('sizeLimit')
            if type(size_limit) in (int, float):
                empty_dir['sizeLimit'] = str(size_limit)
        # Generic ephemeral volumes embed a PVC whose storage quantities are
        # also validated as strings by the generated Pod/Deployment APIs.
        ephemeral = volume.get('ephemeral') or {}
        claim_template = ephemeral.get('volumeClaimTemplate') or {}
        resource_owners.append(claim_template.get('spec') or {})
    for owner in resource_owners:
        resources = owner.get('resources') or {}
        for field in ('requests', 'limits'):
            normalize_quantity_map(resources.get(field) or {})


def get_unlabeled_accelerator_nodes(context: Optional[str] = None) -> List[Any]:
    """Gets a list of unlabeled GPU nodes in the cluster.

    This function returns a list of nodes that have GPU resources but no label
    that indicates the accelerator type.

    Args:
        context: The context to check.

    Returns:
        List[Any]: List of unlabeled nodes with accelerators.
    """
    nodes = get_kubernetes_nodes(context=context, consistency=reads.CACHED)
    nodes_with_accelerator = []
    for node in nodes:
        if get_gpu_resource_key(context) in node.status.capacity:
            nodes_with_accelerator.append(node)

    label_formatter, _ = detect_gpu_label_formatter(context)
    if not label_formatter:
        return nodes_with_accelerator
    else:
        label_keys = label_formatter.get_label_keys()

    unlabeled_nodes = []
    for node in nodes_with_accelerator:
        labeled = False
        for label_key in label_keys:
            if label_key in node.metadata.labels:
                labeled = True
                break
        if not labeled:
            unlabeled_nodes.append(node)

    return unlabeled_nodes


def get_handled_taint_keys(context: Optional[str] = None) -> List[str]:
    """Get the taint keys that will be handled automatically by SkyPilot.

    Includes the context's custom GPU resource key (see
    get_custom_gpu_resource_key), which its pods tolerate.
    """
    keys = [
        TPU_RESOURCE_KEY, NEURON_RESOURCE_KEY,
        *SUPPORTED_GPU_RESOURCE_KEYS.values()
    ]
    custom_key = get_custom_gpu_resource_key(context)
    if custom_key:
        keys.append(custom_key)
    return keys


# Taint key prefixes that indicate node roles rather than problems.
# These are excluded when determining if a node has problematic taints.
_ROLE_TAINT_KEY_PREFIXES = [
    'node-role.kubernetes.io/master',
    'node-role.kubernetes.io/control-plane',
]


def get_kubernetes_node_info(
        context: Optional[str] = None) -> models.KubernetesNodesInfo:
    """Gets the resource information for all the nodes in the cluster.

    Results are also recorded as fleet GPU capacity for the usage heartbeat
    (see usage_lib.record_node_info), so that daemon can reuse inventory any
    caller already fetched instead of querying again. Recording is one
    indexed DB read when a fresh row exists, one write when it does not, and
    never affects what this function returns.
    """
    nodes_info = _get_kubernetes_node_info(context)
    display_name = get_context_display_name(context)
    if display_name is not None:
        # Copy instead of mutating: the result may be shared with a provider.
        nodes_info = dataclasses.replace(nodes_info, display_name=display_name)
    try:
        # usage_lib's capacity collector calls this module; defer the import
        # until both modules have finished initializing.
        # pylint: disable=import-outside-toplevel
        from sky.usage import usage_lib
        resolved_context = (context if context is not None else
                            get_current_kube_config_context_name())
        usage_lib.record_node_info(resolved_context, nodes_info)
    except Exception as e:  # pylint: disable=broad-except
        # Telemetry bookkeeping must never break a node info query.
        logger.debug(f'Failed to record node info for telemetry: {e}')
    return nodes_info


def _get_kubernetes_node_info(
        context: Optional[str] = None) -> models.KubernetesNodesInfo:
    """Gets the resource information for all the nodes in the cluster.

    This function returns a model with node info map as a nested field. This
    allows future extensions while keeping the client-server compatibility,
    e.g. when adding a new field to the model, the legacy clients will not be
    affected and new clients can opt-in new behavior if the new field is
    presented.

    Currently only GPU resources are supported. The function returns the total
    number of GPUs available on the node and the number of free GPUs on the
    node.

    `total` reports the node's physical accelerator count
    (`status.capacity`, which keeps devices the device plugin has marked
    unhealthy) with `accelerator_allocatable` (`status.allocatable`, what
    the scheduler may actually place on) alongside. The two only diverge
    when the device plugin has withdrawn devices — e.g. after an XID error
    or a lost kubelet registration — and `accelerator_count -
    accelerator_allocatable` is exactly the withdrawn count. Deriving the
    total from allocatable instead would shrink a node's reported size in
    lockstep with such failures, making them invisible.

    If the user does not have sufficient permissions to list pods in all
    namespaces, the function will return free GPUs as -1.

    Returns:
        KubernetesNodesInfo: A model that contains the node info map and other
            information.
    """
    # Try the external node info source first, if one is registered.
    if plugin_extensions.NodeInfoSource.is_registered():
        # Resolve context before calling the provider.
        resolved_context = (context if context is not None else
                            get_current_kube_config_context_name())
        if resolved_context is not None:
            result = plugin_extensions.NodeInfoSource.get(resolved_context)
            if result is not None:
                logger.debug(f'Got node info from external provider for '
                             f'{resolved_context}')
                # Apply allowed_nodes filtering to plugin results. The
                # plugin returns info for all nodes, but we need to
                # respect the user's allowed_nodes config. Use
                # get_kubernetes_nodes() (which is already filtered) to
                # determine the set of allowed node names.
                # TODO(cooperc): Move this filtering into the plugin's
                # NodeInfoSource so it can filter server-side and avoid
                # the extra list_node API call here.
                allowed_config = get_allowed_nodes_config(resolved_context)
                if allowed_config is not None:
                    allowed_nodes = get_kubernetes_nodes(
                        context=resolved_context, consistency=reads.CACHED)
                    allowed_names = {n.metadata.name for n in allowed_nodes}
                    result = models.KubernetesNodesInfo(
                        node_info_dict={
                            name: info
                            for name, info in result.node_info_dict.items()
                            if name in allowed_names
                        },
                        hint=result.hint,
                    )
                return result
        # Fall through to direct Kubernetes API query if provider returns None

    # Resolve `context=None` to the current kubeconfig context BEFORE
    # reading tolerations — otherwise `get_kubernetes_nodes` and
    # `get_configured_tolerations` see different contexts (the former
    # resolves None internally; the latter would skip `context_configs`
    # overrides and miss per-context tolerations the user configured for
    # the current context).
    if context is None:
        context = get_current_kube_config_context_name()
    nodes = get_kubernetes_nodes(context=context, consistency=reads.CACHED)
    configured_tolerations = get_configured_tolerations(context)

    lf, _ = detect_gpu_label_formatter(context)
    if not lf:
        label_keys = []
    else:
        label_keys = lf.get_label_keys()

    # Check if all nodes have no accelerators to avoid fetching pods.
    # Capacity is checked as well as allocatable so a node whose devices are
    # all temporarily withdrawn by the device plugin still counts as an
    # accelerator node.
    has_accelerator_nodes = False
    for node in nodes:
        if (get_node_accelerator_count(context, node.status.allocatable) > 0 or
                get_node_accelerator_count(context, node.status.capacity) > 0):
            has_accelerator_nodes = True
            break

    # Get the allocated resources (GPU, CPU, memory) by each node in a single call
    allocated_qty_by_node: Dict[str, int] = collections.defaultdict(int)
    allocated_cpu_memory_by_node: Dict[str, Tuple[float, float]] = {}
    error_on_get_allocated_resources = False
    # Get resource allocation. For GPU allocation, only call if there are GPU nodes
    # (same as master branch). For CPU/memory, we always need it for all nodes.
    if has_accelerator_nodes:
        # When there are GPU nodes, get both GPU and CPU/memory in one call
        try:
            allocated_qty_by_node, allocated_cpu_memory_by_node = get_allocated_resources_by_node(
                context=context, consistency=reads.CACHED)
        except kubernetes.api_exception() as e:
            if e.status == 403:
                error_on_get_allocated_resources = True
                pass
            else:
                raise
    else:
        # When there are no GPU nodes, we still need CPU/memory allocation
        # This is an extra API call compared to master branch
        try:
            _, allocated_cpu_memory_by_node = get_allocated_resources_by_node(
                context=context, consistency=reads.CACHED)
        except kubernetes.api_exception() as e:
            if e.status == 403:
                error_on_get_allocated_resources = True
                pass
            else:
                raise

    node_info_dict: Dict[str, models.KubernetesNodeInfo] = {}
    has_multi_host_tpu = False

    for node in nodes:
        accelerator_name = None
        # Determine the accelerator name from the node labels and pick the
        # first one found. We assume that the node has only one accelerator type
        # (e.g., either GPU or TPU).
        for label_key in label_keys:
            if lf is not None and label_key in node.metadata.labels:
                accelerator_name = lf.get_accelerator_from_label_value(
                    node.metadata.labels[label_key])
                break

        # Extract IP address from node addresses (prefer external, fallback to internal)
        node_ip = None
        if node.status.addresses:
            # First try to find external IP
            for address in node.status.addresses:
                if address.type == 'ExternalIP':
                    node_ip = address.address
                    break
            # If no external IP, try to find internal IP
            if node_ip is None:
                for address in node.status.addresses:
                    if address.type == 'InternalIP':
                        node_ip = address.address
                        break

        accelerator_allocatable = get_node_accelerator_count(
            context, node.status.allocatable)
        # The physical count: status.capacity keeps devices the device plugin
        # has marked unhealthy and withdrawn from scheduling, while
        # status.allocatable drops them. max() is defensive — capacity should
        # never be below allocatable, but a node mid-transition must not
        # report fewer total accelerators than it can schedule.
        accelerator_count = max(
            get_node_accelerator_count(context, node.status.capacity),
            accelerator_allocatable)

        # Parse CPU and memory from node capacity
        cpu_count = None
        memory_gb = None
        try:
            if 'cpu' in node.status.capacity:
                cpu_count = float(
                    parse_cpu_or_gpu_resource(node.status.capacity['cpu']))
            if 'memory' in node.status.capacity:
                memory_gb = parse_memory_resource(
                    node.status.capacity['memory'], unit='G')
        except (KeyError, ValueError) as e:
            # If parsing fails, log but continue
            logger.debug(f'Failed to parse CPU/memory for node '
                         f'{node.metadata.name}: {e}')

        # Calculate free CPU and memory
        cpu_free = None
        memory_free_gb = None
        if cpu_count is not None or memory_gb is not None:
            if not error_on_get_allocated_resources:
                allocated_cpu, allocated_memory = allocated_cpu_memory_by_node.get(
                    node.metadata.name, (0.0, 0.0))
                if cpu_count is not None:
                    cpu_free = max(0.0, cpu_count - allocated_cpu)
                if memory_gb is not None:
                    memory_free_gb = max(0.0, memory_gb - allocated_memory)
            # If we can't get allocation info, set free to None (unknown)

        # Check if node is ready
        node_is_ready = node.is_ready()
        node_taints = node.get_taints(
            exclude_cordon=True,
            exclude_not_ready=True,
            exclude_effects=['PreferNoSchedule'],
            exclude_keys=get_handled_taint_keys(context),
            exclude_key_prefixes=_ROLE_TAINT_KEY_PREFIXES,
            tolerations=configured_tolerations)
        # A node is "tainted" (un-schedulable from a taint perspective) only if
        # it has at least one taint not tolerated by the configured pod
        # tolerations. Without configured tolerations, every retained taint has
        # `tolerated=False` so this is equivalent to `len(node_taints) > 0`.
        node_is_tainted = has_untolerated_taint(node_taints)

        if accelerator_count == 0:
            node_info_dict[node.metadata.name] = models.KubernetesNodeInfo(
                name=node.metadata.name,
                accelerator_type=accelerator_name,
                total={
                    'accelerator_count': 0,
                    'accelerator_allocatable': 0
                },
                free={'accelerators_available': 0},
                ip_address=node_ip,
                cpu_count=cpu_count,
                memory_gb=memory_gb,
                cpu_free=cpu_free,
                memory_free_gb=memory_free_gb,
                is_ready=node_is_ready,
                is_cordoned=node.is_cordoned(),
                taints=node_taints,
            )
            continue

        if not node_is_ready or node.is_cordoned() or node_is_tainted:
            # If node is not ready, cordoned, or tainted, report 0 available GPUs
            accelerators_available = 0
        elif not has_accelerator_nodes or error_on_get_allocated_resources:
            accelerators_available = -1
        else:
            allocated_qty = allocated_qty_by_node[node.metadata.name]
            # Available is measured against allocatable, not capacity —
            # withdrawn devices cannot be scheduled and must not be counted
            # as free. Clamped at 0: pods admitted before a withdrawal can
            # keep more devices than remain allocatable, and a negative value
            # would collide with the -1 "no permission to list pods" sentinel.
            accelerators_available = max(
                0, accelerator_allocatable - allocated_qty)

        # A VM of a multi-host TPU slice cannot serve a request for its own
        # chips (the slice is requested whole), so it is not listed as a
        # node with requestable accelerators.
        if is_multi_host_tpu(node.metadata.labels):
            has_multi_host_tpu = True
            continue

        node_info_dict[node.metadata.name] = models.KubernetesNodeInfo(
            name=node.metadata.name,
            accelerator_type=accelerator_name,
            total={
                'accelerator_count': int(accelerator_count),
                'accelerator_allocatable': int(accelerator_allocatable)
            },
            free={'accelerators_available': int(accelerators_available)},
            ip_address=node_ip,
            cpu_count=cpu_count,
            memory_gb=memory_gb,
            cpu_free=cpu_free,
            memory_free_gb=memory_free_gb,
            is_ready=node_is_ready,
            is_cordoned=node.is_cordoned(),
            taints=node_taints,
        )
    hint = ''
    if has_multi_host_tpu:
        hint = ('(Note: VMs of multi-host TPU slices are not listed per node; '
                'request a slice by its total chips, e.g. tpu7x:8.)')

    return models.KubernetesNodesInfo(
        node_info_dict=node_info_dict,
        hint=hint,
    )


def to_label_selector(tags):
    label_selector = ''
    for k, v in tags.items():
        if label_selector != '':
            label_selector += ','
        label_selector += '{}={}'.format(k, v)
    return label_selector


def get_namespace_from_config(provider_config: Dict[str, Any]) -> str:
    context = get_context_from_config(provider_config)
    return provider_config.get('namespace',
                               get_kube_config_context_namespace(context))


@timeline.event
def filter_pods(namespace: str,
                context: Optional[str],
                tag_filters: Dict[str, str],
                status_filters: Optional[List[str]] = None) -> Dict[str, Any]:
    """Filters pods by tags and status.

    Returned dict is sorted by name, with workers sorted by their numeric suffix.
    This ensures consistent ordering for SSH configuration and other operations.
    """
    non_included_pod_statuses = POD_STATUSES.copy()

    field_selector = ''
    if status_filters is not None:
        non_included_pod_statuses -= set(status_filters)
        field_selector = ','.join(
            [f'status.phase!={status}' for status in non_included_pod_statuses])

    label_selector = to_label_selector(tag_filters)
    pod_list = reads.core_api(context,
                              consistency=reads.FRESH).list_namespaced_pod(
                                  namespace,
                                  field_selector=field_selector,
                                  label_selector=label_selector)

    # Don't return pods marked for deletion,
    # i.e. pods with non-null metadata.DeletionTimestamp.
    pods = [
        pod for pod in pod_list.items if pod.metadata.deletion_timestamp is None
    ]

    # Sort pods by name, with workers sorted by their numeric suffix.
    # This ensures consistent ordering (e.g., cluster-head, cluster-worker1,
    # cluster-worker2, cluster-worker3, ...) even when Kubernetes API
    # returns them in arbitrary order. This works even if there were
    # somehow pod names other than head/worker ones, and those end up at
    # the end of the list.
    def get_pod_sort_key(
        pod: V1Pod
    ) -> Union[Tuple[Literal[0], str], Tuple[Literal[1], int], Tuple[Literal[2],
                                                                     str]]:
        name = pod.metadata.name
        name_suffix = name.split('-')[-1]
        if name_suffix == 'head':
            return (0, name)
        elif name_suffix.startswith('worker'):
            try:
                return (1, int(name_suffix.split('worker')[-1]))
            except (ValueError, IndexError):
                return (2, name)
        else:
            return (2, name)

    sorted_pods = sorted(pods, key=get_pod_sort_key)

    return {pod.metadata.name: pod for pod in sorted_pods}


def _remove_pod_annotation(pod: Any,
                           annotation_key: str,
                           namespace: str,
                           context: Optional[str] = None) -> None:
    """Removes specified Annotations from a Kubernetes pod."""
    try:
        # Remove the specified annotation
        if pod.metadata.annotations:
            if annotation_key in pod.metadata.annotations:
                # Patch the pod with the updated metadata.
                body = {'metadata': {'annotations': {annotation_key: None}}}
                kubernetes.core_api(context).patch_namespaced_pod(
                    name=pod.metadata.name,
                    namespace=namespace,
                    body=body,
                    _request_timeout=kubernetes.API_TIMEOUT)

    except kubernetes.api_exception() as e:
        if e.status == 404:
            logger.warning(
                ANNOTATIONS_POD_NOT_FOUND_ERROR_MSG.format(
                    pod_name=pod.metadata.name,
                    namespace=namespace,
                    action='remove',
                    annotation=annotation_key))
        else:
            with ux_utils.print_exception_no_traceback():
                raise


def _add_pod_annotation(pod: Any,
                        annotation: Dict[str, str],
                        namespace: str,
                        context: Optional[str] = None) -> None:
    """Adds specified Annotations on a Kubernetes pod."""
    try:
        # Patch the pod with the updated metadata
        body = {'metadata': {'annotations': annotation}}
        kubernetes.core_api(context).patch_namespaced_pod(
            name=pod.metadata.name,
            namespace=namespace,
            body=body,
            _request_timeout=kubernetes.API_TIMEOUT)

    except kubernetes.api_exception() as e:
        if e.status == 404:
            logger.warning(
                ANNOTATIONS_POD_NOT_FOUND_ERROR_MSG.format(
                    pod_name=pod.metadata.name,
                    namespace=namespace,
                    action='add',
                    annotation=annotation))
        else:
            with ux_utils.print_exception_no_traceback():
                raise


def set_autodown_annotations(handle: 'backends.CloudVmRayResourceHandle',
                             idle_minutes_to_autostop: Optional[int],
                             down: bool = False) -> None:
    """Adds or removes Annotations of autodown on Kubernetes pods."""
    tags = {
        provision_constants.TAG_RAY_CLUSTER_NAME: handle.cluster_name_on_cloud,
    }
    ray_config = global_user_state.get_cluster_yaml_dict(handle.cluster_yaml)
    provider_config = ray_config['provider']
    namespace = get_namespace_from_config(provider_config)
    context = get_context_from_config(provider_config)
    running_pods = filter_pods(namespace, context, tags)

    for _, pod in running_pods.items():
        if down:
            idle_minutes_to_autostop_annotation = {
                IDLE_MINUTES_TO_AUTOSTOP_ANNOTATION_KEY:
                    str(idle_minutes_to_autostop)
            }
            autodown_annotation = {AUTODOWN_ANNOTATION_KEY: 'true'}
            _add_pod_annotation(pod=pod,
                                annotation=idle_minutes_to_autostop_annotation,
                                namespace=namespace,
                                context=context)
            _add_pod_annotation(pod=pod,
                                annotation=autodown_annotation,
                                namespace=namespace,
                                context=context)

        # If idle_minutes_to_autostop is negative, it indicates a request to
        # cancel autostop using the --cancel flag with the `sky autostop`
        # command.
        elif (idle_minutes_to_autostop is not None and
              idle_minutes_to_autostop < 0):
            _remove_pod_annotation(
                pod=pod,
                annotation_key=IDLE_MINUTES_TO_AUTOSTOP_ANNOTATION_KEY,
                namespace=namespace,
                context=context)
            _remove_pod_annotation(pod=pod,
                                   annotation_key=AUTODOWN_ANNOTATION_KEY,
                                   namespace=namespace,
                                   context=context)


def get_context_from_config(provider_config: Dict[str, Any]) -> Optional[str]:
    """The context recorded for this cluster at provision time.

    This is the cluster's *control* context. Prefer the explicit
    get_control_context_from_config / get_execution_context_from_config at
    new call sites, so that a reader of the code (and of a future
    multi-cluster placement change) can tell which of the two a call site
    meant; they are the same string for every cluster today.
    """
    context = provider_config.get('context')
    assert isinstance(context, str)
    if context == kubernetes.in_cluster_context_name():
        # If the context (also used as the region) is in-cluster, we need
        # to use in-cluster auth by setting the context to None.
        context = None
    return context


def get_control_context_from_config(
        provider_config: Dict[str, Any]) -> Optional[str]:
    """The context holding the objects SkyPilot created for this cluster.

    Identical to get_context_from_config; a distinct name so a call site can
    say that the submitting cluster is what it means, rather than leaving that
    to be inferred. See get_execution_context_from_config for why the two can
    differ.
    """
    return get_context_from_config(provider_config)


def get_execution_context_from_config(
        provider_config: Dict[str, Any]) -> Optional[str]:
    """The context this cluster's pods actually run on.

    SkyPilot has a single notion of "the context" for a cluster: the one
    written to `provider.context` at provision time and read back through
    get_context_from_config. That works because the cluster SkyPilot submits
    to is the cluster the pods run on.

    A multi-cluster admission layer breaks that identity: the pods can be
    admitted somewhere other than where they were submitted. The submitting
    cluster keeps the objects SkyPilot created (and the API server it talks
    to), while the pods run wherever there was room. Two questions then have
    two answers:

    - the *control* context -- where SkyPilot submitted, and so where
      everything it writes on the cluster's behalf goes;
    - the *execution* context -- where the pods run, and so what to exec
      into, and read logs and events from.

    Unless a provisioner records the placement under
    `constants.PROVIDER_EXECUTION_CONTEXT_KEY`, this falls back to the
    control context, which is the right answer whenever a cluster runs where
    it was submitted -- that is, for every cluster today.

    This resolves the context and nothing else. The namespace still comes
    from get_namespace_from_config, and any object a caller addresses by name
    is still named as the submitting cluster named it -- the head Deployment
    get_command_runners targets, for one. Whoever first resolves a real
    placement owns those too: a context alone is not enough to reach a pod in
    a cluster that holds different objects.
    """
    recorded = provider_config.get(
        kubernetes_constants.PROVIDER_EXECUTION_CONTEXT_KEY)
    if recorded is None:
        return get_control_context_from_config(provider_config)
    if recorded == kubernetes.in_cluster_context_name():
        # Mirrors get_context_from_config: the in-cluster context name is not
        # a kubeconfig entry, and passing it on would defeat in-cluster auth.
        return None
    return recorded


def set_execution_context_in_config(provider_config: Dict[str, Any],
                                    context: Optional[str]) -> None:
    """Record the context a cluster's pods run on in its provider config.

    A no-op for a cluster with no context, so that the fallback in
    get_execution_context_from_config stays in charge rather than a null
    placement being pinned.

    Note the value is recorded raw, exactly as `provider.context` holds it:
    the in-cluster context name is mapped to None on read, by the same
    accessor that maps `provider.context`.

    Mutating the provider config is all this does. Whether a later reader
    sees the placement depends on the caller persisting that config -- into
    the cluster record, for a provisioner writing it at launch.
    """
    if context is None:
        return
    provider_config[
        kubernetes_constants.PROVIDER_EXECUTION_CONTEXT_KEY] = context


def get_skypilot_pods(context: Optional[str] = None) -> List[Any]:
    """Gets all SkyPilot pods in the Kubernetes cluster.

    Args:
        context: Kubernetes context to use. If None, uses the current context.

    Returns:
        A list of Kubernetes pod objects.

    Raises:
        exceptions.ResourcesUnavailableError: The pods could not be read.
    """
    if context is None:
        context = get_current_kube_config_context_name()
    try:
        pods = reads.core_api(
            context, consistency=reads.CACHED).list_pod_for_all_namespaces(
                label_selector=provision_constants.TAG_SKYPILOT_CLUSTER_NAME,
                _request_timeout=kubernetes.API_TIMEOUT).items
    except kubernetes.max_retry_error() as e:
        if api_errors.is_timeout(e):
            error_msg = ('Timed out trying to get SkyPilot pods from '
                         'Kubernetes cluster.')
        else:
            error_msg = f'Kubernetes API request failed: {e}.'
        raise exceptions.ResourcesUnavailableError(
            f'{error_msg} '
            'Please check if the cluster is healthy and retry. To debug, run: '
            'kubectl get pods --selector=skypilot-cluster-name --all-namespaces'
        ) from None
    except kubernetes.api_exception() as e:
        raise exceptions.ResourcesUnavailableError(
            f'Failed to list SkyPilot pods in Kubernetes context {context!r}: '
            f'{e.status} {e.reason}') from e
    return pods


def is_tpu_on_gke(accelerator: str, normalize: bool = True) -> bool:
    """Determines if the given accelerator is a TPU supported on GKE."""
    if normalize:
        normalized, _ = normalize_tpu_accelerator_name(accelerator)
        return normalized in GKE_TPU_ACCELERATOR_TO_GENERATION
    return accelerator in GKE_TPU_ACCELERATOR_TO_GENERATION


def is_neuron_accelerator(accelerator: Optional[str]) -> bool:
    """Determines if the given accelerator is an AWS Neuron device.

    AWS Trainium/Inferentia (Neuron) use their own k8s resource key
    (aws.amazon.com/neuron) and node taint, distinct from nvidia/amd GPUs.
    """
    if accelerator is None:
        return False
    return accelerator.lower() in NEURON_ACCELERATORS


def get_node_accelerator_count(context: Optional[str],
                               attribute_dict: dict,
                               gpu_resource_key: Optional[str] = None) -> int:
    """Retrieves the count of accelerators from a node's resource dictionary.

    This method checks the node's allocatable resources or the accelerators
    already deployed on the node, using pod objects that describe resource
    requests.

    Args:
        attribute_dict: Containing resource information from a node, such as
            allocatable or requested resources.
        gpu_resource_key: The context's GPU resource key. Defaults to
            get_gpu_resource_key(context).

    Returns:
        Number of accelerators allocated or available from the node. If no
            resource is found, it returns 0.
    """
    gpu_resource_name = (gpu_resource_key if gpu_resource_key is not None else
                         get_gpu_resource_key(context))
    # A node is expected to advertise at most one accelerator family (GPU, TPU,
    # or Neuron). Rather than assert on external cluster state (which would crash
    # `sky status`/`show-gpus` if a node is misconfigured or in a transitional
    # hybrid state), warn and fall through to the first family found below.
    present_keys = [
        k for k in (gpu_resource_name, TPU_RESOURCE_KEY, NEURON_RESOURCE_KEY)
        if k in attribute_dict
    ]
    if len(present_keys) > 1:
        logger.warning(
            f'Node advertises multiple accelerator families {present_keys}; '
            f'using {present_keys[0]}.')
    if gpu_resource_name in attribute_dict:
        return int(attribute_dict[gpu_resource_name])
    elif TPU_RESOURCE_KEY in attribute_dict:
        return int(attribute_dict[TPU_RESOURCE_KEY])
    elif NEURON_RESOURCE_KEY in attribute_dict:
        return int(attribute_dict[NEURON_RESOURCE_KEY])
    return 0


def reduce_tpu_topology(topology: str) -> int:
    """Computes the number of TPU chips from its topology string."""
    chip_dimensions = [int(chip_count) for chip_count in topology.split('x')]
    # tpu_topology_chip_count represents the total number of TPU chips in the
    # entire podslice, whether it is a single-host or multi-host TPU podslice.
    tpu_topology_chip_count = functools.reduce(lambda x, y: x * y,
                                               chip_dimensions)
    return tpu_topology_chip_count


def is_multi_host_tpu(node_metadata_labels: dict) -> bool:
    """Determines whether the given node is a multi-host TPU configuration."""
    if GKELabelFormatter.TPU_LABEL_KEY in node_metadata_labels:
        assert GKELabelFormatter.TPU_TOPOLOGY_LABEL_KEY in node_metadata_labels
        topology_value = (
            node_metadata_labels[GKELabelFormatter.TPU_TOPOLOGY_LABEL_KEY])
        accelerator_count_label_key = (
            GKELabelFormatter.ACCELERATOR_COUNT_LABEL_KEY)
        assert accelerator_count_label_key in node_metadata_labels
        # node_tpu_chip_count represents the number of TPU chips
        # available in this node. If the node is part of a node pool
        # forming a multi-host TPU podslice, it only reflects the
        # number of TPU chips in this individual node, not the entire
        # multi-host TPU podslice.
        node_tpu_chip_count = int(
            node_metadata_labels[accelerator_count_label_key])
        topology_chip_count = reduce_tpu_topology(topology_value)
        # For multi-host TPU podslices, topology_chip_count and
        # node_tpu_chip_count will differ, as topology_chip_count
        # reflects the total across all hosts, while
        # node_tpu_chip_count reflects only the chips in a single node.
        if node_tpu_chip_count != topology_chip_count:
            return True
    return False


@dataclasses.dataclass
class KubernetesSkyPilotClusterInfo:
    cluster_name_on_cloud: str
    cluster_name: str
    user: str
    status: status_lib.ClusterStatus
    pods: List[Any]
    launched_at: float
    resources: 'resources_lib.Resources'
    resources_str: str


@dataclasses.dataclass
class KubernetesSkyPilotClusterInfoPayload:
    """SkyPilot Cluster on Kubernetes payload."""
    cluster_name_on_cloud: str
    cluster_name: str
    user: str
    status: status_lib.ClusterStatus
    resources_str: str
    launched_at: float

    @classmethod
    def from_cluster(
        cls, cluster: KubernetesSkyPilotClusterInfo
    ) -> 'KubernetesSkyPilotClusterInfoPayload':
        resources_str = f'{len(cluster.pods)}x {cluster.resources}'
        return cls(
            cluster_name_on_cloud=cluster.cluster_name_on_cloud,
            cluster_name=cluster.cluster_name,
            user=cluster.user,
            status=cluster.status,
            resources_str=resources_str,
            launched_at=cluster.launched_at,
        )


def get_pod_primary_container(
    pod: Any,
    *,
    primary_name: str = kubernetes_constants.RAY_NODE_CONTAINER_NAME,
):
    """Return the primary workload container for a SkyPilot pod.

    Pods may include sidecars (e.g., log shippers). Kubernetes preserves the
    ordering of the `containers` list as authored, but mutating webhooks can
    inject additional containers. Callers should not rely on containers[0].
    """
    spec = getattr(pod, 'spec', None)
    containers = getattr(spec, 'containers', None) if spec is not None else None
    if not containers:
        pod_name = getattr(getattr(pod, 'metadata', None), 'name', '<unknown>')
        raise ValueError(f'Pod {pod_name!r} has no containers.')
    for container in containers:
        if getattr(container, 'name', None) == primary_name:
            return container
    return containers[0]


def process_skypilot_pods(
    pods: List[Any],
    context: Optional[str] = None
) -> Tuple[List[KubernetesSkyPilotClusterInfo],
           List[KubernetesSkyPilotClusterInfo],
           List[KubernetesSkyPilotClusterInfo]]:
    """Process SkyPilot pods on k8s to extract cluster and controller info.

    Args:
        pods: List of Kubernetes pod objects.
        context: Kubernetes context name, used to detect GPU label formatter.

    Returns:
        A tuple containing:
        - List of KubernetesSkyPilotClusterInfo with all cluster info.
        - List of KubernetesSkyPilotClusterInfo with job controller info.
        - List of KubernetesSkyPilotClusterInfo with serve controller info.
    """
    # pylint: disable=import-outside-toplevel
    from sky import resources as resources_lib
    clusters: Dict[str, KubernetesSkyPilotClusterInfo] = {}
    jobs_controllers: List[KubernetesSkyPilotClusterInfo] = []
    serve_controllers: List[KubernetesSkyPilotClusterInfo] = []

    for pod in pods:
        cluster_name_on_cloud = pod.metadata.labels.get(
            provision_constants.TAG_SKYPILOT_CLUSTER_NAME)
        cluster_name = cluster_name_on_cloud.rsplit(
            '-', 1
        )[0]  # Remove the user hash to get cluster name (e.g., mycluster-2ea4)
        if cluster_name_on_cloud not in clusters:
            # Parse the start time for the cluster
            start_time = pod.status.start_time
            if start_time is not None:
                start_time = pod.status.start_time.timestamp()

            # Parse resources
            primary_container = get_pod_primary_container(pod)
            resources = getattr(primary_container, 'resources', None)
            requests = getattr(resources, 'requests',
                               None) if resources else None
            cpu_request = parse_cpu_or_gpu_resource(
                (requests.get('cpu', '0') if requests is not None else '0'))
            memory_request = parse_memory_resource(
                (requests.get('memory', '0') if requests is not None else '0'),
                unit='G')
            gpu_count = parse_cpu_or_gpu_resource(
                (requests.get(get_gpu_resource_key(context), '0')
                 if requests is not None else '0'))
            gpu_name = None
            if gpu_count > 0:
                label_formatter, _ = (detect_gpu_label_formatter(context))
                assert label_formatter is not None, (
                    'GPU label formatter cannot be None if there are pods '
                    f'requesting GPUs: {pod.metadata.name}')
                gpu_label = label_formatter.get_label_key()
                # Get GPU name from pod node selector
                node_selector_terms = (
                    pod.spec.affinity.node_affinity.
                    required_during_scheduling_ignored_during_execution.
                    node_selector_terms)
                if node_selector_terms is not None:
                    expressions = []
                    for term in node_selector_terms:
                        if term.match_expressions:
                            expressions.extend(term.match_expressions)
                    for expression in expressions:
                        if expression.key == gpu_label and expression.operator == 'In':
                            gpu_name = label_formatter.get_accelerator_from_label_value(
                                expression.values[0])
                            break

            resources = resources_lib.Resources(
                cloud=clouds.Kubernetes(),
                cpus=int(cpu_request),
                memory=int(memory_request),
                accelerators=(f'{gpu_name}:{gpu_count}'
                              if gpu_count > 0 else None))
            if pod.status.phase == 'Pending':
                # If pod is pending, do not show it in the status
                continue

            cluster_info = KubernetesSkyPilotClusterInfo(
                cluster_name_on_cloud=cluster_name_on_cloud,
                cluster_name=cluster_name,
                user=pod.metadata.labels.get('skypilot-user'),
                status=status_lib.ClusterStatus.UP,
                pods=[],
                launched_at=start_time,
                resources=resources,
                resources_str='')
            clusters[cluster_name_on_cloud] = cluster_info
            # Check if cluster name is name of a controller
            # Can't use controller_utils.Controllers.from_name(cluster_name)
            # because hash is different across users
            if 'sky-jobs-controller' in cluster_name_on_cloud:
                jobs_controllers.append(cluster_info)
            elif 'sky-serve-controller' in cluster_name_on_cloud:
                serve_controllers.append(cluster_info)
        else:
            # Update start_time if this pod started earlier
            pod_start_time = pod.status.start_time
            if pod_start_time is not None:
                pod_start_time = pod_start_time.timestamp()
                if pod_start_time < clusters[cluster_name_on_cloud].launched_at:
                    clusters[cluster_name_on_cloud].launched_at = pod_start_time
        clusters[cluster_name_on_cloud].pods.append(pod)
    # Update resources_str in clusters:
    for cluster in clusters.values():
        num_pods = len(cluster.pods)
        cluster.resources_str = f'{num_pods}x {cluster.resources}'
    return list(clusters.values()), jobs_controllers, serve_controllers


def get_custom_gpu_resource_key(context: Optional[str]) -> Optional[str]:
    """Returns the GPU resource key configured for context, or None.

    Reads only configuration, never the cluster, so it is cheap to call on
    every request. Use get_gpu_resource_key(context) for the key pods request,
    which also detects it from the nodes when nothing is configured.

    `kubernetes.custom_gpu_resource_key`, from `context_configs.<context>`,
    then the top level, read with get_server_region_config (no workspace
    override). SSH node pools are not Kubernetes clusters in config and don't
    read it. Which resource key a cluster's accelerators are advertised under
    is a property of the cluster set by its administrator, so workspace
    config doesn't change it, and code that runs outside any workspace reads
    the same key.
    Falls back to the CUSTOM_GPU_RESOURCE_KEY environment variable, which
    applies to every context.

    A None context with in-cluster auth available is the in-cluster context,
    whose setting is under its name (see get_context_from_config, which maps
    that name to None for authentication).
    """
    if context is None and is_incluster_config_available():
        context = kubernetes.in_cluster_context_name()
    try:
        # An SSH node pool (`ssh-<pool>`) reads its own `ssh` config, which
        # has no such setting, so `kubernetes` config never applies to it.
        name, cloud_str = get_cleaned_context_and_cloud_str(context)
        configured = skypilot_config.get_server_region_config(
            cloud_str, ('custom_gpu_resource_key',), region=name)
    except Exception as e:  # pylint: disable=broad-except
        logger.debug('Could not read kubernetes.custom_gpu_resource_key for '
                     f'context {context!r}: {e}')
        configured = None
    if configured:
        return str(configured)
    return os.getenv('CUSTOM_GPU_RESOURCE_KEY', None) or None


def _select_gpu_resource_key(capacity_keys: Set[str],
                             context: Optional[str] = None) -> str:
    """Picks the GPU resource key from the capacity keys of all nodes.

    The context's custom GPU resource key, if set, overrides the pick (see
    get_custom_gpu_resource_key).
    """
    custom_key = get_custom_gpu_resource_key(context)
    if custom_key:
        return custom_key
    return next((gpu_key for gpu_key in SUPPORTED_GPU_RESOURCE_KEYS.values()
                 if gpu_key in capacity_keys),
                SUPPORTED_GPU_RESOURCE_KEYS['nvidia'])


def _gpu_resource_key_helper(context: Optional[str]) -> str:
    """Helper function to get the GPU resource key."""
    # A configured key wins over detection, so don't list the nodes for it.
    custom_key = get_custom_gpu_resource_key(context)
    if custom_key:
        return custom_key
    try:
        return get_gpu_resource_key_from_nodes(_get_unfiltered_kubernetes_nodes(
            context=context, consistency=reads.CACHED),
                                               context=context)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to load kube config or query nodes: {e}. '
                       'Falling back to default GPU resource key.')
    return _select_gpu_resource_key(set(), context)


def get_gpu_resource_key_from_nodes(nodes: List[V1Node],
                                    context: Optional[str] = None) -> str:
    """Gets the GPU resource key for a cluster with the given nodes.

    Same as get_gpu_resource_key(), for all nodes of the cluster, before
    allowed_nodes filtering.
    """
    capacity_keys: Set[str] = set()
    for node in nodes:
        capacity_keys.update(node.status.capacity.keys())
    return _select_gpu_resource_key(capacity_keys, context)


@annotations.lru_cache(scope='request')
def get_gpu_resource_key(context: Optional[str] = None) -> str:
    """Get the GPU resource name to use in Kubernetes.

    The function auto-detects the GPU resource key by querying the Kubernetes node API.
    If detection fails, it falls back to a default value.
    An environment variable can override the detected or default value.

    Returns:
        str: The selected GPU resource name.
    """
    return _gpu_resource_key_helper(context)


def get_kubeconfig_paths() -> List[str]:
    """Get the path to the kubeconfig files.
    Parses `KUBECONFIG` env var if present, else uses the default path.
    """
    # We should always use the latest KUBECONFIG environment variable to
    # make sure env var overrides get respected.
    paths = os.getenv('KUBECONFIG', kubernetes.DEFAULT_KUBECONFIG_PATH)
    expanded = []
    for path in paths.split(kubernetes.ENV_KUBECONFIG_PATH_SEPARATOR):
        expanded.append(os.path.expanduser(path))
    return expanded


def format_kubeconfig_exec_auth(config: Any,
                                output_path: str,
                                inject_wrapper: bool = True) -> bool:
    """Reformat the kubeconfig so that exec-based authentication can be used
    with SkyPilot. Will create a new kubeconfig file under <output_path>
    regardless of whether a change has been made.

    kubectl internally strips all environment variables except for system
    defaults. If `inject_wrapper` is true, a wrapper executable is applied
    to inject the relevant PATH information before exec-auth is executed.

    Contents of sky-kube-exec-wrapper:

    #!/bin/bash
    export PATH="$HOME/skypilot-runtime/bin:$HOME/google-cloud-sdk:$PATH"
    exec "$@"

    refer to `skylet/constants.py` for more information.

    Args:
        config (dict): kubeconfig parsed by yaml.safe_load
        output_path (str): Path where the potentially modified kubeconfig file
          will be saved
        inject_wrapper (bool): Whether to inject the wrapper script
    Returns: whether config was updated, for logging purposes
    """
    updated = False
    for user in config.get('users', []):
        exec_info = user.get('user', {}).get('exec', {})
        current_command = exec_info.get('command', '')

        if current_command:
            # Strip the path and keep only the executable name
            executable = os.path.basename(current_command)
            if executable == kubernetes_constants.SKY_K8S_EXEC_AUTH_WRAPPER:
                # we don't want this happening recursively.
                continue

            if inject_wrapper:
                exec_info[
                    'command'] = kubernetes_constants.SKY_K8S_EXEC_AUTH_WRAPPER
                if exec_info.get('args') is None:
                    exec_info['args'] = []
                exec_info['args'].insert(0, executable)
                updated = True
            elif executable != current_command:
                exec_info['command'] = executable
                updated = True

            # Handle Nebius kubeconfigs: change --profile to 'sky'
            if executable == 'nebius':
                args = exec_info.get('args', [])
                if args and '--profile' in args:
                    try:
                        profile_index = args.index('--profile')
                        if profile_index + 1 < len(args):
                            old_profile = args[profile_index + 1]
                            if old_profile != 'sky':
                                args[profile_index + 1] = 'sky'
                                updated = True
                    except ValueError:
                        pass

    os.makedirs(os.path.dirname(os.path.expanduser(output_path)), exist_ok=True)
    with open(output_path, 'w', encoding='utf-8') as file:
        yaml.safe_dump(config, file)

    return updated


def format_kubeconfig_exec_auth_with_cache(kubeconfig_path: str) -> str:
    """Reformat the kubeconfig file or retrieve it from cache if it has already
    been formatted before. Store it in the cache directory if necessary.

    Having a cache for this is good if users spawn an extreme number of jobs
    concurrently.

    Args:
        kubeconfig_path (str): kubeconfig path
    Returns: updated kubeconfig path
    """
    # TODO(kyuds): GC cache files
    with open(kubeconfig_path, 'r', encoding='utf-8') as file:
        config = yaml_utils.safe_load(file)
    normalized = yaml.dump(config, sort_keys=True)
    hashed = hashlib.sha1(normalized.encode('utf-8'),
                          usedforsecurity=False).hexdigest()
    path = os.path.expanduser(
        f'{kubernetes_constants.SKY_K8S_EXEC_AUTH_KUBECONFIG_CACHE}/{hashed}.yaml'
    )

    # If we have already converted the same kubeconfig before, just return.
    if os.path.isfile(path):
        return path

    try:
        format_kubeconfig_exec_auth(config, path)
        return path
    except Exception as e:  # pylint: disable=broad-except
        # There may be problems with kubeconfig, but the user is not actually
        # using Kubernetes (or SSH Node Pools)
        logger.warning(
            f'Failed to format kubeconfig at {kubeconfig_path}. '
            'Please check if the kubeconfig is valid. This may cause '
            'problems when Kubernetes infra is used. '
            f'Reason: {common_utils.format_exception(e)}')
        return kubeconfig_path


def delete_k8s_resource_with_retry(delete_func: Callable, resource_type: str,
                                   resource_name: str) -> None:
    """Helper to delete Kubernetes resources with 404 handling and retries.

    Args:
        delete_func: Function to call to delete the resource
        resource_type: Type of resource being deleted (e.g. 'service'),
            used in logging
        resource_name: Name of the resource being deleted, used in logging
    """
    max_retries = 3
    retry_delay = 5  # seconds

    for attempt in range(max_retries):
        try:
            delete_func()
            return
        except kubernetes.api_exception() as e:
            if e.status == 404:
                logger.warning(
                    f'terminate_instances: Tried to delete {resource_type} '
                    f'{resource_name}, but the {resource_type} was not '
                    'found (404).')
                return
            elif attempt < max_retries - 1:
                logger.warning(f'terminate_instances: Failed to delete '
                               f'{resource_type} {resource_name} (attempt '
                               f'{attempt + 1}/{max_retries}). Error: {e}. '
                               f'Retrying in {retry_delay} seconds...')
                time.sleep(retry_delay)
            else:
                raise


def should_exclude_pod_from_gpu_allocation(pod) -> bool:
    """Check if a pod should be excluded from GPU count calculations.

    Some cloud providers run low priority test/verification pods that request
    GPUs but should not count against real GPU availability since they are
    designed to be evicted when higher priority workloads need resources.

    Args:
        pod: Kubernetes pod object

    Returns:
        bool: True if the pod should be excluded from GPU count calculations.
    """
    # CoreWeave HPC verification pods - identified by namespace
    if (hasattr(pod.metadata, 'namespace') and
            pod.metadata.namespace == 'cw-hpc-verification'):
        return True

    return False


def get_cleaned_context_and_cloud_str(
        context: Optional[str]) -> Tuple[Optional[str], str]:
    """Return the cleaned context and relevant cloud string from a context."""
    # Lives in infra_utils so that low-level modules which cannot import this
    # one (command_runner, which this module's import chain depends on) can
    # resolve a context the same way. Re-exported here for existing callers.
    return infra_utils.get_cleaned_context_and_cloud_str(context)


def get_pvc_events(context: Optional[str],
                   namespace: str,
                   pvc_name: str,
                   reverse: bool = True) -> List[Any]:
    """Get the events for a PVC, sorted by creation_timestamp."""
    try:
        # They decide whether a volume can be used.
        pvc_events = reads.core_api(
            context, consistency=reads.FRESH).list_namespaced_event(
                namespace,
                field_selector=(f'involvedObject.name={pvc_name},'
                                'involvedObject.kind=PersistentVolumeClaim'),
                _request_timeout=kubernetes.API_TIMEOUT)
    except (kubernetes.max_retry_error(), kubernetes.api_exception(),
            kubernetes.config_exception(),
            exceptions.KubeAPIUnreachableError) as e:
        logger.warning(f'Failed to get PVC events: {e}')
        return []

    return sorted(pvc_events.items,
                  key=lambda e:
                  (e.last_timestamp or e.metadata.creation_timestamp),
                  reverse=reverse)
