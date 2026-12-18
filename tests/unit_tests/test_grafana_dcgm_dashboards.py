"""The bundled Grafana dashboards must work with old and new DCGM names.

dcgm-exporter 4.9.0 renamed its default metrics (see #11559). Each query
that reads an old name must also read the new one.
"""
import json
import pathlib
import re

import pytest

_MANIFESTS = (pathlib.Path(__file__).resolve().parents[2] / 'charts' /
              'skypilot' / 'manifests')

# Old name (dcgm-exporter <= 4.8.4) -> new name (dcgm-exporter >= 4.9.0).
_RENAMES = {
    'DCGM_FI_DEV_GPU_UTIL': 'DCGM_FI_DEV_GPU_UTIL_RATIO',
    'DCGM_FI_DEV_GPU_TEMP': 'DCGM_FI_DEV_GPU_TEMP_CELSIUS',
    'DCGM_FI_DEV_POWER_USAGE': 'DCGM_FI_DEV_BOARD_POWER_WATTS',
    'DCGM_FI_DEV_FB_USED': 'DCGM_FI_DEV_FB_USED_BYTES',
    'DCGM_FI_DEV_FB_FREE': 'DCGM_FI_DEV_FB_FREE_BYTES',
    'DCGM_FI_DEV_SM_CLOCK': 'DCGM_FI_DEV_SM_CLOCK_HERTZ',
    'DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION': 'DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL',  # pylint: disable=line-too-long
    'DCGM_FI_PROF_PIPE_TENSOR_ACTIVE': 'DCGM_FI_PROF_TENSOR_UTIL_RATIO',
    'DCGM_FI_DEV_XID_ERRORS': 'DCGM_FI_DEV_XID_ERROR',
}


def _strings(obj):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)
    elif isinstance(obj, str):
        yield obj


def _count(name, text):
    return len(re.findall(rf'\b{name}\b', text))


@pytest.mark.parametrize('path',
                         sorted(_MANIFESTS.glob('*dashboard.json')),
                         ids=lambda p: p.name)
def test_dashboard_queries_accept_new_dcgm_names(path):
    for query in _strings(json.loads(path.read_text(encoding='utf-8'))):
        for old, new in _RENAMES.items():
            assert _count(old, query) == _count(new, query), (
                f'{path.name}: query reads {old} but not {new} as often: '
                f'{query}')
