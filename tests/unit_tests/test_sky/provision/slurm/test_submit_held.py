"""Tests for slurm.submit_held: whether a cluster's job is submitted held.

A site whose job_submit plugin rejects a user's `scontrol release` sets it
false; the job is then submitted unheld and its shape is still checked by
_release_if_request_kept (see test_held_job_check.py for the unheld cases).
A reused job is checked too (test_slurm.py, TestProvisionTimeoutPassthrough).
"""
# pylint: disable=protected-access
from unittest import mock

import jsonschema
import pytest
import yaml

from sky import skypilot_config
from sky.provision.slurm import instance as slurm_instance
from sky.server.requests import payloads
from sky.utils import annotations
from sky.utils import config_utils
from sky.utils.schemas import get_config_schema

_ACTIVE = ['pending', 'configuring', 'running']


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


@pytest.mark.parametrize('hold', [True, False])
@pytest.mark.parametrize('interruption', [KeyboardInterrupt, RuntimeError])
def test_job_accepted_by_an_interrupted_submission_is_cancelled(
        hold, interruption):
    """The submission is interrupted after Slurm accepted the job but before
    its ID arrived (e.g. the API request was cancelled): the job Slurm lists
    under the cluster's name is cancelled, and the interruption still
    propagates."""
    config = config_utils.Config(
        {'slurm': {
            'cluster_configs': {
                'cluster-a': {
                    'submit_held': hold
                }
            }
        }})
    client = mock.Mock()
    client.submit_job.side_effect = interruption
    client.query_jobs.return_value = ['42']
    with skypilot_config.replace_skypilot_config_in_process(config):
        with pytest.raises(interruption):
            slurm_instance._submit_job(client, 'batch', 'my-cluster',
                                       '/path/to/script.sh', 'cluster-a')
    client.query_jobs.assert_called_once_with('my-cluster', _ACTIVE)
    client.cancel_job.assert_called_once_with('42')


def test_submission_interrupted_before_slurm_accepted_cancels_nothing():
    client = mock.Mock()
    client.submit_job.side_effect = KeyboardInterrupt
    client.query_jobs.return_value = []
    with pytest.raises(KeyboardInterrupt):
        slurm_instance._submit_job(client, 'batch', 'my-cluster',
                                   '/path/to/script.sh', 'cluster-a')
    client.cancel_job.assert_not_called()


def test_submission_that_cannot_be_reconciled_says_what_to_check():
    client = mock.Mock()
    client.submit_job.side_effect = KeyboardInterrupt
    client.query_jobs.side_effect = RuntimeError('ssh down')
    with mock.patch.object(slurm_instance.logger, 'warning') as warning:
        with pytest.raises(KeyboardInterrupt):
            slurm_instance._submit_job(client, 'batch', 'my-cluster',
                                       '/path/to/script.sh', 'cluster-a')
    client.cancel_job.assert_not_called()
    assert 'squeue --me --name my-cluster' in warning.call_args.args[0]


def test_successful_submission_queries_nothing():
    client = mock.Mock()
    client.submit_job.return_value = '123'
    assert slurm_instance._submit_job(client, 'batch', 'my-cluster',
                                      '/path/to/script.sh',
                                      'cluster-a') == '123'
    client.query_jobs.assert_not_called()
    client.cancel_job.assert_not_called()


def test_a_client_does_not_send_the_option():
    """Servers that predate the option would reject a request carrying it."""
    client_config = config_utils.Config(
        {'slurm': {
            'submit_held': False,
            'sbatch_options': {
                'qos': 'normal'
            },
        }})
    with mock.patch.object(annotations, 'is_on_api_server', False), \
         mock.patch.object(skypilot_config, 'to_dict',
                           return_value=client_config):
        sent = payloads.get_override_skypilot_config_from_client()
    assert sent == {'slurm': {'sbatch_options': {'qos': 'normal'}}}


def test_the_server_ignores_a_clients_value(tmp_path, monkeypatch):
    """The setting depends on the site's Slurm, so only the server sets it."""
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump({'slurm': {'submit_held': True}}))
    monkeypatch.delenv(skypilot_config.ENV_VAR_SKYPILOT_CONFIG, raising=False)
    monkeypatch.setattr(skypilot_config, '_GLOBAL_CONFIG_PATH', str(path))
    monkeypatch.setattr(skypilot_config, '_PROJECT_CONFIG_PATH',
                        str(tmp_path / 'nonexistent.yaml'))
    monkeypatch.setattr(skypilot_config, '_global_config_context',
                        skypilot_config.ConfigContext())
    skypilot_config.reload_config()
    try:
        with skypilot_config.override_skypilot_config(
            {'slurm': {
                'submit_held': False
            }}, from_loopback=False):
            assert slurm_instance._submit_held('cluster-a') is True
    finally:
        monkeypatch.undo()
        skypilot_config.reload_config()
