"""Shared helpers for debug dump data serialization.

These helpers are used by both sky.utils.debug_utils (API server side) and
sky.jobs.utils (controller side) to serialize cluster records and events and
to redact credentials.
Extracted to avoid a circular import:
  debug_utils -> jobs.server.core -> jobs.utils -> debug_utils
"""
import copy
import datetime
from typing import Any, Dict, List, Optional, Tuple

from sky import global_user_state
from sky import task as task_lib
from sky.server import common as server_common
from sky.utils import config_utils
from sky.utils import yaml_utils

# Sensitive config paths to redact in debug dumps, following the same
# pattern as provision/common.py:ProvisionConfig.get_redacted_config().
_SENSITIVE_CONFIG_KEYS: List[Tuple[str, ...]] = [
    ('api_server', 'endpoint'),
    ('api_server', 'service_account_token'),
]

# Env vars whose values are credentials, besides the names that end in one of
# _SENSITIVE_ENV_VAR_SUFFIXES.
SENSITIVE_ENV_VARS = {
    'SKYPILOT_DB_CONNECTION_URI',
    'SKYPILOT_INITIAL_BASIC_AUTH',
    'SKYPILOT_SERVICE_ACCOUNT_TOKEN',
    'SKYPILOT_SERVER_INTERNAL_AUTH_TOKEN',
    'SKYPILOT_SERVER_TRUSTED_PROXY_SECRET',
    'SKYPILOT_DOCKER_PASSWORD',
    'AWS_SECRET_ACCESS_KEY',
    'AWS_SESSION_TOKEN',
    'AWS_ACCESS_KEY_ID',
    'AZURE_CLIENT_SECRET',
}

# A deployment can add credentials under names that are not known here.
_SENSITIVE_ENV_VAR_SUFFIXES = ('_KEY', '_TOKEN', '_SECRET', '_PASSWORD',
                               '_PASSWD')

# Task/DAG YAML fields of a managed job record. dag_yaml_content carries the
# secrets injected at launch, including the job's API server token.
_MANAGED_JOB_YAML_FIELDS = ('user_yaml', 'original_user_yaml_content',
                            'dag_yaml_content')


def redact_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of config with sensitive values replaced by '<redacted>'.

    Used by both the client (sdk.py) and the server (debug_utils.py) when
    including SkyPilot config in debug dumps.
    """
    config_copy = config_utils.Config(copy.deepcopy(config))
    for field_path in _SENSITIVE_CONFIG_KEYS:
        val = config_copy.get_nested(field_path, default_value=None)
        if val is not None:
            config_copy.set_nested(field_path, '<redacted>')
    return dict(**config_copy)


def is_sensitive_env_var(name: str) -> bool:
    """Whether the env var's value is a credential, judged by its name."""
    return name in SENSITIVE_ENV_VARS or str(name).upper().endswith(
        _SENSITIVE_ENV_VAR_SUFFIXES)


def redact_env_vars(env_vars: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of env_vars with credential values redacted.

    Values of sensitive env vars become '<redacted>', and the password in any
    other value that is a URL is masked.
    """
    redacted = dict(env_vars)
    for k, v in redacted.items():
        if is_sensitive_env_var(k):
            redacted[k] = '<redacted>'
        elif isinstance(v, str):
            redacted[k] = server_common.redact_url_password(v)
    return redacted


def redact_managed_job_record(record: Dict[str, Any]) -> None:
    """Redact the task YAML fields of a managed job record in place."""
    for field in _MANAGED_JOB_YAML_FIELDS:
        value = record.get(field)
        if isinstance(value, str):
            record[field] = redact_task_yaml(value)


def epoch_to_human(epoch: Optional[float]) -> Optional[str]:
    """Convert epoch timestamp to human-readable ISO format."""
    if epoch is None:
        return None
    try:
        return datetime.datetime.fromtimestamp(epoch).isoformat()
    except (OSError, ValueError, OverflowError):
        return None


def redact_task_yaml(yaml_str: str) -> str:
    """Parse a task/dag YAML string and redact secrets and credentials.

    Shared by the API server dump (debug_utils.py) and the controller
    manifest (jobs/utils.py).
    """
    try:
        docs = list(yaml_utils.safe_load_all(yaml_str))
    except Exception:  # pylint: disable=broad-except
        return '<parse error, redacted>'
    for doc in docs:
        if isinstance(doc, dict):
            _redact_task_yaml_doc(doc)
    return yaml_utils.dump_yaml_str(docs)


def _redact_task_yaml_doc(doc: Dict[str, Any]) -> None:
    task_lib.redact_task_yaml_dict(doc)
    # Task.to_yaml_config() embeds the raw YAML the user wrote, inline secret
    # values included.
    user_specified_yaml = doc.get('_user_specified_yaml')
    if isinstance(user_specified_yaml, str):
        doc['_user_specified_yaml'] = redact_task_yaml(user_specified_yaml)
    envs = doc.get('envs')
    if isinstance(envs, dict):
        doc['envs'] = redact_env_vars(envs)


def serialize_cluster_record(cluster_record: Dict[str, Any]) -> Dict[str, Any]:
    """Serialize a cluster DB record to a JSON-friendly dict.

    Shared by the API server dump (_dump_cluster_info in debug_utils.py) and
    the controller manifest (_collect_cluster_debug_manifest in jobs/utils.py).
    """
    handle = cluster_record.get('handle')
    handle_info: Dict[str, Any] = {}
    if handle:
        handle_info = {
            'cluster_name': getattr(handle, 'cluster_name', None),
            'cluster_name_on_cloud': getattr(handle, 'cluster_name_on_cloud',
                                             None),
            'head_ip': getattr(handle, 'head_ip', None),
            'launched_nodes': getattr(handle, 'launched_nodes', None),
            'launched_resources': str(
                getattr(handle, 'launched_resources', None)),
            'stable_internal_external_ips': getattr(
                handle, 'stable_internal_external_ips', None),
            'stable_ssh_ports': getattr(handle, 'stable_ssh_ports', None),
            'docker_user': getattr(handle, 'docker_user', None),
            'ssh_user': getattr(handle, 'ssh_user', None),
        }

    launched_at = cluster_record.get('launched_at')
    status_updated_at = cluster_record.get('status_updated_at')
    return {
        'name': cluster_record.get('name'),
        'cluster_hash': cluster_record.get('cluster_hash'),
        'status': str(cluster_record.get('status')),
        'launched_at': launched_at,
        'launched_at_human': epoch_to_human(launched_at),
        'autostop': cluster_record.get('autostop'),
        'to_down': cluster_record.get('to_down'),
        'cluster_ever_up': cluster_record.get('cluster_ever_up'),
        'status_updated_at': status_updated_at,
        'status_updated_at_human': epoch_to_human(status_updated_at),
        'config_hash': cluster_record.get('config_hash'),
        'workspace': cluster_record.get('workspace'),
        'is_managed': cluster_record.get('is_managed'),
        'user_hash': cluster_record.get('user_hash'),
        'user_name': cluster_record.get('user_name'),
        'last_use': cluster_record.get('last_use'),
        'owner': cluster_record.get('owner'),
        'metadata': cluster_record.get('metadata'),
        'last_creation_command': cluster_record.get('last_creation_command'),
        'last_creation_yaml':
            (redact_task_yaml(cluster_record['last_creation_yaml'])
             if cluster_record.get('last_creation_yaml') is not None else None),
        'last_event': cluster_record.get('last_event'),
        'handle': handle_info,
    }


def serialize_cluster_history_record(
        history_record: Dict[str, Any]) -> Dict[str, Any]:
    """Serialize a cluster history record to a JSON-friendly dict.

    The input is a record returned by
    global_user_state.get_clusters_from_history.
    """
    launched_at = history_record.get('launched_at')
    resources = history_record.get('resources')
    status = history_record.get('status')
    return {
        'name': history_record.get('name'),
        'cluster_hash': history_record.get('cluster_hash'),
        'status': str(status) if status is not None else None,
        'launched_at': launched_at,
        'launched_at_human': epoch_to_human(launched_at),
        'duration': history_record.get('duration'),
        'num_nodes': history_record.get('num_nodes'),
        'resources': str(resources) if resources is not None else None,
        'usage_intervals': history_record.get('usage_intervals'),
        'user_hash': history_record.get('user_hash'),
        'user_name': history_record.get('user_name'),
        'workspace': history_record.get('workspace'),
        'last_event': history_record.get('last_event'),
        'node_names': history_record.get('node_names'),
        'last_creation_command': history_record.get('last_creation_command'),
        'last_creation_yaml':
            (redact_task_yaml(history_record['last_creation_yaml'])
             if history_record.get('last_creation_yaml') is not None else None),
    }


def get_cluster_dump_data(cluster_name: str) -> List[Tuple[str, Any]]:
    """Collect JSON-serializable dump data for a cluster.

    Returns (relative_filename, content) pairs covering the live cluster
    record (if the cluster still exists), its cluster history records, and
    cluster events. Cluster history and events outlive the cluster row, so
    terminated clusters (e.g. a finished managed job's cluster) still
    produce data. Shared by the API server dump (_dump_cluster_info in
    debug_utils.py) and the controller manifest
    (_collect_cluster_debug_manifest in jobs/utils.py).
    """
    data: List[Tuple[str, Any]] = []
    cluster_record = global_user_state.get_cluster_from_name(cluster_name)
    # A single name can map to multiple history records when the name is
    # reused across launches.
    history_records = global_user_state.get_clusters_from_history(
        cluster_names=[cluster_name])
    if cluster_record is not None:
        data.append(
            ('cluster_info.json', serialize_cluster_record(cluster_record)))
    if history_records:
        data.append(('cluster_history.json', [
            serialize_cluster_history_record(record)
            for record in history_records
        ]))

    # Events are keyed by cluster hash. Collect from the live cluster's
    # hash AND every history hash (deduplicated — the live cluster has a
    # history record with the same hash): when a name has been reused, the
    # current cluster and its terminated predecessors all have events
    # worth dumping.
    event_hashes = []
    if cluster_record is not None and cluster_record.get('cluster_hash'):
        event_hashes.append(cluster_record['cluster_hash'])
    for record in history_records:
        record_hash = record.get('cluster_hash')
        if record_hash and record_hash not in event_hashes:
            event_hashes.append(record_hash)
    # Suffix event files with the hash only when the name maps to several
    # clusters, so the common single-cluster case keeps stable filenames.
    use_hash_suffix = len(event_hashes) > 1
    for cluster_hash in event_hashes:
        suffix = f'.{cluster_hash[:8]}' if use_hash_suffix else ''
        for event_data in get_cluster_events_data(cluster_hash):
            data.append((f'events_{event_data["event_type"]}{suffix}.json',
                         event_data['events']))
    return data


def get_cluster_events_data(cluster_hash: str) -> List[Dict[str, Any]]:
    """Get cluster events for all event types.

    Returns a list of dicts with 'event_type' and 'events' keys for non-empty
    event types. Shared by the API server dump and the controller manifest.
    """
    results: List[Dict[str, Any]] = []
    for event_type in list(global_user_state.ClusterEventType):
        events = global_user_state.get_cluster_events(cluster_name=None,
                                                      cluster_hash=cluster_hash,
                                                      event_type=event_type,
                                                      include_timestamps=True)
        if events:
            results.append({
                'event_type': event_type.value.lower(),
                'events': events,
            })
    return results
