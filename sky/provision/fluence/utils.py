"""Helpers shared by the Fluence catalog, cloud class and provisioner.

Fluence sells GPU virtual machines as individual offers, and an offer's id is
not stable. SkyPilot needs a stable "instance type", so this module encodes the
hardware shape of an offer in a string such as

    nvidia-h100-80gb-sxm-8x-128vcpu-1024gb

and turns it back into the filters that select an offer at launch time.
"""

import dataclasses
import re
from typing import Any, Dict

_INSTANCE_TYPE_RE = re.compile(r'^(?P<vendor>[a-z0-9]+)-(?P<model>[a-z0-9]+)-'
                               r'(?P<vram>\d+)gb-(?P<interface>[a-z0-9]+)-'
                               r'(?P<count>\d+)x-(?P<vcpu>\d+)vcpu-'
                               r'(?P<memory>\d+)gb$')


@dataclasses.dataclass(frozen=True)
class FluenceShape:
    """The hardware shape an instance type stands for."""
    vendor: str
    model: str
    vram_gib: int
    interface: str
    gpu_count: int
    vcpus: int
    memory_gib: int


def make_instance_type(vendor: str, model: str, vram_gib: int, interface: str,
                       gpu_count: int, vcpus: int, memory_gib: int) -> str:
    """Builds the SkyPilot instance type for a Fluence offer's hardware."""
    return (f'{vendor.lower()}-{model.lower()}-{int(vram_gib)}gb-'
            f'{interface.lower()}-{int(gpu_count)}x-{int(vcpus)}vcpu-'
            f'{int(memory_gib)}gb')


def parse_instance_type(instance_type: str) -> FluenceShape:
    """Parses an instance type made by make_instance_type()."""
    match = _INSTANCE_TYPE_RE.match(instance_type)
    if match is None:
        raise ValueError(f'Invalid Fluence instance type: {instance_type!r}')
    return FluenceShape(vendor=match.group('vendor'),
                        model=match.group('model'),
                        vram_gib=int(match.group('vram')),
                        interface=match.group('interface'),
                        gpu_count=int(match.group('count')),
                        vcpus=int(match.group('vcpu')),
                        memory_gib=int(match.group('memory')))


def instance_type_from_offer(offer: Dict[str, Any]) -> str:
    """Returns the instance type of an offer from the Fluence offers API."""
    hardware = offer['hardware']
    gpu = hardware['gpu']
    return make_instance_type(gpu['vendor'], gpu['model'], gpu['vramGib'],
                              gpu.get('interface') or 'undeclared',
                              gpu['count'], hardware['vcpu'],
                              hardware['memoryGib'])
