"""Initialize docker containers on a remote node."""

import dataclasses
import re
import shlex
import time
from typing import Any, Dict, List, Optional

from sky import sky_logging
from sky.skylet import constants
from sky.utils import command_runner
from sky.utils import subprocess_utils

logger = sky_logging.init_logger(__name__)

# Configure environment variables. A docker image can have environment variables
# set in the Dockerfile with `ENV``. We need to export these variables to the
# shell environment, so that our ssh session can access them.
# Filter out RAY_RUNTIME_ENV_HOOK to prevent Ray version conflicts. Docker
# images with Ray 2.48.0+ set this for UV package manager support, pointing at
# the image's own Ray rather than the one in SkyPilot's runtime venv, which
# causes FAILED_DRIVER errors.
# See: https://github.com/skypilot-org/skypilot/pull/7181
SETUP_ENV_VARS_CMD = (
    'prefix_cmd() '
    '{ if [ $(id -u) -ne 0 ]; then echo "sudo"; else echo ""; fi; } && '
    'export -p | grep -v RAY_RUNTIME_ENV_HOOK > ~/container_env_var.sh && '
    '$(prefix_cmd) '
    'mv ~/container_env_var.sh /etc/profile.d/container_env_var.sh;')

# Docker daemon may not be ready when the machine is firstly started. The error
# message starts with the following string. We should wait for a while and retry
# the command.
DOCKER_PERMISSION_DENIED_STR = ('permission denied while trying to connect to ')

DOCKER_SOCKET_NOT_READY_STR = ('Is the docker daemon running?')
DOCKER_SOCKET_NOT_READY_STR_2 = (
    'check if the path is correct and if the daemon is running')

_DOCKER_SOCKET_WAIT_TIMEOUT_SECONDS = 30

# Packages SkyPilot needs inside a container on a VM. The Kubernetes pod
# setup (kubernetes-ray.yml.j2) installs the same set.
CONTAINER_PACKAGES = 'rsync curl wget patch openssh-server'

# Runs in the container as root. Installs only what the container does not
# already have, so an image that ships every dependency needs no apt mirror.
#
# * `python3-pip` is installed only when the container has no `python3` on
#   PATH at all. The package depends on the system `python3` and, without
#   `--no-install-recommends`, pulls in `python3-dev` and friends: on a
#   conda-only Ubuntu 24.04 image that is 26 packages and 78 MB the runtime
#   never uses (the SkyPilot venv is created by uv with its own interpreter).
#   An image without any `python3` still gets one, which is what the user
#   env creation in sky/skylet/constants.py expects.
# * FUSE is needed for storage mounts (the mount script installs gcsfuse
#   without the fuse package). `fuse3` declares `Breaks: fuse` on Ubuntu
#   22.04+ and Debian 12, so asking apt for `fuse` on an image that has
#   `fuse3` removes `fuse3`. Mirror the Kubernetes pod setup instead: leave an
#   image's `fuse` or `fuse3` alone, and when neither is present install
#   `fuse` first and then `fuse3` with the rest. apt's Breaks resolution then
#   removes the `fuse` package but keeps `libfuse2`, so both ABIs end up
#   available. The two apt calls are deliberate: one call for both fails.
#   Ubuntu 18.04 has no `fuse3` package, and asking apt for a package it
#   cannot locate fails the whole call, so `fuse3` is requested only when a
#   simulated install (`apt-get -s`) finds it; otherwise `fuse` stays.
# * The lock serialises concurrent setups (e.g. several SkyPilot processes
#   provisioning the same node). `apt-get update` failing is tolerated
#   because it fails as a whole when any one configured repository is
#   unusable -- an expired release file on an end-of-life suite, say -- even
#   though the packages below all resolve from the suites that did refresh.
#   The install is what decides: it fails loudly, with the name of the
#   package it could not get.
# * `--force-confnew` suppresses the fuse configuration prompt.
#
# The script runs in a plain `bash -c`, not a nested login shell:
# `DockerInitializer._run` already wraps it in an interactive login shell,
# and a second, non-interactive login shell would reset PATH on Debian
# (/etc/profile sets it) without re-reading a ~/.bashrc that returns early
# when not interactive, hiding a `python3` such an image puts on PATH there.
#
# `${Status}` must reach dpkg-query literally: the backslash keeps the
# inner shell from expanding it. A package whose files were removed but
# whose config files remain (`deinstall ok config-files`) counts as
# missing.
CONTAINER_PACKAGES_INSTALL_SCRIPT = (
    'exec 200>/var/tmp/sky_apt.lock; '
    'flock -x -w 120 200 || exit 1; '
    'export DEBIAN_FRONTEND=noninteractive; '
    'installed() { '
    'case "$(dpkg-query -W -f "\\${Status}" "$1" 2>/dev/null)" in '
    '*" ok installed") return 0 ;; *) return 1 ;; esac; }; '
    'missing=""; '
    f'for pkg in {CONTAINER_PACKAGES}; do '
    'installed "$pkg" || missing="$missing $pkg"; done; '
    'command -v python3 >/dev/null 2>&1 || missing="$missing python3-pip"; '
    'fuse_first=""; '
    'if ! installed fuse && ! installed fuse3; then fuse_first=fuse; fi; '
    'if [ -z "$fuse_first$missing" ]; then exit 0; fi; '
    'apt-get -yq update || echo "apt-get update failed; '
    'continuing with the existing package index"; '
    'if [ -n "$fuse_first" ]; then '
    'apt-get -o DPkg::Options::=--force-confnew install -y $fuse_first '
    '|| exit $?; '
    'if apt-get -s install fuse3 >/dev/null 2>&1; then '
    'missing="$missing fuse3"; '
    'else echo "fuse3 is not available from the configured repositories; '
    'keeping fuse"; fi; fi; '
    '[ -z "$missing" ] || '
    'apt-get -o DPkg::Options::=--force-confnew install -y $missing')
CONTAINER_PACKAGES_INSTALL_CMD = (
    f'bash -c {shlex.quote(CONTAINER_PACKAGES_INSTALL_SCRIPT)}')

# Install AWS CLI v2 (not v1 from pip) as it's required for ECR authentication
# AWS CLI v2 is installed as a standalone binary, not a Python package. See:
# https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html
INSTALL_AWS_CLI_CMD = (
    'which aws || ((command -v unzip >/dev/null 2>&1 || '
    '(sudo apt-get update && sudo apt-get install -y unzip)) && '
    'curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" '
    '-o "/tmp/awscliv2.zip" && '
    'unzip -q /tmp/awscliv2.zip -d /tmp && sudo /tmp/aws/install '
    '&& rm -rf /tmp/awscliv2.zip /tmp/aws)')

# The Azure CLI is only needed when pulling a private ACR image with the
# VM's managed identity, so keep the install lazy.
INSTALL_AZURE_CLI_CMD = ('command -v az || '
                         '(curl -fsSL https://aka.ms/InstallAzureCLIDeb | '
                         'sudo bash)')

# The documented username for `docker login` with an ACR access token. See:
# https://learn.microsoft.com/en-us/azure/container-registry/container-registry-authentication#az-acr-login-with---expose-token  # pylint: disable=line-too-long
ACR_TOKEN_USERNAME = '00000000-0000-0000-0000-000000000000'

# Pattern to extract SSH user from command output, handling MOTD contamination
_DOCKER_USER_PATTERN = re.compile(r'SKYPILOT_DOCKER_USER: ([^\s\n]+)')


def _extract_region_from_ecr_server(server: str) -> str:
    """Extract AWS region from ECR server URL.

    ECR server format: <account-id>.dkr.ecr.<region>.amazonaws.com
    Returns the region part from the URL.
    """
    # Split: ['<account-id>', 'dkr', 'ecr', '<region>', 'amazonaws', 'com']
    parts = server.split('.')
    if len(parts) >= 6 and parts[1] == 'dkr' and parts[2] == 'ecr':
        return parts[3]
    raise ValueError(f'Invalid ECR server format: {server}')


@dataclasses.dataclass
class DockerLoginConfig:
    """Config for docker login. Used for pulling from private registries."""
    username: str
    password: str
    server: str

    def format_image(self, image: str) -> str:
        """Format the image name with the server prefix."""
        server_prefix = f'{self.server}/'
        if not image.startswith(server_prefix):
            return f'{server_prefix}{image}'
        return image

    @classmethod
    def from_env_vars(cls, d: Dict[str, str]) -> 'DockerLoginConfig':
        return cls(
            username=d[constants.DOCKER_USERNAME_ENV_VAR],
            password=d[constants.DOCKER_PASSWORD_ENV_VAR],
            server=d[constants.DOCKER_SERVER_ENV_VAR],
        )


# Copied from ray._private.ray_constants (both values unchanged as of
# ray 2.56.1).
# The default maximum number of bytes to allocate to the object store unless
# overridden by the user.
DEFAULT_OBJECT_STORE_MAX_MEMORY_BYTES = 200 * 10**9
# The default proportion of available memory allocated to the object store
DEFAULT_OBJECT_STORE_MEMORY_PROPORTION = 0.3


def _check_helper(cname, template, docker_cmd):
    return ' '.join([
        docker_cmd, 'inspect', '-f', '"{{' + template + '}}"', cname, '||',
        'true'
    ])


def check_docker_running_cmd(cname, docker_cmd):
    return _check_helper(cname, '.State.Running', docker_cmd)


def check_bind_mounts_cmd(cname, docker_cmd):
    return _check_helper(cname, 'json .Mounts', docker_cmd)


def check_docker_image(cname, docker_cmd):
    return _check_helper(cname, '.Config.Image', docker_cmd)


def maybe_remove_container_cmds(container_name, docker_cmd):
    """Remove the container if it exists. If not, it will be a no-op.
    """
    docker_rm = [
        docker_cmd,
        'rm',
        '-f',
        container_name,
        '2>/dev/null',
        '||',
        'true',
    ]
    return ' '.join(docker_rm)


def docker_start_cmds(
    image,
    container_name,
    user_options,
    docker_cmd,
):
    """Generating docker start command.

    The code is borrowed from `ray.autoscaler._private.command_runner`.
    We made the following two changes:
      1. Remove `--rm` to keep the container after `ray stop` is executed.
      2. Remove mount options, as all the file mounts will be handled after
        the container is started, through `rsync` command.
    """

    # for click, used in ray cli
    env_vars = {'LC_ALL': 'C.UTF-8', 'LANG': 'C.UTF-8'}
    env_flags = ' '.join(
        ['-e {name}={val}'.format(name=k, val=v) for k, v in env_vars.items()])

    user_options_str = ' '.join(user_options)
    docker_run = [
        docker_cmd,
        'run',
        # SkyPilot: Remove --rm flag to keep the container after `ray stop`
        # is executed.
        '--name {}'.format(container_name),
        '-d',
        '-it',
        env_flags,
        user_options_str,
        '--net=host',
        # SkyPilot: Add following options to enable fuse and resource limits.
        '--cap-add=SYS_ADMIN',
        '--cap-add=SYS_RESOURCE',
        '--device=/dev/fuse',
        '--security-opt=apparmor:unconfined',
        '--entrypoint=/bin/bash',
        image,
    ]
    return ' '.join(docker_run)


def _with_interactive(cmd):
    force_interactive = (
        f'[ -f ~/.bashrc ] && source ~/.bashrc; '
        f'export OMP_NUM_THREADS=1 PYTHONWARNINGS=ignore && ({cmd})')
    return ['bash', '--login', '-c', '-i', shlex.quote(force_interactive)]


def _redact_docker_password(cmd: str) -> str:
    parts = shlex.split(cmd)
    for i, part in enumerate(parts):
        if part.startswith('--password'):
            if part.startswith('--password='):
                parts[i] = '--password=<redacted>'
            elif i + 1 < len(parts):
                parts[i + 1] = '<redacted>'
    return ' '.join(parts)


# SkyPilot: New class to initialize docker containers on a remote node.
# Adopted from ray.autoscaler._private.command_runner.DockerCommandRunner.
class DockerInitializer:
    """Initializer for docker containers on a remote node."""

    def __init__(self, docker_config: Dict[str, Any],
                 runner: 'command_runner.CommandRunner', log_path: str):
        self.docker_config = docker_config
        self.container_name = docker_config['container_name']
        self.runner = runner
        self.home_dir: Optional[str] = None
        self.initialized = False
        # podman is not fully tested yet.
        use_podman = docker_config.get('use_podman', False)
        self.docker_cmd_name = 'podman' if use_podman else 'docker'
        # Use sudo to avoid 'permission denied' errors when the SSH user
        # is not in the docker group (e.g., on Nebius). The provisioned VM
        # always has passwordless sudo. See #8764.
        self.docker_cmd = f'sudo {self.docker_cmd_name}'
        self.log_path = log_path

    def _run(
        self,
        cmd,
        run_env='host',
        wait_for_docker_daemon: bool = False,
        separate_stderr: bool = False,
        log_err_when_fail: bool = True,
        flock_name: Optional[str] = None,
        flock_args: Optional[str] = None,
    ) -> str:

        if run_env == 'docker':
            cmd = self._docker_expand_user(cmd, any_char=True)
            cmd = ' '.join(_with_interactive(cmd))
            # SkyPilot: We do not include `-it` flag here, as that will cause
            # an error: `the input device is not a TTY`, and it works without
            # `-it` flag.
            # TODO(zhwu): ray use the `-it` flag, we need to check why.
            cmd = (f'{self.docker_cmd} exec -u 0 {self.container_name}'
                   f' /bin/bash -c {shlex.quote(cmd)} ')

        if flock_name is not None:
            flock_args = flock_args or ''
            cmd = (f'flock {flock_args} /tmp/{flock_name} '
                   f'-c {shlex.quote(cmd)}')

        # Redact the password in the login command.
        redacted_cmd = _redact_docker_password(cmd)
        logger.debug(f'+ {redacted_cmd}')
        start = time.time()
        while True:
            rc, stdout, stderr = self.runner.run(
                cmd,
                require_outputs=True,
                stream_logs=False,
                separate_stderr=separate_stderr,
                log_path=self.log_path)
            if (DOCKER_PERMISSION_DENIED_STR in stdout + stderr or
                    DOCKER_SOCKET_NOT_READY_STR in stdout + stderr or
                    DOCKER_SOCKET_NOT_READY_STR_2 in stdout + stderr):
                if wait_for_docker_daemon:
                    if time.time(
                    ) - start > _DOCKER_SOCKET_WAIT_TIMEOUT_SECONDS:
                        if rc == 0:
                            # Set returncode to 1 if failed to connect to docker
                            # daemon after timeout.
                            rc = 1
                        break
                    # Close the cached connection to make the permission update
                    # of ssh user take effect, e.g. usermod -aG docker $USER,
                    # called by cloud-init of Azure.
                    self.runner.close_cached_connection()
                    logger.info(
                        'Failed to connect to docker daemon. It might be '
                        'initializing, retrying in 5 seconds...')
                    time.sleep(5)
                    continue
            break
        subprocess_utils.handle_returncode(
            rc,
            redacted_cmd,
            error_msg='Failed to run docker setup commands.',
            stderr=stdout + stderr,
            # Print out the error message if the command failed.
            stream_logs=log_err_when_fail)
        return stdout.strip()

    def initialize(self) -> str:
        specific_image = self.docker_config['image']

        self._check_docker_installed()

        # SkyPilot: Check if the container is exited but not removed.
        # If true, then we can start the container directly.
        # Notice that we will skip all setup commands, so we need to
        # manually start the ssh service.
        if self._check_container_exited():
            self.initialized = True
            self._run(f'{self.docker_cmd} start {self.container_name}')
            self._run('sudo service ssh start',
                      run_env='docker',
                      flock_name=f'{self.container_name}.sky.lifecycle.lock',
                      flock_args='-s -w 1')
            return self._run('whoami', run_env='docker')

        # SkyPilot: Docker login if user specified a private docker registry.
        if 'docker_login_config' in self.docker_config:
            docker_login_config = DockerLoginConfig(
                **self.docker_config['docker_login_config'])

            if docker_login_config.password:
                # Password is allowed to be empty, in that case, we will not run
                # the login command, and assume that the image pulling is
                # authenticated by the IAM permission on the VM.
                self._run(
                    f'{self.docker_cmd} login --username '
                    f'{shlex.quote(docker_login_config.username)} '
                    f'--password {shlex.quote(docker_login_config.password)} '
                    f'{shlex.quote(docker_login_config.server)}',
                    wait_for_docker_daemon=True)
            elif (docker_login_config.server.endswith('.amazonaws.com') and
                  '.dkr.ecr.' in docker_login_config.server):
                # AWS ECR: Use aws ecr get-login-password for authentication
                # ECR format: <account-id>.dkr.ecr.<region>.amazonaws.com
                # This command uses the IAM credentials from the EC2 instance
                # Ref: https://docs.aws.amazon.com/AmazonECR/latest/userguide/registry_auth.html # pylint: disable=line-too-long
                region = _extract_region_from_ecr_server(
                    docker_login_config.server)

                # AWS CLI is not pre-installed on AWS instances, unlike gcloud
                # on GCP instances, so we need to install it first
                self._run(INSTALL_AWS_CLI_CMD, wait_for_docker_daemon=False)

                self._run(
                    f'aws ecr get-login-password --region {region} | '
                    f'{self.docker_cmd} login --username AWS '
                    f'--password-stdin '
                    f'{shlex.quote(docker_login_config.server)}',
                    wait_for_docker_daemon=True)
            elif docker_login_config.server.endswith('-docker.pkg.dev'):
                # Docker image server is on GCR, we need to do additional setup
                # to pull the image.
                # When no username or password is provided, we assume that
                # we are on GCP VM (i.e. gcloud auth configure-docker is
                # enough), or the image server is public.
                # For the former case, gcloud should be available, and latter
                # should be fine to fail the following command.
                # Use sudo so the credential helper is configured in root's
                # docker config (/root/.docker/config.json), since docker
                # commands run with sudo. See #8906.
                self._run('sudo gcloud auth configure-docker '
                          f'{shlex.quote(docker_login_config.server)} '
                          '--quiet || true')
            elif (docker_login_config.server.endswith('.azurecr.io') and
                  self.docker_config.get('azure_use_managed_identity', False)):
                # Only Azure VMs can use managed identity. Other clouds may
                # pull anonymously from ACR without invoking the Azure CLI.
                # On Azure, an empty password means the VM's managed
                # identity is the credential, mirroring the ECR branch
                # above. Feed the minted token to `{docker_cmd} login` so
                # the credential lands in the docker config the sudo'd
                # docker commands read (plain `az acr login` writes the SSH
                # user's ~/.docker/config.json instead — see #8906).
                self._run(INSTALL_AZURE_CLI_CMD, wait_for_docker_daemon=False)
                identity = self.docker_config.get('azure_managed_identity',
                                                  None)
                # With no explicit identity, `az login --identity` uses the
                # VM's only identity. New Azure CLI releases accept a resource
                # ID via --resource-id; LTS releases use --username for the
                # same value. Detect the supported spelling to work with an
                # Azure CLI already present on a custom image.
                identity_flag = ''
                if identity is not None:
                    identity_flag = (
                        ' $(az login --help | grep -q -- "--resource-id" && '
                        'printf %s --resource-id || printf %s --username) '
                        f'{shlex.quote(identity)}')
                registry_name = docker_login_config.server.split('.', 1)[0]
                # An isolated, throwaway AZURE_CONFIG_DIR keeps the MSI
                # login from clobbering any `az` account state of the SSH
                # user (initialize() re-runs on every `sky start`).
                self._run(
                    'export AZURE_CONFIG_DIR=$(mktemp -d) && '
                    'trap \'rm -rf "$AZURE_CONFIG_DIR"\' EXIT && '
                    f'az login --identity{identity_flag} '
                    '--allow-no-subscriptions --output none && '
                    f'az acr login --name {shlex.quote(registry_name)} '
                    '--expose-token --output tsv --query accessToken | '
                    f'{self.docker_cmd} login '
                    f'{shlex.quote(docker_login_config.server)} '
                    f'--username {ACR_TOKEN_USERNAME} '
                    '--password-stdin',
                    wait_for_docker_daemon=True)
            # We automatically add the server prefix to the image name if
            # the user did not add it.
            specific_image = docker_login_config.format_image(specific_image)

        if self.docker_config.get('pull_before_run', True):
            assert specific_image, ('Image must be included in config if ' +
                                    'pull_before_run is specified')
            self._run(f'{self.docker_cmd} pull {specific_image}',
                      wait_for_docker_daemon=True)
        else:
            self._run(
                f'{self.docker_cmd} image inspect {specific_image} '
                '1> /dev/null  2>&1 || '
                f'{self.docker_cmd} pull {specific_image}',
                wait_for_docker_daemon=True)

        logger.info(f'Starting container {self.container_name} with image '
                    f'{specific_image}')
        container_running = self._check_container_status()
        if container_running:
            running_image = self._run(
                check_docker_image(self.container_name, self.docker_cmd))
            if running_image != specific_image:
                logger.error(
                    f'A container with name {self.container_name} is running '
                    f'image {running_image} instead of {specific_image} (which '
                    'was provided in the YAML)')
        else:
            # Edit docker config first to avoid disconnecting the container
            # from GPUs when a systemctl command is called. This is a known
            # issue with nvidia container toolkit:
            # https://github.com/NVIDIA/nvidia-container-toolkit/issues/48
            self._run(
                '{ which jq || sudo apt update && sudo apt install -y jq; } && '
                '{ [ -f /etc/docker/daemon.json ] || '
                'echo "{}" | sudo tee /etc/docker/daemon.json;'
                'sudo jq \'.["exec-opts"] = ["native.cgroupdriver=cgroupfs"]\' '
                '/etc/docker/daemon.json > /tmp/daemon.json;'
                'sudo mv /tmp/daemon.json /etc/docker/daemon.json;'
                'sudo systemctl restart docker; } || true')
            user_docker_run_options = self.docker_config.get('run_options', [])
            remove_container_cmd = maybe_remove_container_cmds(
                self.container_name,
                self.docker_cmd,
            )
            start_command = docker_start_cmds(
                specific_image,
                self.container_name,
                self._configure_runtime(
                    self._auto_configure_shm(user_docker_run_options)),
                self.docker_cmd,
            )
            self._run(f'{remove_container_cmd} && {start_command}',
                      flock_name=f'{self.container_name}.sky.lifecycle.lock',
                      flock_args='-x -w 10')

        # SkyPilot: Setup Commands.
        # TODO(zhwu): the following setups should be aligned with the kubernetes
        # pod setup, like provision.kubernetes.instance::_set_env_vars_in_pods
        # TODO(tian): These setup commands assumed that the container is
        # debian-based. We should make it more general.
        # Most of docker images are using root as default user, so we set an
        # alias for sudo to empty string, therefore any sudo in the following
        # commands won't fail.
        # Disable apt-get from asking user input during installation.
        # see https://askubuntu.com/questions/909277/avoiding-user-interaction-with-tzdata-when-installing-certbot-in-a-docker-contai  # pylint: disable=line-too-long
        self._run(
            f'echo \'{command_runner.ALIAS_SUDO_TO_EMPTY_FOR_ROOT_CMD}\' '
            '>> ~/.bashrc;'
            'echo "export DEBIAN_FRONTEND=noninteractive" >> ~/.bashrc;',
            run_env='docker')
        # Install dependencies.
        self._run(CONTAINER_PACKAGES_INSTALL_CMD, run_env='docker')

        # Copy local authorized_keys to docker container.
        # Stop and disable jupyter service. This is to avoid port conflict on
        # 8080 if we use default deep learning image in GCP, and 8888 if we use
        # default deep learning image in Azure.
        # Azure also has a jupyterhub service running on 8081, so we stop and
        # disable that too.
        container_name = constants.DEFAULT_DOCKER_CONTAINER_NAME
        self._run(
            f'rsync -e "{self.docker_cmd} exec -i" -avz ~/.ssh/authorized_keys '
            f'{container_name}:/tmp/host_ssh_authorized_keys;'
            'sudo systemctl stop jupyter > /dev/null 2>&1 || true;'
            'sudo systemctl disable jupyter > /dev/null 2>&1 || true;'
            'sudo systemctl stop jupyterhub > /dev/null 2>&1 || true;'
            'sudo systemctl disable jupyterhub > /dev/null 2>&1 || true;',
            run_env='host')

        # Detect the container's default user for SSH. We run without -u 0
        # to get the actual default user not root. This ensures SSH connects
        # as the correct user whose home directory and SSH keys we've set up.
        # Pattern matching to prevent MOTD contamination and reliably
        # parse docker user. Refer to CommandRunner::_get_remote_home_dir.
        # Note: We use single quotes around the inner command and escape
        # them to prevent $(whoami) from being expanded on the host VM.
        docker_user_cmd = (f'{self.docker_cmd} exec {self.container_name} '
                           'bash -c \'echo SKYPILOT_DOCKER_USER: $(whoami)\'')
        docker_user_output = self._run(docker_user_cmd, separate_stderr=True)
        docker_user_match = _DOCKER_USER_PATTERN.search(docker_user_output)
        if docker_user_match:
            docker_user = docker_user_match.group(1)
        else:
            raise ValueError('Failed to find Docker user identifier: '
                             f'{docker_user_output}')

        # Change the default port of sshd from 22 to DEFAULT_DOCKER_PORT.
        # Append the host VM's authorized_keys to the container's authorized_keys.
        # This allows any machine that can ssh into the host VM to ssh into the
        # container.
        # Last command here is to eliminate the error
        # `mesg: ttyname failed: inappropriate ioctl for device`.
        # see https://www.educative.io/answers/error-mesg-ttyname-failed-inappropriate-ioctl-for-device  # pylint: disable=line-too-long
        port = constants.DEFAULT_DOCKER_PORT
        # In case the port is already configured in the sshd_config file
        # in some images, we delete it first and then append the new one.
        # pylint: disable=anomalous-backslash-in-string
        self._run(
            'sudo sed -i "/^Port .*/d" /etc/ssh/sshd_config;'
            f'echo "Port {port}" | sudo tee -a /etc/ssh/sshd_config > /dev/null;'
            'mkdir -p ~/.ssh;'
            'cat /tmp/host_ssh_authorized_keys >> ~/.ssh/authorized_keys;'
            # Set ownership of .ssh to the detected docker user, since these
            # commands run as root but SSH will connect as the default user
            # who needs write access to ~/.ssh
            f'chown -R {shlex.quote(docker_user)} ~/.ssh;'
            'sudo service ssh start;'
            'sudo sed -i "s/mesg n/tty -s \\&\\& mesg n/" ~/.profile;'
            f'{SETUP_ENV_VARS_CMD}',
            run_env='docker')

        # SkyPilot: End of Setup Commands.
        self.initialized = True
        return docker_user

    def _check_docker_installed(self):
        no_exist = 'NoExist'
        # SkyPilot: Add the current user to the docker group first (if needed),
        # before checking if docker is installed to avoid permission issues.
        docker_cmd = ('id -nG $USER | grep -qw docker || '
                      'sudo usermod -aG docker $USER > /dev/null 2>&1;'
                      f'command -v {self.docker_cmd_name} || echo {no_exist!r}')
        cleaned_output = self._run(docker_cmd)
        timeout = 60 * 10  # 10 minute timeout
        start = time.time()
        while no_exist in cleaned_output or 'docker' not in cleaned_output:
            if time.time() - start > timeout:
                logger.error(
                    f'{self.docker_cmd_name.capitalize()} not installed. '
                    f'Please use an image with '
                    f'{self.docker_cmd_name.capitalize()} installed.')
                return
            time.sleep(5)
            cleaned_output = self._run(docker_cmd)

    def _check_container_status(self):
        if self.initialized:
            return True
        output = (self._run(
            check_docker_running_cmd(self.container_name, self.docker_cmd)))
        # Checks for the false positive where 'true' is in the container name
        return 'true' in output.lower(
        ) and 'no such object' not in output.lower()

    def _docker_expand_user(self, string, any_char=False):
        user_pos = string.find('~')
        if user_pos > -1:
            if self.home_dir is None:
                cmd = (f'{self.docker_cmd} exec {self.container_name}'
                       ' printenv HOME')
                self.home_dir = self._run(
                    cmd,
                    separate_stderr=True,
                    flock_name=f'{self.container_name}.sky.lifecycle.lock',
                    flock_args='-s -w 1')
                # Check for unexpected newline in home directory, which can be
                # a common issue when the output is mixed with stderr.
                assert '\n' not in self.home_dir, (
                    'Unexpected newline in home directory '
                    f'({{self.home_dir}}) retrieved with {cmd}')

            if any_char:
                return string.replace('~/', self.home_dir + '/')

            elif not any_char and user_pos == 0:
                return string.replace('~', self.home_dir, 1)

        return string

    def _configure_runtime(self, run_options: List[str]) -> List[str]:
        if self.docker_config.get('disable_automatic_runtime_detection'):
            return run_options

        runtime_output = (self._run(f'{self.docker_cmd} ' +
                                    'info -f "{{.Runtimes}}"'))
        if 'nvidia-container-runtime' in runtime_output:
            try:
                self._run('nvidia-smi', log_err_when_fail=False)
                return run_options + ['--runtime=nvidia', '--gpus all']
            except Exception as e:  # pylint: disable=broad-except
                logger.debug(
                    'Nvidia Container Runtime is present in the docker image'
                    'specified, but no GPUs found on the cluster. It should '
                    'still if the cluster is expected to have no GPU.\n'
                    f'  Details for nvidia-smi: {e}')
                return run_options

        return run_options

    def _auto_configure_shm(self, run_options: List[str]) -> List[str]:
        if self.docker_config.get('disable_shm_size_detection'):
            return run_options
        for run_opt in run_options:
            if '--shm-size' in run_opt:
                logger.info('Bypassing automatic SHM-Detection because of '
                            f'`run_option`: {run_opt}')
                return run_options
        try:
            shm_output = self._run('cat /proc/meminfo || true')
            available_memory = int([
                ln for ln in shm_output.split('\n') if 'MemAvailable' in ln
            ][0].split()[1])
            available_memory_bytes = available_memory * 1024
            # Overestimate SHM size by 10%
            shm_size = min(
                (available_memory_bytes *
                 DEFAULT_OBJECT_STORE_MEMORY_PROPORTION * 1.1),
                DEFAULT_OBJECT_STORE_MAX_MEMORY_BYTES,
            )
            return run_options + [f'--shm-size="{shm_size}b"']
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(
                f'Received error while trying to auto-compute SHM size {e}')
            return run_options

    # SkyPilot: New function to check whether a container is exited
    # (but not removed). This is due to previous `sky stop` command,
    # which will stop the container but not remove it.
    def _check_container_exited(self) -> bool:
        if self.initialized:
            return True
        output = self._run(check_docker_running_cmd(self.container_name,
                                                    self.docker_cmd),
                           wait_for_docker_daemon=True)
        return ('false' in output.lower() and
                'no such object' not in output.lower())
