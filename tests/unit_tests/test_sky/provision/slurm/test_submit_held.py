"""Tests for slurm.submit_held: whether a cluster's job is submitted held.

A site whose job_submit plugin rejects a user's `scontrol release` sets it
false; the job is then submitted unheld and its shape is still checked by
_release_if_request_kept (see test_held_job_check.py for the unheld cases).
"""
# pylint: disable=protected-access
from unittest import mock

import jsonschema
import pytest

from sky import skypilot_config
from sky.provision.slurm import instance as slurm_instance
from sky.utils import config_utils
from sky.utils.schemas import get_config_schema


def _submit(cluster):
    client = mock.Mock()
    client.submit_job.return_value = '123'
    job_id = slurm_instance._submit_job(client, 'batch', 'my-cluster',
                                        '/path/to/script.sh', cluster)
    assert job_id == '123'
    (_, _, _), kwargs = client.submit_job.call_args
    return kwargs['hold']


def test_jobs_are_submitted_held_by_default():
    with skypilot_config.replace_skypilot_config_in_process(
            config_utils.Config({})):
        assert _submit('cluster-a') is True


def test_a_cluster_can_submit_unheld():
    config = config_utils.Config(
        {'slurm': {
            'cluster_configs': {
                'cluster-a': {
                    'submit_held': False
                }
            }
        }})
    with skypilot_config.replace_skypilot_config_in_process(config):
        assert _submit('cluster-a') is False
        assert _submit('cluster-b') is True


def test_the_cloud_level_value_applies_unless_a_cluster_overrides_it():
    config = config_utils.Config({
        'slurm': {
            'submit_held': False,
            'cluster_configs': {
                'cluster-b': {
                    'submit_held': True
                }
            }
        }
    })
    with skypilot_config.replace_skypilot_config_in_process(config):
        assert _submit('cluster-a') is False
        assert _submit('cluster-b') is True


@pytest.mark.parametrize('config', [
    {
        'slurm': {
            'submit_held': False
        }
    },
    {
        'slurm': {
            'cluster_configs': {
                'cluster-a': {
                    'submit_held': False
                }
            }
        }
    },
])
def test_schema_accepts_the_option(config):
    jsonschema.validate(instance=config, schema=get_config_schema())


@pytest.mark.parametrize('config', [
    {
        'slurm': {
            'submit_held': 'no'
        }
    },
    {
        'slurm': {
            'cluster_configs': {
                'cluster-a': {
                    'submit_held': 'no'
                }
            }
        }
    },
])
def test_schema_rejects_a_non_boolean(config):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=config, schema=get_config_schema())
