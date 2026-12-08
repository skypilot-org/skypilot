"""Cluster instance links must filter by the cluster's name on the cloud.

Cloud instances are tagged with cluster_name_on_cloud, which is truncated and
hashed for long cluster names. A console link filtered by the display name
matches no instances.
"""
import pytest

from sky import global_user_state
from sky.provision import common as provision_common
from sky.skylet import constants
from sky.utils.db import db_utils

_NAME = 'a-very-long-cluster-name-that-gets-truncated-on-the-cloud'
_NAME_ON_CLOUD = 'a-very-long-clus-90-68589c4a'


@pytest.fixture
def _fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv(constants.SKY_RUNTIME_DIR_ENV_VAR_KEY, str(tmp_path))
    monkeypatch.setattr(
        global_user_state,
        '_db_manager',
        db_utils.DatabaseManager(
            'state',
            global_user_state.create_table,
            post_init_fn=lambda _: global_user_state._sqlite_supports_returning(
            ),
        ),
    )


class _Handle:
    launched_resources = None

    def __init__(self, provider_name, provider_config):
        self.cluster_name = _NAME
        self.cluster_name_on_cloud = _NAME_ON_CLOUD
        self.cached_cluster_info = provision_common.ClusterInfo(
            instances={},
            head_instance_id=None,
            provider_name=provider_name,
            provider_config=provider_config)


@pytest.mark.parametrize('provider_name,provider_config,label', [
    ('gcp', {
        'project_id': 'my-project'
    }, 'GCP Instances'),
    ('aws', {
        'region': 'us-east-1'
    }, 'AWS Instances'),
])
def test_instance_links_use_cluster_name_on_cloud(_fresh_db, provider_name,
                                                  provider_config, label):
    global_user_state.add_or_update_cluster(
        cluster_name=_NAME,
        cluster_handle=_Handle(provider_name, provider_config),
        requested_resources=set(),
        ready=True,
    )
    record = global_user_state.get_cluster_from_name(_NAME)
    assert record is not None
    url = record['links'][label]
    assert _NAME_ON_CLOUD in url
    assert _NAME not in url
