"""Flags for the CLI."""

import os
import stat
from typing import Any, Dict, Optional, Tuple

import click
import dotenv

from sky import skypilot_config
from sky.skylet import autostop_lib
from sky.skylet import constants
from sky.utils import resources_utils


def _parse_dotenv_file(path: str) -> Dict[str, Optional[str]]:
    """Parse a dotenv file, erroring if the path is not a file or FIFO.

    The raw `dotenv.dotenv_values` accepts a non-existent path and returns
    an empty dict, which means a typo in `--env-file` silently produces
    an empty environment. Validate up-front so the user learns early.

    Named pipes are accepted, so a dotenv file served by a secret manager
    or by process substitution (`<(...)`) works.
    """
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        raise click.UsageError(
            f'Dotenv file does not exist: {path}. Provide a path to an '
            'existing file, or remove the flag.') from None
    except OSError as e:
        raise click.UsageError(
            f'Cannot inspect dotenv path: {path}: {e.strerror or e}.') from None
    if stat.S_ISDIR(st.st_mode):
        raise click.UsageError(
            f'Dotenv path is a directory: {path}. Provide a path to a file.')
    if not (stat.S_ISREG(st.st_mode) or stat.S_ISFIFO(st.st_mode)):
        raise click.UsageError(
            f'Dotenv path must be a regular file or named pipe: {path}.')
    with open(path, encoding='utf-8') as f:
        return dotenv.dotenv_values(stream=f)


class _DotenvFileParamType(click.ParamType):
    """Click ParamType for dotenv files that skips I/O during completion."""

    name = 'PATH'

    def convert(
        self,
        value: Any,
        param: Optional[click.Parameter],
        ctx: Optional[click.Context],
    ) -> Optional[Dict[str, Optional[str]]]:
        del param  # Unused.
        if value is None or isinstance(value, dict):
            return value
        if ctx is not None and ctx.resilient_parsing:
            return None
        return _parse_dotenv_file(value)


_DOTENV_FILE_TYPE = _DotenvFileParamType()


def _parse_env_var(env_var: str) -> Tuple[str, str]:
    """Parse env vars into a (KEY, VAL) pair."""
    if '=' not in env_var:
        value = os.environ.get(env_var)
        if value is None:
            raise click.UsageError(
                f'{env_var} is not set in local environment.')
        return (env_var, value)
    ret = tuple(env_var.split('=', 1))
    if len(ret) != 2:
        raise click.UsageError(
            f'Invalid env var: {env_var}. Must be in the form of KEY=VAL '
            'or KEY.')
    return ret[0], ret[1]


def _parse_secret_var(secret_var: str) -> Tuple[str, str]:
    """Parse secret vars into a (KEY, VAL) pair."""
    if '=' not in secret_var:
        value = os.environ.get(secret_var)
        if value is None:
            raise click.UsageError(
                f'{secret_var} is not set in local environment.')
        return (secret_var, value)
    ret = tuple(secret_var.split('=', 1))
    if len(ret) != 2:
        raise click.UsageError(
            f'Invalid secret var: {secret_var}. Must be in the form of KEY=VAL '
            'or KEY.')
    return ret[0], ret[1]


COMMON_OPTIONS = [
    click.option('--async/--no-async',
                 'async_call',
                 required=False,
                 is_flag=True,
                 default=False,
                 help=('Run the command asynchronously.'))
]

GRACEFUL_OPTIONS = [
    click.option(
        '--graceful',
        is_flag=True,
        default=False,
        help=('Wait for MOUNT_CACHED uploads to complete before '
              'stopping/terminating. Will cancel current jobs first.')),
    click.option('--graceful-timeout',
                 type=int,
                 default=None,
                 help=('Timeout in seconds for `--graceful` flag. When not '
                       'set, will wait for MOUNT_CACHED uploads until they are '
                       'finished.')),
]

TASK_OPTIONS = [
    click.option(
        '--workdir',
        required=False,
        type=click.Path(exists=True, file_okay=False),
        help=('If specified, sync this dir to the remote working directory, '
              'where the task will be invoked. '
              'Overrides the "workdir" config in the YAML if both are supplied.'
             )),
    click.option(
        '--infra',
        required=False,
        type=str,
        help='Infrastructure to use. '
        'Format: cloud, cloud/region, cloud/region/zone, '
        'k8s/context-name, or ssh/node-pool-name. '
        'Examples: aws, aws/us-east-1, aws/us-east-1/us-east-1a, '
        # TODO(zhwu): we have to use `\*` to make sure the docs build
        # not complaining about the `*`, but this will cause `--help`
        # to show `\*` instead of `*`.
        'aws/\\*/us-east-1a, k8s/my-context, ssh/my-nodes.'),
    click.option(
        '--cloud',
        required=False,
        type=str,
        help=('The cloud to use. If specified, overrides the "resources.cloud" '
              'config. Passing "none" resets the config.'),
        hidden=True),
    click.option(
        '--region',
        required=False,
        type=str,
        help=('The region to use. If specified, overrides the '
              '"resources.region" config. Passing "none" resets the config.'),
        hidden=True),
    click.option(
        '--zone',
        required=False,
        type=str,
        help=('The zone to use. If specified, overrides the '
              '"resources.zone" config. Passing "none" resets the config.'),
        hidden=True),
    click.option(
        '--num-nodes',
        required=False,
        type=int,
        help=('Number of nodes to execute the task on. '
              'Overrides the "num_nodes" config in the YAML if both are '
              'supplied.')),
    click.option(
        '--cpus',
        default=None,
        type=str,
        required=False,
        help=('Number of vCPUs each instance must have (e.g., '
              '``--cpus=4`` (exactly 4) or ``--cpus=4+`` (at least 4)). '
              'This is used to automatically select the instance type.')),
    click.option(
        '--memory',
        default=None,
        type=str,
        required=False,
        help=(
            'Amount of memory each instance must have in GB (e.g., '
            '``--memory=16`` (exactly 16GB), ``--memory=16+`` (at least 16GB))'
        )),
    click.option('--disk-size',
                 default=None,
                 type=int,
                 required=False,
                 help=('OS disk size in GBs.')),
    click.option('--disk-tier',
                 default=None,
                 type=click.Choice(resources_utils.DiskTier.supported_tiers(),
                                   case_sensitive=False),
                 required=False,
                 help=resources_utils.DiskTier.cli_help_message()),
    click.option('--network-tier',
                 default=None,
                 type=click.Choice(
                     resources_utils.NetworkTier.supported_tiers(),
                     case_sensitive=False),
                 required=False,
                 help=resources_utils.NetworkTier.cli_help_message()),
    click.option(
        '--use-spot/--no-use-spot',
        required=False,
        default=None,
        help=('Whether to request spot instances. If specified, overrides the '
              '"resources.use_spot" config.')),
    click.option('--image-id',
                 required=False,
                 default=None,
                 help=('Custom image id for launching the instances. '
                       'Passing "none" resets the config.')),
    click.option('--env-file',
                 required=False,
                 type=_DOTENV_FILE_TYPE,
                 help="""\
        Path to a dotenv file with environment variables to set on the remote
        node.

        If any values from ``--env-file`` conflict with values set by
        ``--env``, the ``--env`` value will be preferred.

        Values from ``--env-file`` will also load to secrets with lower
        preference compared to ``--secret`` or ``--secret-file``.
        """),
    click.option(
        '--env',
        required=False,
        type=_parse_env_var,
        multiple=True,
        help="""\
        Environment variable to set on the remote node.
        It can be specified multiple times.
        Examples:

        \b
        1. ``--env MY_ENV=1``: set ``$MY_ENV`` on the cluster to be 1.

        2. ``--env MY_ENV2=$HOME``: set ``$MY_ENV2`` on the cluster to be the
        same value of ``$HOME`` in the local environment where the CLI command
        is run.

        3. ``--env MY_ENV3``: set ``$MY_ENV3`` on the cluster to be the
        same value of ``$MY_ENV3`` in the local environment.""",
    ),
    click.option(
        '--secret-file',
        required=False,
        type=_DOTENV_FILE_TYPE,
        help="""\
        Path to a dotenv file with secret variables to set on the remote node.

        If any values from ``--secret-file`` conflict with values set by
        ``--secret``, the ``--secret`` value will be preferred.""",
    ),
    click.option(
        '--secret',
        required=False,
        type=_parse_secret_var,
        multiple=True,
        help="""\
        Secret variable to set on the remote node. These variables will be
        redacted in logs and YAML outputs for security. It can be specified
        multiple times. Examples:

        \b
        1. ``--secret API_KEY``: set ``$API_KEY`` on the cluster to be the
        same value of ``$API_KEY`` in the local environment. This keeps the
        value out of the command line and shell history.

        2. ``--secret API_KEY=value``: set ``$API_KEY`` on the cluster to
        be the given value.""",
    ),
    click.option(
        '--local-disk',
        default=None,
        type=str,
        required=False,
        help="""\
        Local (instance) storage requirement. Format: [mode:]size[+] or mode.
        Mode is "nvme" (default) or "ssd". Size is total GB across all disks.
        If only mode specified, size defaults to 100+. If only size specified,
        mode defaults to nvme. Examples:

        \b
        1. ``--local-disk nvme:1000+``: NVMe SSD with at least 1TB total.

        2. ``--local-disk ssd:500``: SSD with exactly 500GB total.

        3. ``--local-disk nvme``: Any NVMe instance (at least 100GB).

        4. ``--local-disk 1000+``: NVMe (default) with at least 1TB.

        Note: Local storage is ephemeral and lost when the instance terminates.
        """,
    ),
]

TASK_OPTIONS_WITH_NAME = [
    click.option('--name',
                 '-n',
                 required=False,
                 type=str,
                 help=('Task name. Overrides the "name" '
                       'config in the YAML if both are supplied.')),
] + TASK_OPTIONS

EXTRA_RESOURCES_OPTIONS = [
    click.option(
        '--gpus',
        required=False,
        type=str,
        help=
        ('Type and number of GPUs to use. Example values: '
         '"V100:8", "V100" (short for a count of 1), or "V100:0.5" '
         '(fractional counts are supported by the scheduling framework). '
         'If a new cluster is being launched by this command, this is the '
         'resources to provision. If an existing cluster is being reused, this'
         ' is seen as the task demand, which must fit the cluster\'s total '
         'resources and is used for scheduling the task. '
         'Overrides the "accelerators" '
         'config in the YAML if both are supplied. '
         'Passing "none" resets the config.')),
    click.option(
        '--instance-type',
        '-t',
        required=False,
        type=str,
        help=('The instance type to use. If specified, overrides the '
              '"resources.instance_type" config. Passing "none" resets the '
              'config.'),
    ),
    click.option(
        '--ports',
        required=False,
        type=str,
        multiple=True,
        help=('Ports to open on the cluster. Accepts a single port '
              '(``--ports 8080``), a range (``--ports 8000-8010``), or '
              'a comma-separated list (``--ports 8080,9090``). Repeat '
              'the flag to specify multiple values (``--ports 8080 '
              '--ports 9090-9100``). If specified, overrides the '
              '"ports" config in the YAML.'),
    ),
]

PRIORITY_OPTION = [
    click.option(
        '--priority',
        required=False,
        default=None,
        type=str,
        help=('Priority for this task. Accepts either an integer (from '
              f'{constants.MIN_PRIORITY} to {constants.MAX_PRIORITY}, '
              'or a string priority class name. Passing "none" clears both.'),
    ),
]


def config_option(expose_value: bool):
    """A decorator for the --config option.

    This decorator is used to parse the --config option.

    Any overrides specified in the command line will be applied to the skypilot
    config before the decorated function is called.

    If expose_value is True, the decorated function will receive the parsed
    config overrides as 'config_override' parameter.

    Args:
        expose_value: Whether to expose the value of the option to the decorated
            function.
    """

    def preprocess_config_options(ctx, param, value):
        del ctx  # Unused.
        param.name = 'config_override'
        try:
            if len(value) == 0:
                return None
            else:
                # Apply the config overrides to the skypilot config.
                return skypilot_config.apply_cli_config(value)
        except ValueError as e:
            raise click.BadParameter(f'{str(e)}') from e

    def return_option_decorator(func):
        return click.option(
            '--config',
            required=False,
            type=str,
            multiple=True,
            expose_value=expose_value,
            callback=preprocess_config_options,
            help=('Path to a config file or a single key-value pair. To add '
                  'multiple key-value pairs add multiple flags (e.g. '
                  '--config nested.key1=val1 --config nested.key2=val2).'),
        )(func)

    return return_option_decorator


def apply_workspace_option_callback(ctx, param, value):
    """Click callback for the `--workspace`/`-w` flag.

    Translates `--workspace <name>` into the equivalent
    `--config active_workspace=<name>`, then drops the value (the
    option's `expose_value=False` keeps it out of the function signature).
    Decorating commands need only:

        @click.option('--workspace', '-w', expose_value=False,
                      callback=flags.apply_workspace_option_callback, ...)

    No function-body changes are required: once apply_cli_config runs, the
    loaded skypilot config has `active_workspace` set, so the override
    payload sent to the server treats it as an explicit user choice (and
    the per-user resolver is bypassed).
    """
    del ctx, param  # Unused.
    if value is not None:
        skypilot_config.apply_cli_config([f'active_workspace={value}'])
    return value


def yes_option(helptext: Optional[str] = None):
    """A decorator for the --yes/-y option."""
    if helptext is None:
        helptext = 'Skip confirmation prompt.'

    def return_option_decorator(func):
        return click.option('--yes',
                            '-y',
                            is_flag=True,
                            default=False,
                            required=False,
                            help=helptext)(func)

    return return_option_decorator


def verbose_option(helptext: Optional[str] = None):
    """A decorator for the --verbose/-v option."""

    if helptext is None:
        helptext = 'Show all information in full.'

    def return_option_decorator(func):
        return click.option('--verbose',
                            '-v',
                            default=False,
                            is_flag=True,
                            required=False,
                            help=helptext)(func)

    return return_option_decorator


def all_option(helptext: Optional[str] = None):
    """A decorator for the --all option."""

    def return_option_decorator(func):
        return click.option('--all',
                            '-a',
                            is_flag=True,
                            default=False,
                            required=False,
                            help=helptext)(func)

    return return_option_decorator


def all_users_option(helptext: Optional[str] = None):
    """A decorator for the --all-users option."""

    def return_option_decorator(func):
        return click.option('--all-users',
                            '-u',
                            is_flag=True,
                            default=False,
                            required=False,
                            help=helptext)(func)

    return return_option_decorator


def wait_for_option(pair: str):
    """A decorator for the --wait-for option."""

    def return_option_decorator(func):
        return click.option(
            '--wait-for',
            type=click.Choice(autostop_lib.AutostopWaitFor.supported_modes()),
            default=None,
            required=False,
            help=autostop_lib.AutostopWaitFor.cli_help_message(pair=pair))(func)

    return return_option_decorator


# Output format choices for CLI commands
OUTPUT_FORMAT_TABLE = 'table'
OUTPUT_FORMAT_JSON = 'json'
OUTPUT_FORMAT_CHOICES = [OUTPUT_FORMAT_TABLE, OUTPUT_FORMAT_JSON]


def output_format_option(helptext: Optional[str] = None):
    """A decorator for the --output/-o option.

    This decorator adds an output format option to CLI commands.
    Supported formats: table (default), json.
    """
    if helptext is None:
        helptext = 'Output format. Choices: table, json. Default: table.'

    def return_option_decorator(func):
        return click.option('--output',
                            '-o',
                            'output_format',
                            type=click.Choice(OUTPUT_FORMAT_CHOICES,
                                              case_sensitive=False),
                            default=OUTPUT_FORMAT_TABLE,
                            required=False,
                            help=helptext)(func)

    return return_option_decorator
