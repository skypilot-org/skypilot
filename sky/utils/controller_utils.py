"""Util constants/functions for SkyPilot Controllers."""
import copy
import dataclasses
import enum
import hashlib
import os
import pathlib
import re
import shlex
import tempfile
import typing
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
import uuid

import colorama

from sky import check as sky_check
from sky import clouds
from sky import exceptions
from sky import global_user_state
from sky import resources
from sky import sky_logging
from sky import skypilot_config
from sky.clouds import cloud as sky_cloud
from sky.clouds import gcp
from sky.data import data_utils
from sky.data import storage as storage_lib
from sky.jobs import constants as managed_job_constants
from sky.jobs import state as managed_job_state
from sky.provision.kubernetes import constants as kubernetes_constants
from sky.serve import constants as serve_constants
from sky.serve import serve_state
from sky.server import config as server_config
from sky.server import constants as server_constants
from sky.server import plugin_utils
from sky.server import plugins
from sky.server.blob import blob_storage as bs
from sky.setup_files import dependencies
from sky.skylet import constants
from sky.skylet import log_lib
from sky.usage import constants as usage_constants
from sky.utils import annotations
from sky.utils import command_runner
from sky.utils import common
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import env_options
from sky.utils import registry
from sky.utils import rich_utils
from sky.utils import ux_utils
from sky.utils import yaml_utils

if typing.TYPE_CHECKING:
    import psutil

    from sky import task as task_lib
    from sky.backends import cloud_vm_ray_backend
else:
    from sky.adaptors import common as adaptors_common
    psutil = adaptors_common.LazyImport('psutil')

logger = sky_logging.init_logger(__name__)

# Message thrown when APIs sky.jobs.launch(), sky.serve.up() received an invalid
# controller resources spec.
CONTROLLER_RESOURCES_NOT_VALID_MESSAGE = (
    '{controller_type} controller resources is not valid, please check '
    '~/.sky/config.yaml file and make sure '
    '{controller_type}.controller.resources is a valid resources spec. '
    'Details:\n  {err}')

# The suffix for local skypilot config path for a job/service in file mounts
# that tells the controller logic to update the config with specific settings,
# e.g., removing the ssh_proxy_command when a job/service is launched in a same
# cloud as controller.
_LOCAL_SKYPILOT_CONFIG_PATH_SUFFIX = (
    '__skypilot:local_skypilot_config_path.yaml')

# Bucket key segment for a workspace name that is not a valid name: up to
# this many slug characters, then '.' and this many hex digits of its hash.
_WORKSPACE_BUCKET_SLUG_MAX_LENGTH = 32
_WORKSPACE_BUCKET_HASH_LENGTH = 8


@dataclasses.dataclass
class _ControllerSpec:
    """Spec for skypilot controllers."""
    controller_type: str
    name: str
    _cluster_name_func: Callable[[], str]
    _cluster_name_from_server: Optional[str]  # For client-side only
    in_progress_hint: Callable[[bool], str]
    decline_cancel_hint: str
    _decline_down_when_failed_to_fetch_status_hint: str
    decline_down_for_dirty_controller_hint: str
    _check_cluster_name_hint: str
    default_hint_if_non_existent: str
    connection_error_hint: str
    default_resources_config: Dict[str, Any]
    default_autostop_config: Dict[str, Any]

    @property
    def decline_down_when_failed_to_fetch_status_hint(self) -> str:
        return self._decline_down_when_failed_to_fetch_status_hint.format(
            cluster_name=self.cluster_name)

    def check_cluster_name_hint(self, cluster_name: str) -> str:
        return self._check_cluster_name_hint.format(cluster_name=cluster_name)

    @property
    def cluster_name(self) -> str:
        """The cluster name of the controller.

        On the server-side, the cluster name is the actual cluster name,
        which is read from common.(JOB|SKY_SERVE)_CONTROLLER_NAME.

        On the client-side, the cluster name may not be accurate,
        as we may not know the exact name, because we are missing
        the server-side common.SERVER_ID. We have to wait until
        we get the actual cluster name from the server.
        """
        return (self._cluster_name_from_server if self._cluster_name_from_server
                is not None else self._cluster_name_func())

    def set_cluster_name_from_server(self, cluster_name: str) -> None:
        self._cluster_name_from_server = cluster_name


# TODO: refactor controller class to not be an enum.
class Controllers(enum.Enum):
    """Skypilot controllers."""
    # NOTE(dev): Keep this align with
    # sky/cli.py::_CONTROLLER_TO_HINT_OR_RAISE
    JOBS_CONTROLLER = _ControllerSpec(
        controller_type='jobs',
        name='managed jobs controller',
        _cluster_name_func=lambda: common.JOB_CONTROLLER_NAME,
        _cluster_name_from_server=None,
        in_progress_hint=lambda _:
        ('* {job_info}To see all managed jobs: '
         f'{colorama.Style.BRIGHT}sky jobs queue{colorama.Style.RESET_ALL}'),
        decline_cancel_hint=(
            'Cancelling the jobs controller\'s jobs is not allowed.\nTo cancel '
            f'managed jobs, use: {colorama.Style.BRIGHT}sky jobs cancel '
            f'<managed job IDs> [--all]{colorama.Style.RESET_ALL}'),
        _decline_down_when_failed_to_fetch_status_hint=(
            f'{colorama.Fore.RED}Tearing down the jobs controller while '
            'it is in INIT state is not supported (this means a job launch '
            'is in progress or the previous launch failed), as we cannot '
            'guarantee that all the managed jobs are finished. Please wait '
            'until the jobs controller is UP or fix it with '
            f'{colorama.Style.BRIGHT}sky start '
            '{cluster_name}'
            f'{colorama.Style.RESET_ALL}.'),
        decline_down_for_dirty_controller_hint=(
            f'{colorama.Fore.RED}In-progress managed jobs found. To avoid '
            f'resource leakage, cancel all jobs first: {colorama.Style.BRIGHT}'
            f'sky jobs cancel -a{colorama.Style.RESET_ALL}\n'),
        _check_cluster_name_hint=('Cluster {cluster_name} is reserved for '
                                  'managed jobs controller.'),
        default_hint_if_non_existent='No in-progress managed jobs.',
        connection_error_hint=(
            'Failed to connect to jobs controller, please try again later.'),
        default_resources_config=managed_job_constants.CONTROLLER_RESOURCES,
        default_autostop_config=managed_job_constants.CONTROLLER_AUTOSTOP)
    SKY_SERVE_CONTROLLER = _ControllerSpec(
        controller_type='serve',
        name='serve controller',
        _cluster_name_func=lambda: common.SKY_SERVE_CONTROLLER_NAME,
        _cluster_name_from_server=None,
        in_progress_hint=(
            lambda pool:
            (f'* To see detailed pool status: {colorama.Style.BRIGHT}'
             f'sky jobs pool status -v{colorama.Style.RESET_ALL}') if pool else
            (f'* To see detailed service status: {colorama.Style.BRIGHT}'
             f'sky serve status -v{colorama.Style.RESET_ALL}')),
        decline_cancel_hint=(
            'Cancelling the sky serve controller\'s jobs is not allowed.'),
        _decline_down_when_failed_to_fetch_status_hint=(
            f'{colorama.Fore.RED}Tearing down the sky serve controller '
            'while it is in INIT state is not supported (this means a sky '
            'serve up is in progress or the previous launch failed), as we '
            'cannot guarantee that all the services are terminated. Please '
            'wait until the sky serve controller is UP or fix it with '
            f'{colorama.Style.BRIGHT}sky start '
            '{cluster_name}'
            f'{colorama.Style.RESET_ALL}.'),
        decline_down_for_dirty_controller_hint=(
            f'{colorama.Fore.RED}Tearing down the sky serve controller is not '
            'supported, as it is currently serving the following services: '
            '{service_names}. Please terminate the services first with '
            f'{colorama.Style.BRIGHT}sky serve down -a'
            f'{colorama.Style.RESET_ALL}.'),
        _check_cluster_name_hint=('Cluster {cluster_name} is reserved for '
                                  'sky serve controller.'),
        default_hint_if_non_existent='No live services.',
        connection_error_hint=(
            'Failed to connect to serve controller, please try again later.'),
        default_resources_config=serve_constants.CONTROLLER_RESOURCES,
        default_autostop_config=serve_constants.CONTROLLER_AUTOSTOP)

    @classmethod
    def from_name(cls,
                  name: Optional[str],
                  expect_exact_match: bool = True) -> Optional['Controllers']:
        """Check if the cluster name is a controller name.

        Returns:
            The controller if the cluster name is a controller name.
            Otherwise, returns None.
        """
        if name is None:
            return None
        controller = None
        # The controller name is always the same. However, on the client-side,
        # we may not know the exact name, because we are missing the server-side
        # common.SERVER_ID. So, we will assume anything that matches the prefix
        # is a controller.
        prefix = None
        if name.startswith(common.SKY_SERVE_CONTROLLER_PREFIX):
            controller = cls.SKY_SERVE_CONTROLLER
            prefix = common.SKY_SERVE_CONTROLLER_PREFIX
        elif name.startswith(common.JOB_CONTROLLER_PREFIX):
            controller = cls.JOBS_CONTROLLER
            prefix = common.JOB_CONTROLLER_PREFIX

        if controller is not None and expect_exact_match:
            assert name == controller.value.cluster_name, (
                name, controller.value.cluster_name)
        elif controller is not None and name != controller.value.cluster_name:
            # The client-side cluster_name is not accurate. Assume that `name`
            # is the actual cluster name, so need to set the controller's
            # cluster name to the input name.

            # Assert that the cluster name is well-formed. It should be
            # {prefix}{hash}, where prefix is set above, and hash is a valid
            # user hash.
            assert prefix is not None, prefix
            assert name.startswith(prefix), name
            assert common_utils.is_valid_user_hash(name[len(prefix):]), (name,
                                                                         prefix)

            # Update the cluster name.
            controller.value.set_cluster_name_from_server(name)
        return controller

    @classmethod
    def from_prefix(cls, name: Optional[str]) -> Optional['Controllers']:
        """The controller whose reserved prefix ``name`` carries.

        Unlike ``from_name(expect_exact_match=False)``, it never records
        ``name`` as the controller's cluster name and never asserts on it, so
        it is safe on names a user typed.
        """
        if name is None:
            return None
        if name.startswith(common.SKY_SERVE_CONTROLLER_PREFIX):
            return cls.SKY_SERVE_CONTROLLER
        if name.startswith(common.JOB_CONTROLLER_PREFIX):
            return cls.JOBS_CONTROLLER
        return None

    @classmethod
    def from_type(cls, controller_type: str) -> Optional['Controllers']:
        """Get the controller by controller type.

        Returns:
            The controller if the controller type is valid.
            Otherwise, returns None.
        """
        for controller in cls:
            if controller.value.controller_type == controller_type:
                return controller
        return None


def get_controller_for_pool(pool: bool) -> Controllers:
    """Get the controller type."""
    if pool:
        return Controllers.JOBS_CONTROLLER
    return Controllers.SKY_SERVE_CONTROLLER


def high_availability_specified(cluster_name: Optional[str]) -> bool:
    """Check if the controller high availability is specified in user config.
    """
    controller = Controllers.from_name(cluster_name, expect_exact_match=False)
    if controller is None:
        return False

    if controller.value.controller_type == 'jobs':
        # pylint: disable-next=import-outside-toplevel
        from sky.jobs import utils as managed_job_utils
        if managed_job_utils.is_consolidation_mode():
            return True
    elif controller.value.controller_type == 'serve':
        # pylint: disable-next=import-outside-toplevel
        from sky.serve import serve_utils
        if serve_utils.is_consolidation_mode():
            return True

    if skypilot_config.loaded():
        return skypilot_config.get_nested((controller.value.controller_type,
                                           'controller', 'high_availability'),
                                          False)
    return False


# Install cli dependencies. Not using SkyPilot wheels because the wheel
# can be cleaned up by another process.
def _get_cloud_dependencies_installation_commands(
        controller: Controllers) -> List[str]:
    # We use <step>/<total> instead of strong formatting, as we need to update
    # the <total> at the end of the for loop, and python does not support
    # partial string formatting.
    prefix_str = ('[<step>/<total>] Check & install cloud dependencies '
                  'on controller: ')
    commands: List[str] = []
    # This is to make sure the shorter checking message does not have junk
    # characters from the previous message.
    empty_str = ' ' * 20

    # All python dependencies will be accumulated and then installed in one
    # command at the end. This is very fast if the packages are already
    # installed, so we don't check that.
    python_packages: Set[str] = set()

    step_prefix = prefix_str.replace('<step>', str(len(commands) + 1))
    # Wrap in braces to isolate the || in SKY_UV_INSTALL_CMD from
    # the outer && chain, preventing operator precedence issues.
    commands.append(f'echo -en "\\r{step_prefix}uv{empty_str}" && '
                    f'{{ {constants.SKY_UV_INSTALL_CMD} >/dev/null 2>&1; }} && '
                    f'{command_runner.ALIAS_SUDO_TO_EMPTY_FOR_ROOT_CMD}')

    enabled_compute_clouds = set(
        sky_check.get_cached_enabled_clouds_or_refresh(
            sky_cloud.CloudCapability.COMPUTE))
    enabled_storage_clouds = set(
        sky_check.get_cached_enabled_clouds_or_refresh(
            sky_cloud.CloudCapability.STORAGE))
    enabled_clouds = enabled_compute_clouds.union(enabled_storage_clouds)
    enabled_k8s_and_ssh = [
        repr(cloud)
        for cloud in enabled_clouds
        if isinstance(cloud, clouds.Kubernetes)
    ]
    k8s_and_ssh_label = ' and '.join(sorted(enabled_k8s_and_ssh))
    k8s_dependencies_installed = False

    for cloud in sorted(enabled_clouds, key=repr):
        cloud_python_dependencies: List[str] = copy.deepcopy(
            dependencies.extras_require[cloud.canonical_name()])

        if isinstance(cloud, clouds.Azure):
            # azure-cli cannot be normally installed by uv.
            # See comments in sky/skylet/constants.py.
            cloud_python_dependencies.remove(dependencies.AZURE_CLI)

            step_prefix = prefix_str.replace('<step>', str(len(commands) + 1))
            commands.append(
                f'echo -en "\\r{step_prefix}azure-cli{empty_str}" &&'
                f'{constants.SKY_UV_PIP_CMD} install --prerelease=allow '
                f'"{dependencies.AZURE_CLI}" > /dev/null 2>&1')
        elif isinstance(cloud, clouds.GCP):
            step_prefix = prefix_str.replace('<step>', str(len(commands) + 1))
            commands.append(f'echo -en "\\r{step_prefix}GCP SDK{empty_str}" &&'
                            f'{gcp.GOOGLE_SDK_INSTALLATION_COMMAND}')
            if clouds.cloud_in_iterable(clouds.Kubernetes(), enabled_clouds):
                # Install gke-gcloud-auth-plugin used for exec-auth with GKE.
                # We install the plugin here instead of the next elif branch
                # because gcloud is required to install the plugin, so the order
                # of command execution is critical.

                # We install plugin here regardless of whether exec-auth is
                # actually used as exec-auth may be used in the future.
                # TODO (kyuds): how to implement conservative installation?
                commands.append(
                    '(command -v gke-gcloud-auth-plugin &>/dev/null || '
                    '(gcloud components install gke-gcloud-auth-plugin --quiet &>/dev/null))')  # pylint: disable=line-too-long
        elif isinstance(cloud, clouds.Nebius):
            step_prefix = prefix_str.replace('<step>', str(len(commands) + 1))
            # Wrap in braces to isolate the || from the outer && chain.
            commands.append(
                f'echo -en "\\r{step_prefix}Nebius{empty_str}" && '
                '{ curl -sSL https://storage.eu-north1.nebius.cloud/cli/install.sh '  # pylint: disable=line-too-long
                '| sudo NEBIUS_INSTALL_FOLDER=/usr/local/bin bash &> /dev/null && '
                'nebius profile create --profile sky '
                '--endpoint api.nebius.cloud '
                '--service-account-file $HOME/.nebius/credentials.json '
                '&> /dev/null || echo "Unable to create Nebius profile."; }')
        elif (isinstance(cloud, clouds.Kubernetes) and
              not k8s_dependencies_installed):
            step_prefix = prefix_str.replace('<step>', str(len(commands) + 1))
            commands.append(
                f'echo -en "\\r{step_prefix}{k8s_and_ssh_label}{empty_str}" && '
                # Install k8s + skypilot dependencies
                'sudo bash -c "if '
                '! command -v curl &> /dev/null || '
                '! command -v socat &> /dev/null || '
                '! command -v nc &> /dev/null; '
                'then apt update &> /dev/null && '
                'apt install curl socat netcat-openbsd -y &> /dev/null; '
                'fi" && '
                # Install kubectl
                'ARCH=$(uname -m) && '
                'if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then '
                '  ARCH="arm64"; '
                'else '
                '  ARCH="amd64"; '
                'fi && '
                '(command -v kubectl &>/dev/null || '
                '(curl -s -LO "https://dl.k8s.io/release/v1.36.8'
                '/bin/linux/$ARCH/kubectl" && '
                'sudo install -o root -g root -m 0755 '
                'kubectl /usr/local/bin/kubectl)) && '
                f'echo -e \'#!/bin/bash\\nexport PATH="{kubernetes_constants.SKY_K8S_EXEC_AUTH_PATH}"\\nexec "$@"\' | sudo tee /usr/local/bin/{kubernetes_constants.SKY_K8S_EXEC_AUTH_WRAPPER} > /dev/null && '  # pylint: disable=line-too-long
                f'sudo chmod +x /usr/local/bin/{kubernetes_constants.SKY_K8S_EXEC_AUTH_WRAPPER}')  # pylint: disable=line-too-long
            k8s_dependencies_installed = True
        elif isinstance(cloud, clouds.Cudo):
            step_prefix = prefix_str.replace('<step>', str(len(commands) + 1))
            commands.append(
                f'echo -en "\\r{step_prefix}cudoctl{empty_str}" && '
                'wget https://download.cudo.org/compute/cudoctl-0.3.2-amd64.deb -O ~/cudoctl.deb > /dev/null 2>&1 && '  # pylint: disable=line-too-long
                'sudo dpkg -i ~/cudoctl.deb > /dev/null 2>&1')
        elif isinstance(cloud, clouds.IBM):
            if controller != Controllers.JOBS_CONTROLLER:
                # We only need IBM deps on the jobs controller.
                cloud_python_dependencies = []
        elif isinstance(cloud, clouds.Vast):
            step_prefix = prefix_str.replace('<step>', str(len(commands) + 1))
            # Wrap in braces to isolate the || from the outer && chain.
            commands.append(
                f'echo -en "\\r{step_prefix}Vast{empty_str}" && '
                '{ pip list | grep vastai_sdk > /dev/null 2>&1 || '
                'pip install "vastai_sdk>=0.1.12" > /dev/null 2>&1; }')

        python_packages.update(cloud_python_dependencies)

    storage_clouds = storage_lib.get_cached_enabled_storage_cloud_names_or_refresh()  # pylint: disable=line-too-long

    for sc in storage_clouds:
        if sc.lower() in constants.STORAGE_ONLY_CLOUDS:
            python_packages.update(dependencies.extras_require[sc.lower()])

    # Pin click<8.3.0: typer>=0.25.0 requires click>=8.2.1 with no upper
    # bound, which lets uv resolve click to 8.3.x. click 8.3.0+ breaks Ray
    # CLI on the controller via copy.deepcopy on Click's Sentinel values.
    # See https://github.com/ray-project/ray/issues/56747.
    python_packages.add('click<8.3.0')
    # shlex.quote, not "...": markers such as python_version>="3.10" carry
    # double quotes, which "..." would strip, leaving a requirement uv cannot
    # parse. One bad requirement fails the whole install below.
    packages_string = ' '.join(
        shlex.quote(package) for package in sorted(python_packages))
    step_prefix = prefix_str.replace('<step>', str(len(commands) + 1))
    commands.append(
        f'echo -en "\\r{step_prefix}cloud python packages{empty_str}" && '
        f'{constants.SKY_UV_PIP_CMD} install {packages_string} > /dev/null 2>&1'
    )

    total_commands = len(commands)
    finish_prefix = prefix_str.replace('[<step>/<total>] ', '  ')
    commands.append(f'echo -e "\\r{finish_prefix}done.{empty_str}"')

    commands = [
        command.replace('<total>', str(total_commands)) for command in commands
    ]
    return commands


def check_cluster_name_not_controller(
        cluster_name: Optional[str],
        operation_str: Optional[str] = None) -> None:
    """Errors out if the cluster name is a controller name.

    Raises:
      sky.exceptions.NotSupportedError: if the cluster name is a controller
        name, raise with an error message explaining 'operation_str' is not
        allowed.

    Returns:
      None, if the cluster name is not a controller name.
    """
    # Not from_name(expect_exact_match=False): on a mismatch it records the
    # name as the real controller's, in a process the server reuses across
    # requests, so a rejected name would become the next controller launched.
    controller = Controllers.from_prefix(cluster_name)
    if cluster_name is None or controller is None:
        return
    msg = controller.value.check_cluster_name_hint(cluster_name)
    if operation_str is not None:
        msg += f' {operation_str} is not allowed.'
    with ux_utils.print_exception_no_traceback():
        raise exceptions.NotSupportedError(msg)


# Internal only:
def download_and_stream_job_log(
        backend: 'cloud_vm_ray_backend.CloudVmRayBackend',
        handle: 'cloud_vm_ray_backend.CloudVmRayResourceHandle',
        local_dir: str,
        job_ids: Optional[List[str]] = None,
        on_downloaded: Optional[Callable[[str], None]] = None,
        stream_to_console: bool = True) -> Optional[str]:
    """Downloads and streams the latest job log.

    This function is only used by jobs controller and sky serve controller.

    Args:
        on_downloaded: Optional callback invoked with the local log path as
            soon as the log has been synced down, BEFORE the (potentially
            slow) re-streaming of the log into the controller log. The jobs
            controller uses this to persist ``local_log_file`` immediately so
            the dashboard can serve the job's logs without waiting for the
            full re-stream to finish.
        stream_to_console: Whether to re-print the downloaded log to stdout
            (i.e. into the controller log). When False, the log is only
            synced down and its local path returned; the synced copy remains
            the source for ``sky jobs logs`` and the dashboard.

    If the log cannot be fetched for any reason, return None.
    """
    os.makedirs(os.path.expanduser(local_dir), exist_ok=True)
    log_file = None
    try:
        log_dirs = backend.sync_down_logs(
            handle,
            # Download the log of the latest job.
            # The job_id for the managed job running on the cluster is not
            # necessarily 1, as it is possible that the worker node in a
            # multi-node cluster is preempted, and we recover the managed job
            # on the existing cluster, which leads to a larger job_id. Those
            # job_ids all represent the same logical managed job.
            job_ids=job_ids,
            local_dir=local_dir)
    except Exception as e:  # pylint: disable=broad-except
        # We want to avoid crashing the controller. sync_down_logs() is pretty
        # complicated and could crash in various places (creating remote
        # runners, executing remote code, decoding the payload, etc.). So, we
        # use a broad except and just return None.
        logger.info(
            f'Failed to download the logs: '
            f'{common_utils.format_exception(e)}',
            exc_info=True)
        return None

    if not log_dirs:
        logger.error('Failed to find the logs for the user program.')
        return None

    log_dir = list(log_dirs.values())[0]
    log_file = os.path.expanduser(os.path.join(log_dir, 'run.log'))

    # The log is now on local disk. Notify the caller immediately so it can
    # persist the path (e.g. local_log_file) before the slow re-stream below,
    # which can take minutes for multi-GB logs and would otherwise block the
    # dashboard from serving the logs.
    if on_downloaded is not None:
        on_downloaded(log_file)

    if not stream_to_console:
        return log_file

    # Print the logs to the console.
    # TODO(zhwu): refactor this into log_utils, along with the refactoring for
    # the log_lib.tail_logs.
    try:
        # newline='\n' so we split lines ONLY on '\n'. The default
        # universal-newline mode treats every '\r' as a line boundary, which
        # for carriage-return progress output (e.g. `aws s3 cp`'s in-place
        # "Completed X GiB ..." updates) explodes a multi-GB log into millions
        # of "lines" -- making this loop O(carriage-returns) (minutes for a
        # ~160MB log) and bloating the controller log accordingly. Splitting
        # only on '\n' keeps it O(real lines). We also drop the per-line
        # flush: stdout is block-buffered (~8KB), so a hard crash loses at
        # most the last buffer, not the whole copy -- and the authoritative
        # copy is the synced run.log on disk anyway. errors='replace' so a
        # stray invalid-UTF-8 byte in the user log can't abort the copy
        # mid-stream (matches log_lib's decode handling).
        with open(log_file,
                  'r',
                  encoding='utf-8',
                  newline='\n',
                  errors='replace') as f:
            # Stream the logs to the console without reading the whole file into
            # memory.
            start_streaming = False
            for line in f:
                if log_lib.LOG_FILE_START_STREAMING_AT in line:
                    start_streaming = True
                if start_streaming:
                    print(line, end='')
        # Flush once after the full copy instead of once per line.
        print(end='', flush=True)
    except FileNotFoundError:
        logger.error('Failed to find the logs for the user '
                     f'program at {log_file}.')
    except Exception as e:  # pylint: disable=broad-except
        logger.error(
            f'Failed to stream the logs for the user program at '
            f'{log_file}: {common_utils.format_exception(e)}',
            exc_info=True)

    return log_file


def shared_controller_vars_to_fill(
        controller: Controllers, remote_user_config_path: str,
        local_user_config: Dict[str, Any]) -> Dict[str, str]:
    if not local_user_config:
        local_user_config_path = None
    else:
        # Remove admin_policy from local_user_config so that it is not applied
        # again on the controller. This is required since admin_policy is not
        # installed on the controller.
        local_user_config.pop('admin_policy', None)
        # Remove allowed_contexts from local_user_config since the controller
        # may be running in a Kubernetes cluster with in-cluster auth and may
        # not have kubeconfig available to it. This is the typical case since
        # remote_identity default for Kubernetes is SERVICE_ACCOUNT.
        # TODO(romilb): We should check the cloud the controller is running on
        # before popping allowed_contexts. If it is not on Kubernetes,
        # we may be able to use allowed_contexts.
        local_user_config.pop('allowed_contexts', None)
        # Remove api_server config so that the controller does not try to use
        # a remote API server.
        local_user_config.pop('api_server', None)
        workspace = local_user_config.get('active_workspace')
        workspaces = local_user_config.get('workspaces') or {}
        if workspace is not None:
            # This config is replayed on recovery; pin the id, which an admin
            # policy may have set as a name, so it is never re-resolved as a
            # name another workspace may have taken since. The pool check
            # (serve_utils.get_pool_refusal) also relies on it being an id.
            local_user_config['active_workspace'] = (
                skypilot_config.resolve_workspace_ref(workspace, workspaces))
        if controller.value.controller_type == 'jobs':
            consolidated = is_jobs_consolidation_mode()
        else:
            consolidated = _is_consolidation_mode(pool=False)
        if not consolidated:
            # A dedicated controller may run an older wheel that rejects
            # workspace names. A consolidated one (same version as the server)
            # keeps them, so its config matches the server's and its requests
            # raise no override warning.
            for workspace_config in workspaces.values():
                if isinstance(workspace_config, dict):
                    workspace_config.pop('name', None)
        with tempfile.NamedTemporaryFile(
                delete=False,
                suffix=_LOCAL_SKYPILOT_CONFIG_PATH_SUFFIX) as temp_file:
            yaml_utils.dump_yaml(temp_file.name, dict(**local_user_config))
        local_user_config_path = temp_file.name

    vars_to_fill: Dict[str, Any] = controller_only_vars_to_fill(controller)
    vars_to_fill.update({
        'sky_activate_python_env': constants.ACTIVATE_SKY_REMOTE_PYTHON_ENV,
        'sky_python_cmd': constants.SKY_PYTHON_CMD,
        'local_user_config_path': local_user_config_path,
    })
    env_vars: Dict[str, Any] = {
        env.env_key: str(int(env.get())) for env in env_options.Options
    }
    env_vars.update({
        # Make sure the clusters launched by the controller are marked as
        # launched with a remote API server if the controller is launched
        # with a remote API server.
        constants.USING_REMOTE_API_SERVER_ENV_VAR: str(
            common_utils.get_using_remote_api_server()),
    })
    # Only set the SKYPILOT_CONFIG env var when we actually file_mount a
    # config to the controller (i.e. local_user_config was non-empty so
    # local_user_config_path is a real tempfile that gets rsynced/SSH'd to
    # remote_user_config_path on the controller). Previously this gated on
    # `skypilot_config.loaded()` (API server's own config), which can be True
    # even when local_user_config is empty — pointing the controller's
    # SKYPILOT_CONFIG env to a file that was never created and crashing it
    # with FileNotFoundError on startup.
    if local_user_config_path is not None:
        env_vars[
            skypilot_config.ENV_VAR_SKYPILOT_CONFIG] = remote_user_config_path
    vars_to_fill['controller_envs'].update(env_vars)
    return vars_to_fill


def build_env_export_cmds(envs: Dict[str, Any]) -> List[str]:
    """Builds shlex-quoted `export` lines for the controller run script.

    Used by the consolidation-mode path, which prepends these to the run script
    executed inside the API server process. shlex.quote (not repr()): repr() of
    a value containing ' and no " emits double quotes, inside which the shell
    expands $(...). str() guards a YAML-sourced numeric env value.
    """
    return [
        f'export {shlex.quote(str(k))}={shlex.quote(str(v))}'
        for k, v in envs.items()
    ]


def controller_only_vars_to_fill(controller: Controllers) -> Dict[str, str]:
    # Get plugins config and wheel file mounts/commands together to ensure
    # consistency between the uploaded wheel paths and installation commands.
    # Only upload plugins specified in remote_plugins.yaml - plugins in
    # plugins.yaml are intended for local API server use only.
    local_plugins_config_path = None
    plugin_wheel_file_mounts, plugins_wheel_install_commands = (
        plugin_utils.get_plugin_mounts_and_commands())
    if plugin_wheel_file_mounts and plugins_wheel_install_commands:
        local_plugins_config_path = (
            plugin_utils.get_filtered_plugins_config_path())
    vars_to_fill: Dict[str, Any] = {
        'sky_activate_python_env': constants.ACTIVATE_SKY_REMOTE_PYTHON_ENV,
        'cloud_dependencies_installation_commands':
            _get_cloud_dependencies_installation_commands(controller),
        # Plugin-related template variables
        'local_plugins_config_path': local_plugins_config_path,
        'remote_plugins_config_path': plugins.REMOTE_PLUGINS_CONFIG_PATH,
        'plugin_wheel_file_mounts': plugin_wheel_file_mounts,
        'plugins_wheel_install_commands': plugins_wheel_install_commands,
    }
    env_vars: Dict[str, Any] = {
        env.env_key: str(int(env.get())) for env in env_options.Options
    }
    env_vars.update({
        # Should not use $USER here, as that env var can be empty when
        # running in a container.
        constants.USER_ENV_VAR: common_utils.get_current_user_name(),
        constants.USER_ID_ENV_VAR: common_utils.get_user_hash(),
        # Skip cloud identity check to avoid the overhead.
        env_options.Options.SKIP_CLOUD_IDENTITY_CHECK.env_key: '1',
        # Disable minimize logging to get more details on the controller.
        env_options.Options.MINIMIZE_LOGGING.env_key: '0',
        constants.IS_SKYPILOT_SERVE_CONTROLLER:
            ('true'
             if controller == Controllers.SKY_SERVE_CONTROLLER else 'false'),
    })
    override_concurrent_launches = os.environ.get(
        constants.SERVE_OVERRIDE_CONCURRENT_LAUNCHES, None)
    if override_concurrent_launches is not None:
        env_vars[constants.SERVE_OVERRIDE_CONCURRENT_LAUNCHES] = str(
            int(override_concurrent_launches))
    # Forward the client's usage run id so the controller (and the worker
    # clusters it provisions) report heartbeats under the same run id as
    # the originating launch operation. Without this, in consolidation mode
    # the controller process would fall back to its own
    # usage_lib.messages.usage singleton, which is shared across all jobs
    # served by that process and so cannot distinguish between them.
    client_usage_run_id = os.environ.get(usage_constants.USAGE_RUN_ID_ENV_VAR)
    if client_usage_run_id is not None:
        env_vars[usage_constants.USAGE_RUN_ID_ENV_VAR] = client_usage_run_id
    vars_to_fill['controller_envs'] = env_vars
    return vars_to_fill


def get_controller_resources(
    controller: Controllers,
    task_resources: Iterable['resources.Resources'],
) -> Set['resources.Resources']:
    """Read the skypilot config and setup the controller resources.

    Returns:
        A set of controller resources that will be used to launch the
        controller. All fields are the same except for the cloud. If no
        controller exists and the controller resources has no cloud
        specified, the controller will be launched on one of the clouds
        of the task resources for better connectivity.
    """
    controller_resources_config_copied: Dict[str, Any] = copy.copy(
        controller.value.default_resources_config)
    if skypilot_config.loaded():
        # Override the controller resources with the ones specified in the
        # config.
        custom_controller_resources_config = skypilot_config.get_nested(
            (controller.value.controller_type, 'controller', 'resources'), None)
        if custom_controller_resources_config is not None:
            controller_resources_config_copied.update(
                custom_controller_resources_config)
        # Compatibility with the old way of specifying the controller autostop
        # config. TODO(cooperc): Remove this before 0.12.0.
        custom_controller_autostop_config = skypilot_config.get_nested(
            (controller.value.controller_type, 'controller', 'autostop'), None)
        if custom_controller_autostop_config is not None:
            logger.warning(
                f'{colorama.Fore.YELLOW}Warning: Config value '
                f'`{controller.value.controller_type}.controller.autostop` '
                'is deprecated. Please use '
                f'`{controller.value.controller_type}.controller.resources.'
                f'autostop` instead.{colorama.Style.RESET_ALL}')
            # Only set the autostop config if it is not already specified.
            if controller_resources_config_copied.get('autostop') is None:
                controller_resources_config_copied['autostop'] = (
                    custom_controller_autostop_config)
            else:
                logger.warning(f'{colorama.Fore.YELLOW}Ignoring the old '
                               'config, since it is already specified in '
                               f'resources.{colorama.Style.RESET_ALL}')
    # Set the default autostop config for the controller, if not already
    # specified.
    if controller_resources_config_copied.get('autostop') is None:
        controller_resources_config_copied['autostop'] = (
            controller.value.default_autostop_config)

    try:
        controller_resources = resources.Resources.from_yaml_config(
            controller_resources_config_copied)
    except ValueError as e:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                CONTROLLER_RESOURCES_NOT_VALID_MESSAGE.format(
                    controller_type=controller.value.controller_type,
                    err=common_utils.format_exception(
                        e, use_bracket=True)).capitalize()) from e
    # TODO(tian): Support multiple resources for the controller. One blocker
    # here is the semantic if controller resources use `ordered` and we want
    # to override it with multiple cloud from task resources.
    if len(controller_resources) != 1:
        with ux_utils.print_exception_no_traceback():
            raise ValueError(
                CONTROLLER_RESOURCES_NOT_VALID_MESSAGE.format(
                    controller_type=controller.value.controller_type,
                    err=f'Expected exactly one resource, got '
                    f'{len(controller_resources)} resources: '
                    f'{controller_resources}').capitalize())
    controller_resources_to_use: resources.Resources = list(
        controller_resources)[0]

    controller_handle = global_user_state.get_handle_from_cluster_name(
        controller.value.cluster_name)
    if controller_handle is not None:
        if controller_handle is not None:
            # Use the existing resources, but override the autostop config with
            # the one currently specified in the config.
            controller_resources_to_use = (
                controller_handle.launched_resources.copy(
                    autostop=controller_resources_config_copied.get('autostop'))
            )

    # If the controller and replicas are from the same cloud (and region/zone),
    # it should provide better connectivity. We will let the controller choose
    # from the clouds (and regions/zones) of the resources if the user does not
    # specify the cloud (and region/zone) for the controller.

    requested_clouds_with_region_zone: Dict[str, Dict[Optional[str],
                                                      Set[Optional[str]]]] = {}
    for resource in task_resources:
        if resource.cloud is not None:
            cloud_name = str(resource.cloud)
            if cloud_name not in requested_clouds_with_region_zone:
                try:
                    resource.cloud.check_features_are_supported(
                        resources.Resources(),
                        {clouds.CloudImplementationFeatures.HOST_CONTROLLERS})
                except exceptions.NotSupportedError:
                    # Skip the cloud if it does not support hosting controllers.
                    continue
                requested_clouds_with_region_zone[cloud_name] = {}
            if resource.region is None:
                # If one of the resource.region is None, this could represent
                # that the user is unsure about which region the resource is
                # hosted in. In this case, we allow any region for this cloud.
                requested_clouds_with_region_zone[cloud_name] = {None: {None}}
            elif None not in requested_clouds_with_region_zone[cloud_name]:
                if resource.region not in requested_clouds_with_region_zone[
                        cloud_name]:
                    requested_clouds_with_region_zone[cloud_name][
                        resource.region] = set()
                # If one of the resource.zone is None, allow any zone in the
                # region.
                if resource.zone is None:
                    requested_clouds_with_region_zone[cloud_name][
                        resource.region] = {None}
                elif None not in requested_clouds_with_region_zone[cloud_name][
                        resource.region]:
                    requested_clouds_with_region_zone[cloud_name][
                        resource.region].add(resource.zone)
        else:
            # if one of the resource.cloud is None, this could represent user
            # does not know which cloud is best for the specified resources.
            # For example:
            #   resources:
            #     - accelerators: L4     # Both available on AWS and GCP
            #     - cloud: runpod
            #       accelerators: A40
            # In this case, we allow the controller to be launched on any cloud.
            requested_clouds_with_region_zone.clear()
            break

    # Extract filtering criteria from the controller resources specified by the
    # user.
    controller_cloud = str(
        controller_resources_to_use.cloud
    ) if controller_resources_to_use.cloud is not None else None
    controller_region = controller_resources_to_use.region
    controller_zone = controller_resources_to_use.zone

    # Filter clouds if controller_resources_to_use.cloud is specified.
    filtered_clouds: Set[str] = {controller_cloud
                                } if controller_cloud is not None else set(
                                    requested_clouds_with_region_zone.keys())

    # Filter regions and zones and construct the result.
    result: Set[resources.Resources] = set()
    for cloud_name in filtered_clouds:
        regions = requested_clouds_with_region_zone.get(cloud_name,
                                                        {None: {None}})

        # Filter regions if controller_resources_to_use.region is specified.
        filtered_regions: Set[Optional[str]] = ({
            controller_region
        } if controller_region is not None else set(regions.keys()))

        for region in filtered_regions:
            zones = regions.get(region, {None})

            # Filter zones if controller_resources_to_use.zone is specified.
            filtered_zones: Set[Optional[str]] = ({
                controller_zone
            } if controller_zone is not None else set(zones))

            # Create combinations of cloud, region, and zone.
            for zone in filtered_zones:
                resource_copy = controller_resources_to_use.copy(
                    cloud=registry.CLOUD_REGISTRY.from_str(cloud_name),
                    region=region,
                    zone=zone)
                result.add(resource_copy)

    if not result:
        return {controller_resources_to_use}
    return result


def get_controller_mem_size_gb() -> float:
    try:
        with open(os.path.expanduser(constants.CONTROLLER_K8S_MEMORY_FILE),
                  'r',
                  encoding='utf-8') as f:
            return float(f.read())
    except FileNotFoundError:
        pass
    return common_utils.get_mem_size_gb()


def _setup_proxy_command_on_controller(
        controller_launched_cloud: 'clouds.Cloud',
        user_config: Dict[str, Any]) -> config_utils.Config:
    """Sets up proxy command on the controller.

    This function should be called on the controller (remote cluster), which
    has the `~/.sky/sky_ray.yaml` file.
    """
    # Look up the contents of the already loaded configs via the
    # 'skypilot_config' module. Don't simply read the on-disk file as
    # it may have changed since this process started.
    #
    # Set any proxy command to None, because the controller would've
    # been launched behind the proxy, and in general any nodes we
    # launch may not have or need the proxy setup. (If the controller
    # needs to launch mew clusters in another region/VPC, the user
    # should properly set up VPC peering, which will allow the
    # cross-region/VPC communication. The proxy command is orthogonal
    # to this scenario.)
    #
    # This file will be uploaded to the controller node and will be
    # used throughout the managed job's / service's recovery attempts
    # (i.e., if it relaunches due to preemption, we make sure the
    # same config is used).
    #
    # NOTE: suppose that we have a controller in old VPC, then user
    # changes 'vpc_name' in the config and does a 'job launch' /
    # 'serve up'. In general, the old controller may not successfully
    # launch the job in the new VPC. This happens if the two VPCs don't
    # have peering set up. Like other places in the code, we assume
    # properly setting up networking is user's responsibilities.
    # TODO(zongheng): consider adding a basic check that checks
    # controller VPC (or name) == the managed job's / service's VPC
    # (or name). It may not be a sufficient check (as it's always
    # possible that peering is not set up), but it may catch some
    # obvious errors.
    config = config_utils.Config.from_dict(user_config)
    proxy_command_key = (str(controller_launched_cloud).lower(),
                         'ssh_proxy_command')
    ssh_proxy_command = skypilot_config.get_effective_region_config(
        cloud=str(controller_launched_cloud).lower(),
        region=None,
        keys=('ssh_proxy_command',),
        default_value=None)
    if isinstance(ssh_proxy_command, str):
        config.set_nested(proxy_command_key, None)
    elif isinstance(ssh_proxy_command, dict):
        # Instead of removing the key, we set the value to empty string
        # so that the controller will only try the regions specified by
        # the keys.
        ssh_proxy_command = {k: None for k in ssh_proxy_command}
        config.set_nested(proxy_command_key, ssh_proxy_command)

    return config


def replace_skypilot_config_path_in_file_mounts(
        cloud: 'clouds.Cloud', file_mounts: Optional[Dict[str, str]]):
    """Replaces the SkyPilot config path in file mounts with the real path."""
    # TODO(zhwu): This function can be moved to `backend_utils` once we have
    # more predefined file mounts that needs to be replaced after the cluster
    # is provisioned, e.g., we may need to decide which cloud to create a bucket
    # to be mounted to the cluster based on the cloud the cluster is actually
    # launched on (after failover).
    if file_mounts is None:
        return
    replaced = False
    for remote_path, local_path in list(file_mounts.items()):
        if local_path is None:
            del file_mounts[remote_path]
            continue
        if local_path.endswith(_LOCAL_SKYPILOT_CONFIG_PATH_SUFFIX):
            with tempfile.NamedTemporaryFile('w', delete=False) as f:
                user_config = yaml_utils.read_yaml(local_path)
                config = _setup_proxy_command_on_controller(cloud, user_config)
                yaml_utils.dump_yaml(f.name, dict(**config))
                file_mounts[remote_path] = f.name
                replaced = True
    if replaced:
        logger.debug(f'Replaced {_LOCAL_SKYPILOT_CONFIG_PATH_SUFFIX} '
                     f'with the real path in file mounts: {file_mounts}')


def _generate_run_uuid() -> str:
    """Generates a unique run id for the job."""
    return common_utils.base36_encode(uuid.uuid4().hex)[:8]


def translate_local_file_mounts_to_two_hop(
        task: 'task_lib.Task') -> Dict[str, str]:
    """Translates local->VM mounts into two-hop file mounts.

    This strategy will upload the local files to the controller first, using a
    normal rsync as part of sky.launch() for the controller. Then, when the
    controller launches the task, it will also use local file_mounts from the
    destination path of the first hop.

    Local machine/API server        Controller              Job cluster
    ------------------------  -----------------------  --------------------
    |      local path  ----|--|-> controller path --|--|-> job dst path   |
    ------------------------  -----------------------  --------------------

    Returns:
        A dict mapping from controller file mount path to local file mount path
          for the first hop. The task is updated in-place to do the second hop.
    """
    first_hop_file_mounts = {}
    second_hop_file_mounts = {}

    run_id = _generate_run_uuid()
    base_tmp_dir = os.path.join(constants.FILE_MOUNTS_CONTROLLER_TMP_BASE_PATH,
                                run_id)

    # Use a simple counter to create unique paths within the base_tmp_dir for
    # each mount.
    file_mount_id = 0

    file_mounts_to_translate = task.file_mounts or {}
    if task.workdir is not None and isinstance(task.workdir, str):
        file_mounts_to_translate[constants.SKY_REMOTE_WORKDIR] = task.workdir
        task.workdir = None

    for job_cluster_path, local_path in file_mounts_to_translate.items():
        if data_utils.is_cloud_store_url(
                local_path) or data_utils.is_cloud_store_url(job_cluster_path):
            raise exceptions.NotSupportedError(
                'Cloud-based file_mounts are specified, but no cloud storage '
                'is available. Please specify local file_mounts only.')

        controller_path = os.path.join(base_tmp_dir, f'{file_mount_id}')
        file_mount_id += 1
        first_hop_file_mounts[controller_path] = local_path
        second_hop_file_mounts[job_cluster_path] = controller_path

    # Use set_file_mounts to override existing file mounts, if they exist.
    task.set_file_mounts(second_hop_file_mounts)

    # Return the first hop info so that it can be added to the jobs-controller
    # YAML.
    return first_hop_file_mounts


def _workspace_bucket_segment(workspace_name: str) -> str:
    """Map a workspace name to a single, collision-free bucket key segment.

    Names that match ``WORKSPACE_NAME_VALID_REGEX`` are used as-is. Older
    workspaces may predate that rule (e.g. ``Research`` or ``ml/prod``) and
    must keep working, so their names map to ``<slug>.<hash>``: a readable
    slug plus a hash of the exact name. ``.`` never appears in a valid name,
    so a mapped name cannot collide with a valid one, and the hash keeps
    names that share a slug (``Research`` / ``RESEARCH``) apart.

    The mapping is part of the bucket layout that IAM policies refer to, so
    it must not change.
    """
    if re.fullmatch(constants.WORKSPACE_NAME_VALID_REGEX, workspace_name):
        return workspace_name
    slug = re.sub(r'[^a-z0-9-]+', '-', workspace_name.lower()).strip('-')
    slug = slug[:_WORKSPACE_BUCKET_SLUG_MAX_LENGTH].strip('-') or 'ws'
    digest = hashlib.sha256(workspace_name.encode('utf-8')).hexdigest()
    return f'{slug}.{digest[:_WORKSPACE_BUCKET_HASH_LENGTH]}'


def _shared_bucket_workspace_prefix(config_sub_path: Optional[str],
                                    workspace_name: str) -> str:
    """Prefix a shared-bucket object key with the active workspace.

    Keys land under ``workspaces/<segment>/`` so bucket IAM can enforce
    RBAC; see ``_workspace_bucket_segment`` for how the workspace name maps
    to ``<segment>``. ``config_sub_path`` is the path already present on
    ``jobs.bucket`` or ``serve.bucket``.
    """
    workspace_prefix = constants.FILE_MOUNTS_WORKSPACE_SUBPATH.format(
        workspace=_workspace_bucket_segment(workspace_name))
    if not config_sub_path:
        return workspace_prefix
    return os.path.join(config_sub_path, workspace_prefix).strip('/')


# (maybe translate local file mounts) and (sync up)
def maybe_translate_local_file_mounts_and_sync_up(task: 'task_lib.Task',
                                                  task_type: str) -> None:
    """Translates local->VM mounts into Storage->VM, then syncs up any Storage.

    Eagerly syncing up local->Storage ensures Storage->VM would work at task
    launch time.

    If there are no local source paths to be translated, this function would
    still sync up any storage mounts with local source paths (which do not
    undergo translation).

    When jobs.bucket or serve.bucket is not specified, an intermediate storage
    dedicated for the job is created for the workdir and local file mounts and
    the storage is deleted when the job finishes. We don't share the storage
    between jobs, because jobs might have different resources requirements, and
    sharing storage between jobs may cause egress costs or slower transfer
    speeds.

    When jobs.bucket or serve.bucket is set, objects are stored under
    ``workspaces/<active-workspace>/`` so bucket IAM can enforce RBAC.
    """

    # ================================================================
    # Translate the workdir and local file mounts to cloud file mounts.
    # ================================================================

    def _sub_path_join(sub_path: Optional[str], path: str) -> str:
        if sub_path is None:
            return path
        return os.path.join(sub_path, path).strip('/')

    # We use uuid to generate a unique run id for the job, so that the bucket/
    # subdirectory name is unique across different jobs/services.
    run_id = _generate_run_uuid()
    user_hash = common_utils.get_user_hash()
    original_file_mounts = task.file_mounts if task.file_mounts else {}
    original_storage_mounts = task.storage_mounts if task.storage_mounts else {}

    copy_mounts = task.get_local_to_remote_file_mounts()
    if copy_mounts is None:
        copy_mounts = {}

    has_local_source_paths_file_mounts = bool(copy_mounts)
    has_local_source_paths_workdir = (task.workdir is not None and
                                      isinstance(task.workdir, str))

    msg = None
    if has_local_source_paths_workdir and has_local_source_paths_file_mounts:
        msg = 'workdir and file_mounts with local source paths'
    elif has_local_source_paths_file_mounts:
        msg = 'file_mounts with local source paths'
    elif has_local_source_paths_workdir:
        msg = 'workdir'
    if msg:
        logger.info(
            ux_utils.starting_message(f'Translating {msg} to '
                                      'SkyPilot Storage...'))
        rich_utils.force_update_status(
            ux_utils.spinner_message(
                f'Translating {msg} to SkyPilot Storage...'))

    # Get the bucket name for the workdir and file mounts,
    # we store all these files in same bucket from config.
    bucket_wth_prefix = skypilot_config.get_nested((task_type, 'bucket'), None)
    store_kwargs: Dict[str, Any] = {}
    if bucket_wth_prefix is None:
        store_type = sub_path = None
        storage_account_name = region = None
        if len(user_hash) > 16:
            user_hash = hashlib.sha256(user_hash.encode()).hexdigest()[:16]
        bucket_template = constants.FILE_MOUNTS_BUCKET_NAME
        username_limit = 63 - len(
            bucket_template.format(username='', user_hash=user_hash, id=run_id))
        staging_username = common_utils.get_cleaned_username()
        staging_username = staging_username[:username_limit].rstrip('-')
        bucket_name = bucket_template.format(username=staging_username,
                                             user_hash=user_hash,
                                             id=run_id)
    else:
        (store_type, bucket_name, sub_path, storage_account_name, region) = (
            storage_lib.StoreType.get_fields_from_store_url(bucket_wth_prefix))
        cloud_str = store_type.to_cloud()
        if (cloud_str not in storage_lib.
                get_cached_enabled_storage_cloud_names_or_refresh()):
            with ux_utils.print_exception_no_traceback():
                raise ValueError(
                    f'`{task_type}.bucket` is specified in SkyPilot config '
                    f'with {bucket_wth_prefix}, but {cloud_str} is not '
                    'enabled. Please avoid specifying the bucket or enable the '
                    f'cloud by: sky check {cloud_str}')

        if storage_account_name is not None:
            store_kwargs['storage_account_name'] = storage_account_name
        if region is not None:
            store_kwargs['region'] = region
        # Scope the shared bucket by workspace so bucket IAM can enforce RBAC.
        sub_path = _shared_bucket_workspace_prefix(
            sub_path, skypilot_config.get_active_workspace())

    # Step 1: Translate the workdir to SkyPilot storage.
    new_storage_mounts = {}
    if task.workdir is not None and isinstance(task.workdir, str):
        workdir = task.workdir
        task.workdir = None
        if (constants.SKY_REMOTE_WORKDIR in original_file_mounts or
                constants.SKY_REMOTE_WORKDIR in original_storage_mounts):
            raise ValueError(
                f'Cannot mount {constants.SKY_REMOTE_WORKDIR} as both the '
                'workdir and file_mounts contains it as the target.')
        bucket_sub_path = _sub_path_join(
            sub_path,
            constants.FILE_MOUNTS_WORKDIR_SUBPATH.format(run_id=run_id))
        stores = None
        if store_type is not None:
            stores = [store_type]

        storage_obj = storage_lib.Storage(
            name=bucket_name,
            source=workdir,
            persistent=False,
            mode=storage_lib.StorageMode.COPY,
            stores=stores,
            # Set `_is_sky_managed` to False when `bucket_with_prefix` is
            # specified, so that the storage is not deleted when job finishes,
            # but only the sub path is deleted.
            _is_sky_managed=bucket_wth_prefix is None,
            _bucket_sub_path=bucket_sub_path)
        new_storage_mounts[constants.SKY_REMOTE_WORKDIR] = storage_obj
        # Check of the existence of the workdir in file_mounts is done in
        # the task construction.
        logger.info(f'  {colorama.Style.DIM}Workdir: {workdir!r} '
                    f'-> storage: {bucket_name!r}.{colorama.Style.RESET_ALL}')

    # Step 2: Translate the local file mounts with folder in src to SkyPilot
    # storage.
    # TODO(zhwu): Optimize this by:
    # 1. Use the same bucket for all the mounts.
    # 2. When the src is the same, use the same bucket.
    copy_mounts_with_file_in_src = {}
    for i, (dst, src) in enumerate(copy_mounts.items()):
        assert task.file_mounts is not None
        task.file_mounts.pop(dst)
        if os.path.isfile(os.path.abspath(os.path.expanduser(src))):
            copy_mounts_with_file_in_src[dst] = src
            continue
        bucket_sub_path = _sub_path_join(
            sub_path, constants.FILE_MOUNTS_SUBPATH.format(i=i, run_id=run_id))
        stores = None
        if store_type is not None:
            stores = [store_type]
        storage_obj = storage_lib.Storage(name=bucket_name,
                                          source=src,
                                          persistent=False,
                                          mode=storage_lib.StorageMode.COPY,
                                          stores=stores,
                                          _is_sky_managed=not bucket_wth_prefix,
                                          _bucket_sub_path=bucket_sub_path)
        new_storage_mounts[dst] = storage_obj
        logger.info(f'  {colorama.Style.DIM}Folder : {src!r} '
                    f'-> storage: {bucket_name!r}.{colorama.Style.RESET_ALL}')

    # Step 3: Translate local file mounts with file in src to SkyPilot storage.
    # Hard link the files in src to a temporary directory, and upload folder.
    file_mounts_tmp_subpath = _sub_path_join(
        sub_path, constants.FILE_MOUNTS_TMP_SUBPATH.format(run_id=run_id))
    base_tmp_dir = bs.get_blob_storage().file_mounts_tmp_dir()
    os.makedirs(base_tmp_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base_tmp_dir) as temp_path:
        local_fm_path = os.path.join(
            temp_path, constants.FILE_MOUNTS_LOCAL_TMP_DIR.format(id=run_id))
        os.makedirs(local_fm_path, exist_ok=True)
        file_mount_remote_tmp_dir = constants.FILE_MOUNTS_REMOTE_TMP_DIR.format(
            task_type)
        if copy_mounts_with_file_in_src:
            src_to_file_id = {}
            for i, src in enumerate(set(copy_mounts_with_file_in_src.values())):
                src_to_file_id[src] = i
                os.link(os.path.abspath(os.path.expanduser(src)),
                        os.path.join(local_fm_path, f'file-{i}'))
            stores = None
            if store_type is not None:
                stores = [store_type]
            storage_obj = storage_lib.Storage(
                name=bucket_name,
                source=local_fm_path,
                persistent=False,
                mode=storage_lib.DEFAULT_STORAGE_MODE,
                stores=stores,
                _is_sky_managed=not bucket_wth_prefix,
                _bucket_sub_path=file_mounts_tmp_subpath)

            new_storage_mounts[file_mount_remote_tmp_dir] = storage_obj
            if file_mount_remote_tmp_dir in original_storage_mounts:
                with ux_utils.print_exception_no_traceback():
                    raise ValueError(
                        'Failed to translate file mounts, due to the default '
                        f'destination {file_mount_remote_tmp_dir} '
                        'being taken.')
            sources = list(src_to_file_id.keys())
            sources_str = '\n    '.join(sources)
            logger.info(f'  {colorama.Style.DIM}Files (listed below) '
                        f' -> storage: {bucket_name}:'
                        f'\n    {sources_str}{colorama.Style.RESET_ALL}')

        rich_utils.force_update_status(
            ux_utils.spinner_message(
                'Uploading translated local files/folders'))
        task.update_storage_mounts(new_storage_mounts)

        # Step 4: Upload storage from sources
        # Upload the local source to a bucket. The task will not be executed
        # locally, so we need to upload the files/folders to the bucket manually
        # here before sending the task to the remote jobs controller.  This will
        # also upload any storage mounts that are not translated.  After
        # sync_storage_mounts, we will also have file_mounts in the task, but
        # these aren't used since the storage_mounts for the same paths take
        # precedence.
        if task.storage_mounts:
            # There may be existing (non-translated) storage mounts, so log this
            # whenever task.storage_mounts is non-empty.
            rich_utils.force_update_status(
                ux_utils.spinner_message(
                    'Uploading local sources to storage[/]  '
                    '[dim]View storages: sky storage ls'))
        try:
            task.sync_storage_mounts()
        except (ValueError, exceptions.NoCloudAccessError) as e:
            if 'No enabled cloud for storage' in str(e) or isinstance(
                    e, exceptions.NoCloudAccessError):
                data_src = None
                if has_local_source_paths_file_mounts:
                    data_src = 'file_mounts'
                if has_local_source_paths_workdir:
                    if data_src:
                        data_src += ' and workdir'
                    else:
                        data_src = 'workdir'
                store_enabled_clouds = ', '.join(
                    storage_lib.STORE_ENABLED_CLOUDS)
                with ux_utils.print_exception_no_traceback():
                    raise exceptions.NotSupportedError(
                        f'Unable to use {data_src} - no cloud with object '
                        'store support is enabled. Please enable at least one '
                        'cloud with object store support '
                        f'({store_enabled_clouds}) by running `sky check`, or '
                        f'remove {data_src} from your task.'
                        '\nHint: If you do not have any cloud access, you may '
                        'still download data and code over the network using '
                        'curl or other tools in the `setup` section of the '
                        'task.') from None
            raise

    # Step 5: Add the file download into the file mounts, such as
    #  /original-dst: s3://spot-fm-file-only-bucket-name/file-0
    new_file_mounts = {}
    if copy_mounts_with_file_in_src:
        # file_mount_remote_tmp_dir will only exist when there are files in
        # the src for copy mounts.
        storage_obj = task.storage_mounts[file_mount_remote_tmp_dir]
        assert storage_obj.stores, (storage_obj.__dict__, task.to_yaml_config())
        curr_store_type = list(storage_obj.stores.keys())[0]
        store_object = storage_obj.stores[curr_store_type]
        assert store_object is not None, (storage_obj.__dict__,
                                          task.to_yaml_config())
        bucket_url = storage_lib.StoreType.get_endpoint_url(
            store_object, bucket_name)
        bucket_url += f'/{file_mounts_tmp_subpath}'
        for dst, src in copy_mounts_with_file_in_src.items():
            file_id = src_to_file_id[src]
            new_file_mounts[dst] = bucket_url + f'/file-{file_id}'
    task.update_file_mounts(new_file_mounts)

    # Step 6: Replace the source field that is local path in all storage_mounts
    # with bucket URI and remove the name field.
    for storage_obj in task.storage_mounts.values():
        if (storage_obj.source is not None and
                not data_utils.is_cloud_store_url(storage_obj.source)):
            # Need to replace the local path with bucket URI, and remove the
            # name field, so that the storage mount can work on the jobs
            # controller.
            store_types = list(storage_obj.stores.keys())
            assert len(store_types) == 1, (
                'We only support one store type for now.', storage_obj.stores)
            curr_store_type = store_types[0]
            store_object = storage_obj.stores[curr_store_type]
            assert store_object is not None and storage_obj.name is not None, (
                store_object, storage_obj.name)
            storage_obj.source = storage_lib.StoreType.get_endpoint_url(
                store_object, storage_obj.name)
            storage_obj.force_delete = True

    # Step 7: Convert all `MOUNT` mode storages which don't specify a source
    # to specifying a source. If the source is specified with a local path,
    # it was handled in step 6.
    updated_mount_storages = {}
    for storage_path, storage_obj in task.storage_mounts.items():
        if (storage_obj.mode in storage_lib.MOUNTABLE_STORAGE_MODES and
                not storage_obj.source):
            # Construct source URL with first store type and storage name
            # E.g., s3://my-storage-name
            store_types = list(storage_obj.stores.keys())
            assert len(store_types) == 1, (
                'We only support one store type for now.', storage_obj.stores)
            curr_store_type = store_types[0]
            store_object = storage_obj.stores[curr_store_type]
            assert store_object is not None and storage_obj.name is not None, (
                store_object, storage_obj.name)
            source = storage_lib.StoreType.get_endpoint_url(
                store_object, storage_obj.name)
            assert store_object is not None and storage_obj.name is not None, (
                store_object, storage_obj.name)
            new_storage = storage_lib.Storage.from_yaml_config({
                'source': source,
                'persistent': storage_obj.persistent,
                'mode': storage_obj.mode.value,
                # We enable force delete to allow the controller to delete
                # the object store in case persistent is set to False.
                '_force_delete': True
            })
            updated_mount_storages[storage_path] = new_storage
    task.update_storage_mounts(updated_mount_storages)
    if msg:
        logger.info(ux_utils.finishing_message('Uploaded local files/folders.'))


# ======================= Resources Management Functions =======================

# Monitoring process for service is 512MB. This is based on an old
# estimation but we keep it here for now.
# TODO(tian): Remeasure this.
SERVE_MONITORING_MEMORY_MB = 512
# The resource consumption ratio of service launch to serve down.
SERVE_LAUNCH_RATIO = 2.0

# The _RESOURCES_LOCK should be held whenever we are checking the parallelism
# control or updating the schedule_state of any job or service. Any code that
# takes this lock must conclude by calling maybe_schedule_next_jobs.
_RESOURCES_LOCK = '~/.sky/locks/controller_resources.lock'

# keep 2GB reserved after the controllers
MAXIMUM_CONTROLLER_RESERVED_MEMORY_MB = 2048

# NOTE: In the current implementation, we only consider the memory
# The ratio of resources consumption for managed jobs and pool/serve.
# This measures pool_resources / jobs_resources. If 2 GB memory is allocated to
# jobs, then 2 * POOL_JOBS_RESOURCES_RATIO GB memory is allocated to pool/serve.
POOL_JOBS_RESOURCES_RATIO = 1
# Number of ongoing launches launches allowed per worker. Can probably be
# increased a bit to around 16 but keeping it lower to just to be safe
LAUNCHES_PER_WORKER = 8
# Number of ongoing launches allowed per service. Can probably be increased
# a bit as well.
LAUNCHES_PER_SERVICE = 4

# Based on testing, each worker takes around 200-300MB memory. Keeping it
# higher to be safe.
JOB_WORKER_MEMORY_MB = 400
# this can probably be increased to around 300-400 but keeping it lower to just
# to be safe
MAX_JOBS_PER_WORKER = 200
# Maximum number of controllers that can be running. Hard to handle more than
# 512 launches at once.
MAX_CONTROLLERS = 512 // LAUNCHES_PER_WORKER
# Limit the number of jobs that can be running at once on the entire jobs
# controller cluster. It's hard to handle cancellation of more than 2000 jobs at
# once.
# TODO(cooperc): Once we eliminate static bottlenecks (e.g. sqlite), remove this
# hardcoded max limit.
MAX_TOTAL_RUNNING_JOBS = 2000
# The controllers count the jobs they hold against MAX_TOTAL_RUNNING_JOBS in
# cost units, so a job that is cheaper to run can count for less than a full
# job. A job costs JOB_COST_UNITS until a launch brings its cluster up, and
# then whatever the cluster's runtime reports (see sky.jobs.runtime.cost_units);
# a runtime reporting JOB_COST_UNITS // 5 lets five such jobs run in the place
# of one. Integers keep the cap arithmetic exact, and the large unit leaves
# room for fine-grained costs.
JOB_COST_UNITS = 1_000_000

# In consolidation mode, cap the fraction of available memory (after
# controller reservation) that server workers can consume. The remainder is
# reserved for service/job controllers so that both workers and services
# scale with system memory. Without this cap, short workers grow linearly
# with memory and consume nearly all of it, leaving a roughly fixed number
# of services regardless of system memory size.
_CONSOLIDATION_WORKER_MEMORY_FRACTION = 0.7


def _controller_headroom_mb(reserve_extra_for_pool: bool) -> float:
    """Memory kept free on top of whatever the controllers themselves use."""
    headroom = float(MAXIMUM_CONTROLLER_RESERVED_MEMORY_MB)
    if reserve_extra_for_pool:
        headroom *= (1. + POOL_JOBS_RESOURCES_RATIO)
    return headroom


def _consolidation_worker_reserved_mb(reserve_extra_for_pool: bool) -> float:
    """Headroom plus the share set aside for the in-process controllers.

    Scales with system memory, so a machine that can run more concurrent jobs
    also holds back more memory for their controller processes. Below
    MIN_AVAIL_MB the controller share is skipped so workers get everything.
    """
    headroom = _controller_headroom_mb(reserve_extra_for_pool)
    total_memory_mb = common_utils.get_mem_size_gb() * 1024 - headroom
    min_avail_mb = (server_constants.MIN_AVAIL_MEM_GB_CONSOLIDATION_MODE * 1024)
    controllers_reserved = min(
        total_memory_mb * (1 - _CONSOLIDATION_WORKER_MEMORY_FRACTION),
        max(0, total_memory_mb - min_avail_mb))
    return headroom + controllers_reserved


def compute_memory_reserved_for_controllers(
        reserve_extra_for_pool: bool) -> float:
    """Memory (MB) to withhold from API server worker sizing.

    In consolidation mode the jobs and serve/pool controllers run as processes
    inside the API server, so their memory has to be withheld before the
    executor pools are sized. Returns the same quantity
    _get_total_usable_memory_mb() assumes the workers left behind, so both
    sides of the split agree on one number. Returns 0 outside consolidation
    mode, where the controllers run on their own cluster.
    """
    if os.environ.get(constants.OVERRIDE_CONSOLIDATION_MODE) is not None:
        # A local API server started from a controller process, which inherits
        # its env. _get_parallelism() sizes that machine assuming only the flat
        # headroom was withheld, so withhold exactly that.
        return _controller_headroom_mb(reserve_extra_for_pool)
    if not env_options.Options.MEMORY_AWARE_WORKER_SIZING.get():
        return 0.0
    # Either kind of consolidation puts controller processes in the API
    # server's own memory.
    if not is_jobs_consolidation_mode() and not _is_consolidation_mode(
            pool=False):
        return 0.0
    return _consolidation_worker_reserved_mb(reserve_extra_for_pool)


def _get_total_usable_memory_mb(pool: bool, consolidation_mode: bool) -> float:
    headroom = _controller_headroom_mb(reserve_extra_for_pool=pool)
    total_memory_mb = common_utils.get_mem_size_gb() * 1024 - headroom
    if not consolidation_mode:
        return total_memory_mb
    # Size the workers against the same reservation the API server uses, then
    # hand the controllers whatever the workers did not take.
    config = server_config.compute_server_config(
        deploy=True,
        quiet=True,
        reserved_memory_mb=_consolidation_worker_reserved_mb(
            reserve_extra_for_pool=pool))
    used = 0.0
    used += ((config.long_worker_config.garanteed_parallelism +
              config.long_worker_config.burstable_parallelism) *
             server_config.long_worker_mem_gb() * 1024)
    used += ((config.short_worker_config.garanteed_parallelism +
              config.short_worker_config.burstable_parallelism) *
             server_config.short_worker_mem_gb() * 1024)
    used += (config.heavy_worker_config.burstable_parallelism *
             server_config.heavy_worker_mem_gb() * 1024)
    if env_options.Options.MEMORY_AWARE_WORKER_SIZING.get():
        # Server workers are resident too, and the parent process with them.
        used += ((config.num_server_workers + 1) *
                 server_config.server_worker_mem_gb() * 1024)
    return total_memory_mb - used


def _is_consolidation_mode(pool: bool) -> bool:
    # Note: `pool` here really means "jobs" - whether we fetch the jobs
    # consolidation or the serve consolidation value.
    # TODO(cooperc): rename the argument
    if pool:
        # For jobs, the signal file is the source of truth (managed by
        # setup_consolidation_mode_on_startup at server start).
        return _read_jobs_consolidation_signal()
    return skypilot_config.get_nested(
        ('serve', 'controller', 'consolidation_mode'), default_value=False)


def _read_jobs_consolidation_signal() -> bool:
    """Return whether the jobs consolidation signal file is present.

    Source of truth for jobs-controller consolidation state. The file is
    written by setup_consolidation_mode_on_startup at API server start.
    """
    signal_file = pathlib.Path(
        managed_job_constants.JOBS_CONSOLIDATION_RELOADED_SIGNAL_FILE
    ).expanduser()
    return signal_file.exists()


def warn_jobs_consolidation_mode_intent(enabled: bool) -> None:
    """Warn about leftover state that would block a consolidation-mode flip.

    - enabled=True: warn if a separate jobs-controller cluster still exists.
    - enabled=False: warn if managed jobs are still running.

    Called from is_jobs_consolidation_mode (server-side) and from
    setup_consolidation_mode_on_startup (at API server start).
    """
    if enabled:
        controller_cn = (Controllers.JOBS_CONTROLLER.value.cluster_name)
        if global_user_state.cluster_with_name_exists(controller_cn):
            logger.warning(
                f'{colorama.Fore.RED}Consolidation mode for jobs is enabled, '
                f'but the controller cluster {controller_cn} is still running. '
                'Please terminate the controller cluster first.'
                f'{colorama.Style.RESET_ALL}')
    else:
        total_jobs = managed_job_state.get_managed_jobs_total()
        if total_jobs > 0:
            nonterminal_jobs = (
                managed_job_state.get_nonterminal_job_ids_by_name(
                    None, None, all_users=True))
            if nonterminal_jobs:
                logger.warning(
                    f'{colorama.Fore.YELLOW}Consolidation mode is disabled, '
                    f'but there are still {len(nonterminal_jobs)} managed jobs '
                    'running. Please terminate those jobs first.'
                    f'{colorama.Style.RESET_ALL}')
            else:
                logger.warning(
                    f'{colorama.Fore.YELLOW}Consolidation mode is disabled, '
                    f'but there are {total_jobs} jobs from previous '
                    'consolidation mode. Reset the `jobs.controller.'
                    'consolidation_mode` to `true` and run `sky jobs queue` '
                    'to see those jobs. Switching to normal mode will '
                    f'lose the job history.{colorama.Style.RESET_ALL}')


@annotations.lru_cache(scope='request', maxsize=1)
def _effective_jobs_consolidation_with_warnings(
) -> Tuple[bool, Optional[bool]]:
    """Compute effective jobs consolidation and emit warnings once per request.

    Returns (effective, intent_arg). intent_arg is None when not on the API
    server (no guidance to emit); otherwise it is the value validators should
    check — `config_value` when explicitly set, else `effective`.

    Cached on the request scope so the jobs validator and config-vs-signal
    warning fire at most once per request, even when both managed-jobs and
    pool readers resolve in the same request.
    """
    if os.environ.get(constants.OVERRIDE_CONSOLIDATION_MODE) is not None:
        # Inside the controller process. Always consolidated from its own
        # perspective; no admin-facing guidance to emit.
        return True, None
    effective = _read_jobs_consolidation_signal()
    if os.environ.get(constants.ENV_VAR_IS_SKYPILOT_SERVER) is None:
        # Not on the API server — no config to consult. See #6611.
        return effective, None
    config_value = skypilot_config.get_nested(
        ('jobs', 'controller', 'consolidation_mode'), default_value=None)
    if config_value is not None and config_value != effective:
        expected = 'enabled' if config_value else 'disabled'
        logger.warning(
            f'{colorama.Fore.YELLOW}Consolidation mode for managed jobs '
            f'is {expected} in the server config, but the API server has '
            'not been restarted yet. Please restart the API server to '
            f'apply the change.{colorama.Style.RESET_ALL}')
    arg = config_value if config_value is not None else effective
    warn_jobs_consolidation_mode_intent(arg)
    return effective, arg


def effective_jobs_consolidation_mode() -> bool:
    """Whether jobs run consolidated, without emitting operator guidance.

    Same answer as `is_jobs_consolidation_mode`, minus the warning path: that
    one queries the cluster table, scans the managed-jobs tables when
    consolidation is off, and resolves through a `scope='request'` cache --
    which is process-global, so a background thread that asks before the API
    server has written the signal file pins the wrong answer for the whole
    process. Readers on a polling path want the fact, not the guidance.
    """
    if os.environ.get(constants.OVERRIDE_CONSOLIDATION_MODE) is not None:
        # Inside the controller process, which is consolidated by definition.
        return True
    return _read_jobs_consolidation_signal()


def jobs_network_check_enabled() -> bool:
    """Whether managed jobs check the network before reading job status.

    The check sends HTTPS requests to fixed public addresses (see
    backend_utils.async_check_network_connection). On a network that blocks
    them it always fails. jobs.status_check.network_check: false turns it off
    for the jobs controller's monitor loops (see
    sky.jobs.controller.check_network_connection) and for pool status, since
    pools run on the jobs controller. Read on every call, like the other
    jobs.status_check keys, so it follows the config in effect: the config a
    job was submitted with, or the config of the request. It is a server
    setting: the API server drops a client's value (see
    constants.SKIPPED_CLIENT_OVERRIDE_KEYS), so both come from the API
    server's config.
    """
    return skypilot_config.get_nested(('jobs', 'status_check', 'network_check'),
                                      True)


def is_jobs_consolidation_mode(
        extra_validator: Optional[Callable[[bool], None]] = None) -> bool:
    """Return effective jobs-controller consolidation state.

    Single source of truth for whether the jobs controller is running in
    consolidation mode. Used by both managed-jobs and pool readers — pool
    operations run on the jobs controller, so both callers must see the
    same value.

    Behavior:
    - OVERRIDE_CONSOLIDATION_MODE env forces True (used inside the
      controller process itself, which is always consolidated from its
      own perspective).
    - Otherwise reads the JOBS_CONSOLIDATION_RELOADED_SIGNAL_FILE, written
      by setup_consolidation_mode_on_startup at API server start.
    - On the API server (IS_SKYPILOT_SERVER env set): warns if the config
      disagrees with effective state (user needs to restart), runs the
      jobs validator against intent (config when set, effective otherwise),
      and calls extra_validator (if supplied) with the same arg. Callers
      may use extra_validator for domain-specific warnings (e.g. the pool
      reader warns about leftover pools in addition to leftover jobs).

    The shared/warning portion is cached per request via
    _effective_jobs_consolidation_with_warnings so warnings fire once even
    when multiple readers resolve in the same request. extra_validator is
    called per invocation; callers should cache their own wrappers if
    their extra_validator is expensive.
    """
    effective, arg = _effective_jobs_consolidation_with_warnings()
    if extra_validator is not None and arg is not None:
        extra_validator(arg)
    return effective


@annotations.lru_cache(scope='request')
def _get_parallelism(pool: bool, raw_resource_per_unit: float) -> int:
    """Returns the number of jobs controllers / services that should be running.

    This is the number of controllers / services that should be running
    to maximize resource utilization.

    In consolidation mode, we use the existing API server so our resource
    requirements are just for the job controllers / services. We try taking
    up as much memory as possible left over from the API server.

    In non-consolidation mode, we have to take into account the memory of the
    API server workers. We limit to only 8 launches per worker, so our logic is
    each controller will take CONTROLLER_MEMORY_MB + 8 * WORKER_MEMORY_MB. We
    leave some leftover room for ssh codegen and ray status overhead.
    """
    consolidation_mode = _is_consolidation_mode(pool)

    total_memory_mb = _get_total_usable_memory_mb(pool, consolidation_mode)

    # In consolidation mode, we assume the API server is running in deployment
    # mode, hence resource management (i.e. how many requests are allowed) is
    # done by the API server.
    resource_per_unit_worker = 0.
    # Otherwise, it runs a local API server on the jobs/serve controller.
    # We need to do the resource management ourselves.
    if not consolidation_mode:
        launches_per_worker = (LAUNCHES_PER_WORKER
                               if pool else LAUNCHES_PER_SERVICE)
        resource_per_unit_worker = (launches_per_worker *
                                    server_config.long_worker_mem_gb() * 1024)

    # If running pool on jobs controller, we need to account for the resources
    # consumed by the jobs.
    ratio = (1. + POOL_JOBS_RESOURCES_RATIO) if pool else 1.
    resource_per_unit = ratio * (raw_resource_per_unit +
                                 resource_per_unit_worker)

    return max(int(total_memory_mb / resource_per_unit), 1)


def explicit_jobs_controllers() -> Optional[int]:
    """The controller pool size set in the environment, None when unset.

    Raises:
        ValueError: if set but not an integer in [1, MAX_CONTROLLERS].
    """
    return server_config.explicit_process_count(
        constants.ENV_VAR_SERVER_JOBS_CONTROLLERS,
        minimum=1,
        maximum=MAX_CONTROLLERS)


def get_number_of_jobs_controllers() -> int:
    explicit = explicit_jobs_controllers()
    if explicit is not None:
        return explicit
    return min(
        MAX_CONTROLLERS,
        _get_parallelism(pool=True, raw_resource_per_unit=JOB_WORKER_MEMORY_MB))


@annotations.lru_cache(scope='global', maxsize=1)
def get_resources_lock_path() -> str:
    path = os.path.expanduser(_RESOURCES_LOCK)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _get_number_of_services(pool: bool) -> int:
    # TODO(cooperc): This should divide by POOL_JOBS_RESOURCES_RATIO, not
    # multiply. The intent is to give pools R times more memory than jobs, but
    # _get_parallelism already applies (1 + R) to the per-unit cost. Multiplying
    # here applies the ratio twice (quadratically), so with R != 1 services
    # would get far fewer slots than intended. Masked by R=1 today.
    return _get_parallelism(pool=pool,
                            raw_resource_per_unit=SERVE_MONITORING_MEMORY_MB *
                            POOL_JOBS_RESOURCES_RATIO)


@annotations.lru_cache(scope='request')
def _get_request_parallelism(pool: bool) -> int:
    # NOTE(dev): One smoke test depends on this value.
    # tests/smoke_tests/test_sky_serve.py::test_skyserve_new_autoscaler_update
    # assumes 4 concurrent launches.
    override_concurrent_launches = os.environ.get(
        constants.SERVE_OVERRIDE_CONCURRENT_LAUNCHES, None)
    if override_concurrent_launches is not None and not pool:
        return int(override_concurrent_launches)
    # Limitation per service x number of services
    launches_per_worker = (LAUNCHES_PER_WORKER
                           if pool else LAUNCHES_PER_SERVICE)
    return (launches_per_worker * POOL_JOBS_RESOURCES_RATIO *
            _get_number_of_services(pool))


def can_provision(pool: bool) -> bool:
    # TODO(tian): probe API server to see if there is any pending provision
    # requests.
    return can_terminate(pool)


def can_start_new_process(pool: bool) -> bool:
    return serve_state.get_num_services() < _get_number_of_services(pool)


def get_max_services_error_message(pool: bool) -> str:
    """Returns a detailed error message when max services is reached."""
    current = serve_state.get_num_services()
    maximum = _get_number_of_services(pool)
    consolidation = _is_consolidation_mode(pool)
    controller_type = 'jobs' if pool else 'serve'

    msg = (f'{serve_constants.MAX_NUMBER_OF_SERVICES_REACHED_ERROR}: '
           f'{current}/{maximum} services are running.')
    msg += ' To spin up more services, please tear down some existing ones.'

    docs_link = ('https://skypilot.readthedocs.io/en/latest/serving/'
                 'sky-serve.html#sky-serve-max-services-calculation')
    if consolidation:
        msg += (f'\n\nThe {controller_type} controller is running in '
                'consolidation mode, sharing memory with the API server. '
                'The max number of concurrent services is calculated based '
                'on the available memory after reserving resources for the '
                'API server workers. To increase the limit, allocate more '
                f'memory to the API server pod. For more information, see: '
                f'{docs_link}')
    else:
        msg += (f'\n\nThe max number of concurrent services is calculated '
                f'based on the controller VM memory. To increase the limit, '
                f'use a controller with more memory by configuring '
                f'`{controller_type}.controller.resources` in '
                f'~/.sky/config.yaml. For more information, see: '
                f'{docs_link}')

    return msg


def can_terminate(pool: bool) -> bool:
    # TODO(tian): probe API server to see if there is any pending terminate
    # requests.
    num_terminating = (
        serve_state.total_number_provisioning_replicas() +
        serve_state.total_number_terminating_replicas() / SERVE_LAUNCH_RATIO)
    return num_terminating < _get_request_parallelism(pool)
