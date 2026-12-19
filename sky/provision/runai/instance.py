"""Run:ai instance provisioning: each node is one workspace workload."""
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from sky import sky_logging
from sky.provision import common
from sky.provision.runai import utils
from sky.provision.slurm import utils as slurm_utils
from sky.utils import status_lib

logger = sky_logging.init_logger(__name__)

POLL_INTERVAL = 5
_DEFAULT_PROVISION_TIMEOUT = 600
_PENDING_PHASES = ('Creating', 'Initializing', 'Pending', 'Resuming',
                   'Updating')
_GONE_PHASES = ('Deleting', 'Terminating')

# Runs as the container's entrypoint (as root): starts sshd and a WebSocket
# bridge to it, which Run:ai exposes as a Connect URL. Kubernetes expands
# $(VAR) in env values, so use backticks for command substitution.
_INIT_SCRIPT = f"""set -e
unset SKYPILOT_RUNAI_INIT
export DEBIAN_FRONTEND=noninteractive
for c in sshd curl rsync sudo patch; do
  command -v $c >/dev/null && continue
  apt-get update && apt-get install -y openssh-server curl rsync sudo patch
  break
done
case `uname -m` in aarch64|arm64) arch=aarch64;; *) arch=x86_64;; esac
curl -fsSL -o /usr/local/bin/websocat \
https://github.com/vi/websocat/releases/download/v1.13.0/websocat.$arch-unknown-linux-musl
chmod +x /usr/local/bin/websocat
mkdir -p /run/sshd ~/.ssh
echo "$SKYPILOT_SSH_PUBLIC_KEY" >> ~/.ssh/authorized_keys
chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys
export -p > /etc/profile.d/container_env_var.sh
ssh-keygen -A
`command -v sshd`
exec websocat --binary ws-l:0.0.0.0:{utils.SSH_WS_PORT} tcp:127.0.0.1:22
"""


def bootstrap_instances(
        region: str, cluster_name: str,
        config: common.ProvisionConfig) -> common.ProvisionConfig:
    del region, cluster_name  # unused
    return config


def _workloads(cluster_name_on_cloud: str,
               project: str) -> Dict[str, Dict[str, Any]]:
    """Returns the cluster's workloads by name, head first."""
    pattern = re.compile(
        rf'^{re.escape(cluster_name_on_cloud)}-(head|worker-\d+)$')
    workloads = {
        w['name']: w
        for w in utils.list_workloads(cluster_name_on_cloud, project)
        if pattern.match(w['name'])
    }
    return dict(
        sorted(workloads.items(), key=lambda kv: not kv[0].endswith('-head')))


def _workspace_body(name: str, project: Dict[str, Any],
                    node_config: Dict[str, Any]) -> Dict[str, Any]:
    instance_type = slurm_utils.SlurmInstanceType.from_instance_type(
        node_config['InstanceType'])
    compute: Dict[str, Any] = {
        'cpuCoreRequest': instance_type.cpus,
        'cpuMemoryRequest': f'{instance_type.memory}G',
        'largeShmRequest': True,
    }
    if instance_type.accelerator_count:
        compute['gpuDevicesRequest'] = instance_type.accelerator_count
    spec: Dict[str, Any] = {
        'image': node_config['ImageId'],
        # Run:ai splits args on spaces; Kubernetes then expands $(VAR) into a
        # single argument, so the script needs no quoting.
        'command': 'bash',
        'args': '-c $(SKYPILOT_RUNAI_INIT)',
        'environmentVariables': [{
            'name': 'SKYPILOT_RUNAI_INIT',
            'value': _INIT_SCRIPT
        }, {
            'name': 'SKYPILOT_SSH_PUBLIC_KEY',
            'value': node_config['PublicKey']
        }],
        'compute': compute,
        'exposedUrls': [{
            'container': utils.SSH_WS_PORT,
            'name': 'ssh'
        }],
    }
    image = re.sub(r':[^/]*$', '', node_config['ImageId'].split('@')[0])
    settings = utils.load_config()
    credential = settings.get('image_pull_credentials', {}).get(image)
    if credential:
        spec['imagePullSecrets'] = [{
            'name': credential,
            'userCredential': True
        }]
    if image in settings.get('runtime_python_downloads', []):
        # SkyPilot bootstraps its own Python before the training entrypoint.
        spec['environmentVariables'][0]['value'] = (
            'export UV_PYTHON_DOWNLOADS=automatic\n' + _INIT_SCRIPT)
    if node_config.get('NodePool'):
        spec['nodePools'] = [node_config['NodePool']]
    if node_config.get('Preemptible'):
        spec['preemptibility'] = 'preemptible'
    return {
        'name': name,
        'projectId': project['id'],
        'clusterId': project['clusterId'],
        'spec': spec,
    }


def run_instances(region: str, cluster_name: str, cluster_name_on_cloud: str,
                  config: common.ProvisionConfig) -> common.ProvisionRecord:
    """Creates the cluster's workloads and waits until they are running."""
    del cluster_name  # unused
    project = next(p for p in utils.list_projects() if p['name'] == region)
    deadline = time.time() + utils.load_config().get(
        'provision_timeout', _DEFAULT_PROVISION_TIMEOUT)

    # A stopped or failed workload has lost its container state: replace it.
    deleted = set()
    while True:
        existing = _workloads(cluster_name_on_cloud, region)
        stale = {
            name: w
            for name, w in existing.items()
            if w['phase'] != 'Running' and w['phase'] not in _PENDING_PHASES
        }
        if not stale:
            break
        for name, workload in stale.items():
            if workload['phase'] not in _GONE_PHASES and name not in deleted:
                logger.info(f'Deleting {workload["phase"]} workload {name}.')
                utils.delete_workspace(workload['id'])
                deleted.add(name)
        if time.time() > deadline:
            raise RuntimeError('Timed out waiting for Run:ai workloads to be '
                               f'deleted: {list(stale)}')
        time.sleep(POLL_INTERVAL)

    head = f'{cluster_name_on_cloud}-head'
    names = [head] + [
        f'{cluster_name_on_cloud}-worker-{i}' for i in range(1, config.count)
    ]
    created = [name for name in names if name not in existing]
    for name in created:
        try:
            utils.create_workspace(
                _workspace_body(name, project, config.node_config))
        except (requests.ConnectionError, requests.Timeout):
            # A lost response may follow an accepted creation. Reconcile by
            # exact project and workload name without issuing another POST.
            for attempt in range(5):
                if name in _workloads(cluster_name_on_cloud, region):
                    break
                if attempt == 4 or time.time() >= deadline:
                    raise
                time.sleep(POLL_INTERVAL)
        logger.info(f'Created workload {name}.')

    while True:
        workloads = _workloads(cluster_name_on_cloud, region)
        # A workload just created may not be listed yet.
        phases = {
            name: workloads.get(name, {}).get('phase', 'Creating')
            for name in names
        }
        failed = {
            name: workloads.get(name, {}).get('phaseMessage') or phase
            for name, phase in phases.items()
            if phase != 'Running' and phase not in _PENDING_PHASES
        }
        if failed:
            raise RuntimeError(f'Run:ai workloads failed to start: {failed}')
        if all(phase == 'Running' for phase in phases.values()):
            break
        if time.time() > deadline:
            raise RuntimeError(
                f'Timed out waiting for Run:ai workloads: {phases}')
        logger.info(f'Waiting for workloads to be running: {phases}')
        time.sleep(POLL_INTERVAL)

    return common.ProvisionRecord(provider_name='runai',
                                  cluster_name=cluster_name_on_cloud,
                                  region=region,
                                  zone=config.node_config.get('NodePool'),
                                  head_instance_id=head,
                                  resumed_instance_ids=[],
                                  created_instance_ids=created)


def wait_instances(region: str, cluster_name_on_cloud: str,
                   state: Optional[status_lib.ClusterStatus]) -> None:
    del region, cluster_name_on_cloud, state  # unused


def stop_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    raise NotImplementedError()


def terminate_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    assert provider_config is not None, cluster_name_on_cloud
    workloads = _workloads(cluster_name_on_cloud, provider_config['region'])
    for name, workload in workloads.items():
        if worker_only and name.endswith('-head'):
            continue
        if workload['phase'] not in _GONE_PHASES:
            utils.delete_workspace(workload['id'])


def get_cluster_info(
        region: str,
        cluster_name_on_cloud: str,
        provider_config: Optional[Dict[str, Any]] = None) -> common.ClusterInfo:
    instances: Dict[str, List[common.InstanceInfo]] = {}
    for name, workload in _workloads(cluster_name_on_cloud, region).items():
        if workload['phase'] != 'Running':
            continue
        pod_ip = utils.pod_ip(workload['id'])
        if pod_ip is None:
            raise RuntimeError(f'Run:ai workload {name} has no pod IP yet.')
        instances[name] = [
            common.InstanceInfo(
                instance_id=name,
                internal_ip=pod_ip,
                # Not an address: the SSH ProxyCommand looks the workload up
                # by this name (%h).
                external_ip=name,
                tags={},
                node_name=name,
            )
        ]
    head = f'{cluster_name_on_cloud}-head'
    return common.ClusterInfo(
        instances=instances,
        head_instance_id=head if head in instances else None,
        provider_name='runai',
        provider_config=provider_config,
    )


def query_instances(
    cluster_name: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    non_terminated_only: bool = True,
    retry_if_missing: bool = False,
) -> Dict[str, Tuple[Optional['status_lib.ClusterStatus'], Optional[str]]]:
    del cluster_name, retry_if_missing  # unused
    assert provider_config is not None, cluster_name_on_cloud
    statuses: Dict[str, Tuple[Optional['status_lib.ClusterStatus'],
                              Optional[str]]] = {}
    workloads = _workloads(cluster_name_on_cloud, provider_config['region'])
    for name, workload in workloads.items():
        phase = workload['phase']
        if phase == 'Running':
            statuses[name] = (status_lib.ClusterStatus.UP, None)
        elif phase in _PENDING_PHASES:
            statuses[name] = (status_lib.ClusterStatus.INIT, None)
        elif phase in _GONE_PHASES:
            if not non_terminated_only:
                statuses[name] = (None, None)
        else:
            # Stopped, failed or preempted: the workload still exists, so
            # keep it visible for `sky down` to delete.
            statuses[name] = (status_lib.ClusterStatus.INIT,
                              workload.get('phaseMessage') or
                              f'Workload is {phase}.')
    return statuses


def cleanup_ports(
    cluster_name_on_cloud: str,
    ports: List[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> None:
    del cluster_name_on_cloud, ports, provider_config  # unused
