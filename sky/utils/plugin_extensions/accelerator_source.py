"""Accelerator inventory source interface for plugins.

By default, SkyPilot reads one accelerator per Kubernetes node: the name from
the node's GPU label (see LABEL_FORMATTER_REGISTRY) and the count from the one
GPU resource key of the context (e.g. nvidia.com/gpu). A plugin can register a
source that lists the accelerators of a node instead, so that a node can offer
several accelerators, each with its own extended resource key and node label,
e.g. GPU partitions advertised as separate resources.

The default inventory still counts a node's accelerators under the GPU
resource key of the context, also when the source lists an accelerator of the
node under that key. On a node the source returns a list for, a request
matches the accelerator of the node's GPU label only if the request names it,
its alias or a prefix of it: 'H100' matches an 'H100-80GB' label, while
'H100-80GB-MIG-1g.10gb' does not.

A source can also claim accelerator names, e.g. a naming scheme for
partitions. A request for a claimed name is served only by an accelerator the
source lists: a context where no node lists it does not fit the request, and
the default inventory does not serve it with a whole accelerator.

A source also declares the node label key prefixes it reads, so that a
node snapshot served from a cache (see NodeInfoSource) keeps those labels.

The inventory is the only input a source provides. SkyPilot derives from it
the accelerators listed by `sky gpus list`, the resource key and count a pod
requests, the node affinity of the pod, fit checks and allocation accounting.

Example usage in a plugin:
    from sky.utils.plugin_extensions import AcceleratorSource
    from sky.utils.plugin_extensions import NodeAccelerator

    def list_node_accelerators(context, labels, capacity, allocatable):
        if 'example.com/accel.product' not in labels:
            return None  # Use the default inventory for this node.
        return [NodeAccelerator(...)]

    def claims_name(name):
        return name.startswith('Example-Part-')

    AcceleratorSource.register(list_node_accelerators, claims_name,
                               label_key_prefixes=['example.com/accel.'])
"""
import dataclasses
from typing import Callable, Dict, List, Optional, Sequence

from sky import sky_logging

logger = sky_logging.init_logger(__name__)


@dataclasses.dataclass(frozen=True)
class NodeAccelerator:
    """One accelerator a Kubernetes node offers.

    Attributes:
        name: The accelerator name users request, e.g. 'H100' or
            'H100-MIG-2g.20gb'.
        resource_key: The extended resource a pod requests for it, e.g.
            'nvidia.com/gpu'.
        capacity: The node's status.capacity of resource_key.
        allocatable: The node's status.allocatable of resource_key.
        label_key: The node label a pod's node affinity requires to land on a
            node offering this accelerator.
        label_value: The value of label_key on this node.
        parent: The name of the accelerator this one is a part of, e.g. 'H100'
            for a partition of an H100, or None for a whole accelerator.
        fraction: The share of parent this accelerator is, in (0, 1], or None
            for a whole accelerator. A request for a fraction of parent, e.g.
            'H100:0.5', is served by the smallest part whose fraction is at
            least the requested one. While a source that serves fractions is
            registered (see AcceleratorSource.register), a request below 1 is
            served only by a part: a context with no such part does not fit
            it.
        compute_units: The number of compute units a part has, or None if
            unknown. Of parts with the same fraction, one with the fewest
            compute_units serves a fractional request.
    """
    name: str
    resource_key: str
    capacity: int
    allocatable: int
    label_key: str
    label_value: str
    parent: Optional[str] = None
    fraction: Optional[float] = None
    compute_units: Optional[int] = None


# Function signature:
# (context: str, labels: Dict[str, str], capacity: Dict[str, str],
#  allocatable: Dict[str, str]) -> Optional[List[NodeAccelerator]]
# Returns None to use the default inventory for the node.
NodeAcceleratorsFunc = Callable[
    [str, Dict[str, str], Dict[str, str], Dict[str, str]],
    Optional[List[NodeAccelerator]]]

# Function signature: (name: str) -> bool
# Returns whether name is an accelerator name of the source.
ClaimsNameFunc = Callable[[str], bool]


class AcceleratorSource:
    """Singleton class for an external accelerator inventory source.

    By default, no source is registered and SkyPilot uses its default
    one-accelerator-per-node inventory.
    """

    _func: Optional[NodeAcceleratorsFunc] = None
    _claims_name_func: Optional[ClaimsNameFunc] = None
    _label_key_prefixes: List[str] = []
    _serves_fractions: bool = True

    @classmethod
    def register(
        cls,
        func: NodeAcceleratorsFunc,
        claims_name: Optional[ClaimsNameFunc] = None,
        label_key_prefixes: Sequence[str] = (),
        serves_fractions: bool = True,
    ) -> None:
        """Registers the accelerator inventory source.

        Only one source can be registered at a time; registering another
        replaces it.

        Args:
            func: Lists the accelerators of a node.
            claims_name: Returns whether a requested accelerator name is one
                of the source's names, or None if the source claims no names.
            label_key_prefixes: Prefixes of the node label keys func reads.
            serves_fractions: Whether the source serves requests below 1,
                e.g. 'H100:0.5', with parts of an accelerator. If False, the
                source lists only whole accelerators, and a request below 1
                is rounded up to a whole accelerator as with no source.
        """
        cls._func = func
        cls._claims_name_func = claims_name
        cls._label_key_prefixes = list(label_key_prefixes)
        cls._serves_fractions = serves_fractions
        logger.debug('Registered external accelerator source')

    @classmethod
    def unregister(cls) -> None:
        cls._func = None
        cls._claims_name_func = None
        cls._label_key_prefixes = []
        cls._serves_fractions = True

    @classmethod
    def is_registered(cls) -> bool:
        return cls._func is not None

    @classmethod
    def serves_fractions(cls) -> bool:
        """Returns whether a registered source serves requests below 1."""
        return cls._func is not None and cls._serves_fractions

    @classmethod
    def label_key_prefixes(cls) -> List[str]:
        """Returns the prefixes of the node label keys the source reads."""
        return list(cls._label_key_prefixes)

    @classmethod
    def list_node_accelerators(
            cls, context: str, labels: Dict[str, str], capacity: Dict[str, str],
            allocatable: Dict[str, str]) -> Optional[List[NodeAccelerator]]:
        """Returns the accelerators of a node, or None for the default."""
        if cls._func is None:
            return None
        # pylint: disable=not-callable
        return cls._func(context, labels, capacity, allocatable)

    @classmethod
    def claims_name(cls, name: str) -> bool:
        """Returns whether the registered source claims name."""
        if cls._claims_name_func is None:
            return False
        # pylint: disable=not-callable
        return cls._claims_name_func(name)
