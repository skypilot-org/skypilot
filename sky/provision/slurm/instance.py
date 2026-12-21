"""Slurm instance provisioning."""

import json
import math
import os
import re
import shlex
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Type, Union
import uuid

import colorama

from sky import exceptions
from sky import global_user_state
from sky import sky_logging
from sky import skypilot_config
from sky.adaptors import slurm
from sky.provision import common
from sky.provision import constants
from sky.provision.slurm import utils as slurm_utils
from sky.skylet import constants as skylet_constants
from sky.skylet import job_lib
from sky.utils import command_runner
from sky.utils import common_utils
from sky.utils import env_options
from sky.utils import rich_utils
from sky.utils import status_lib
from sky.utils import subprocess_utils
from sky.utils import timeline
from sky.utils import ux_utils

logger = sky_logging.init_logger(__name__)

PROVISION_SCRIPTS_DIRECTORY_NAME = '.sky_provision'
SNAPSHOT_DIRECTORY_NAME = '.sky_snapshots'
SNAPSHOT_MANIFEST_FILENAME = 'manifest.json'
SNAPSHOT_JOB_DB_FILENAME = 'jobs.db'
SNAPSHOT_GENERATIONS_DIRECTORY_NAME = 'generations'
SNAPSHOT_MANIFEST_VERSION = 1
_CONTAINER_KEEPER_STEP_NAME = 'sky-container-keeper'
_SKYLET_KEEPER_STEP_NAME = 'sky-skylet-keeper'


def _sbatch_log_path(base_dir: str, job_id: str) -> str:
    return f'{base_dir}/{PROVISION_SCRIPTS_DIRECTORY_NAME}/slurm-{job_id}.out'


POLL_INTERVAL_SECONDS = 2
# A Slurm status query opens one SSH command per state, so keep this lower than
# the Kubernetes equivalent. The retry is only used when an entire status
# round returns no jobs and no stopped snapshot is found.
_MAX_QUERY_INSTANCES_RETRIES = 2
_QUERY_INSTANCES_RETRY_INTERVAL_SECONDS = 0.5
# Default KillWait is 30 seconds, so we add some buffer time here.
_JOB_TERMINATION_TIMEOUT_SECONDS = 60
# How long to give the batch script's TERM trap to run cleanup and exit
# before escalating to a plain scancel. Matches Slurm's default KillWait,
# the grace Slurm itself gives between SIGTERM and SIGKILL.
_TERMINATION_GRACE_PERIOD_SECONDS = 30
# Workloads get longer than Slurm's default 30-second KillWait to finish their
# TERM handlers before the stop path escalates individual steps to KILL.
_WORKLOAD_STEP_TERM_GRACE_PERIOD_SECONDS = 40
_WORKLOAD_STEP_DRAIN_TIMEOUT_SECONDS = 120
_WORKLOAD_KEEPER_STEP_NAMES = frozenset({
    _CONTAINER_KEEPER_STEP_NAME,
    _SKYLET_KEEPER_STEP_NAME,
})

# Terminal states where scancel is not needed or will fail.
_TERMINAL_JOB_STATES = {
    'COMPLETED', 'CANCELLED', 'FAILED', 'TIMEOUT', 'NODE_FAIL', 'PREEMPTED',
    'SPECIAL_EXIT'
}
# States where the job holds an allocation that a graceful termination is
# not guaranteed to release, so teardown must verify the job exits and
# escalate if it does not.
_ESCALATION_JOB_STATES = {'RUNNING', 'SUSPENDED'}
# States that mean the job is on its way out: terminal, or COMPLETING
# (Slurm is already tearing it down).
_EXITING_JOB_STATES = _TERMINAL_JOB_STATES | {'COMPLETING'}

# sbatch options that SkyPilot controls and must not be overridden by users.
# These are either set dynamically based on the resource spec, or are required
# for SkyPilot's job lifecycle management.
_SBATCH_PROTECTED_OPTIONS = frozenset({
    'job-name',
    'output',
    'error',
    'nodes',
    'wait-all-nodes',
    # A user `requeue` directive is emitted after `no-requeue` and would
    # override it.
    'no-requeue',
    'requeue',
    'cpus-per-task',
    'mem',
    'partition',
    # The job is submitted held and released once its shape is verified, so
    # a user hold would be released along with it.
    'hold',
})
# sbatch options that set the per-node CPU minimum Slurm reports as
# MinCPUsNode: --ntasks* multiply it by the tasks per node, and --mincpus
# sets it outright. --gpus-per-task and --tres-per-task make Slurm infer the
# tasks per node from the per-node GPU count, which multiplies the CPUs per
# task into the minimum. They are not protected, so a user may set them, and
# a MinCPUsNode above the CPUs per task is then the requested shape, not a
# changed one. Keys are spelled as _build_custom_sbatch_directives
# normalizes them (underscores become hyphens).
_SBATCH_MIN_CPUS_NODE_OPTIONS = frozenset({
    'ntasks',
    'ntasks-per-node',
    'ntasks-per-socket',
    'ntasks-per-core',
    'ntasks-per-gpu',
    'ntasks-per-tres',
    'gpus-per-task',
    'tres-per-task',
    'mincpus',
})
# Merged into the --gres directive SkyPilot writes for the GPUs, so that
# non-GPU GRES (e.g. local scratch disk) can be requested alongside them.
_SBATCH_GRES_OPTION = 'gres'

_PYXIS_MOUNT_PATH_PATTERN = re.compile(
    r'/(?:[A-Za-z0-9._~+@%=/\-]|\$[A-Za-z_][A-Za-z0-9_]*)*')


def _validate_pyxis_mount_path(path: str, field: str) -> None:
    """Validate a path before interpolating it into --container-mounts."""
    if not (isinstance(path, str) and
            _PYXIS_MOUNT_PATH_PATTERN.fullmatch(path)):
        raise ValueError(
            f'Invalid Pyxis container mount {field} path {path!r}. Paths must '
            'be absolute and contain only safe POSIX path characters or '
            'simple $VARNAME expansions.')


def _build_custom_sbatch_directives(sbatch_options: Dict[str, Any]) -> str:
    """Build #SBATCH directive lines from user-supplied sbatch_options.

    Args:
        sbatch_options: Dict mapping sbatch option names to values.

    Returns:
        A string of #SBATCH directives, one per line. Protected options
        managed by SkyPilot are skipped with a warning.
    """
    if not sbatch_options:
        return ''

    # Normalize: replace underscores with hyphens (sbatch uses hyphens).
    normalized = {k.replace('_', '-'): v for k, v in sbatch_options.items()}

    # Warn and skip protected options.
    conflicting = set(normalized.keys()) & _SBATCH_PROTECTED_OPTIONS
    if conflicting:
        logger.warning(
            f'{colorama.Fore.YELLOW}Ignoring protected sbatch options '
            f'managed by SkyPilot: {sorted(conflicting)}. Remove them '
            f'from slurm.sbatch_options in ~/.sky/config.yaml.'
            f'{colorama.Style.RESET_ALL}')
        for key in conflicting:
            del normalized[key]

    # Build directive lines.
    lines = []
    for key in sorted(normalized):
        if key == _SBATCH_GRES_OPTION:
            # Emitted by _build_gres_directive().
            continue
        value = normalized[key]
        if value is None or value is False:
            continue
        # Defense in depth: schema validation rejects newlines, but
        # guard here too to prevent script injection.
        str_value = str(value)
        if '\n' in key or '\n' in str_value:
            raise ValueError(
                f'Newline characters are not allowed in sbatch options: '
                f'{key!r}={str_value!r}')
        if key in ('time', 't'):
            slurm_utils.validate_sbatch_time(str_value)
        if value is True:
            lines.append(f'#SBATCH --{key}')
        else:
            lines.append(f'#SBATCH --{key}={value}')
    if not lines:
        return ''
    # Prefix with newline so it slots in after other directives
    # in the provision script f-string.
    return '\n' + '\n'.join(lines)


def _build_gres_directive(sbatch_options: Dict[str, Any],
                          accelerator_type: Optional[str],
                          accelerator_count: int) -> str:
    """Build the ``#SBATCH --gres=...`` directive.

    Combines the GPUs SkyPilot requests for the resources with any non-GPU
    GRES from ``sbatch_options.gres`` (e.g. ``scratch:300G``) into a single
    ``--gres`` directive, so the two requests cannot conflict. GPU entries in
    ``sbatch_options.gres`` are skipped with a warning: GPUs come from the
    resources' accelerators.

    Returns the directive line (no trailing newline), or empty string when
    no GRES is requested.
    """
    gres = []
    if accelerator_count > 0:
        if (accelerator_type is not None and
                accelerator_type.upper() != 'NONE'):
            # Typed GRES: gpu:<type>:<count>
            gres.append(f'gpu:{accelerator_type}:{accelerator_count}')
        else:
            # GRES without GPU type: gpu:<count>
            gres.append(f'gpu:{accelerator_count}')

    user_value = None
    for key, value in sbatch_options.items():
        if key.replace('_', '-') == _SBATCH_GRES_OPTION:
            user_value = value
    if user_value is not None and not isinstance(user_value, str):
        # The schema allows booleans and numbers for sbatch options, but
        # neither names a GRES: `gres: true` would request a GRES named
        # `True`.
        if user_value is not False:
            logger.warning(
                f'{colorama.Fore.YELLOW}Ignoring slurm.sbatch_options.gres '
                f'{user_value!r}: expected a GRES string such as '
                f'"scratch:300G".{colorama.Style.RESET_ALL}')
        user_value = None
    if user_value is not None:
        # Defense in depth: schema validation rejects newlines, but guard
        # here too to prevent script injection.
        if '\n' in user_value:
            raise ValueError(
                f'Newline characters are not allowed in sbatch options: '
                f'{_SBATCH_GRES_OPTION!r}={user_value!r}')
        for entry in user_value.split(','):
            entry = entry.strip()
            if not entry:
                continue
            if entry.split(':', 1)[0] == 'gpu':
                logger.warning(
                    f'{colorama.Fore.YELLOW}Ignoring GPU GRES {entry!r} in '
                    'slurm.sbatch_options.gres. Request GPUs with '
                    f'resources.accelerators instead.{colorama.Style.RESET_ALL}'
                )
                continue
            gres.append(entry)

    if not gres:
        return ''
    return f'#SBATCH --gres={",".join(gres)}'


def _compute_time_directive(sbatch_options: Dict[str, Any],
                            partition_info: 'slurm.SlurmPartition',
                            partition: str) -> str:
    """Compute the auto-generated ``#SBATCH --time=...`` directive.

    Priority: user-supplied > partition MaxTime > partition DefaultTime >
    warn-and-omit. The MaxTime-before-DefaultTime ordering preserves
    longstanding behavior (pre-existing code always emitted
    ``--time={MaxTime}`` and ignored ``DefaultTime``). DefaultTime is
    only consulted when MaxTime is UNLIMITED — emitting
    ``--time=UNLIMITED`` is the #9370 footgun (backfill scheduler
    refuses to schedule ahead of maintenance reservations).

    TODO(kevin): consider preferring DefaultTime over MaxTime. Arguments:
    (1) matches Slurm's own default-resolution order; (2) DefaultTime
    is the more intentional admin signal — MaxTime is usually the
    ceiling, DefaultTime is "what a typical job should get";
    (3) friendlier to the backfill scheduler; (4) less surprising for
    admins who explicitly configured DefaultTime.

    Returns the directive line (no trailing newline), or empty string
    when no auto-generated directive should be emitted (user supplied
    their own, or DefaultTime path, or warn path).
    """
    # Match _build_custom_sbatch_directives' emit criteria: None and False
    # are skipped there (the convention for boolean-shaped options like
    # `exclusive: false`), so we treat them the same way here. Otherwise
    # `time: false` would suppress both the user's directive AND the auto
    # fallback, silently bypassing the safety net.
    user_supplied_time = any(
        sbatch_options.get(k) not in (None, False) for k in ('time', 't'))
    if user_supplied_time:
        return ''
    # MaxTime first: preserve pre-existing behavior for partitions where
    # MaxTime is set.
    if partition_info.maxtime is not None:
        max_time = slurm_utils.format_slurm_duration(partition_info.maxtime)
        return f'#SBATCH --time={max_time}'
    # MaxTime is UNLIMITED / NONE. Fall back to DefaultTime (the #9370
    # fix path) so Slurm doesn't see --time=UNLIMITED.
    if partition_info.default_time is not None:
        return ''
    logger.warning(
        f'Partition {partition!r} has no MaxTime or DefaultTime configured. '
        'Submitting without --time may cause the job to hang behind '
        'maintenance reservations. Set slurm.sbatch_options.time in your '
        'task YAML or in ~/.sky/config.yaml.')
    return ''


def _build_sbatch_directives(sbatch_options: Dict[str, Any],
                             partition_info: 'slurm.SlurmPartition',
                             partition: str) -> str:
    """Combine auto-generated and user-supplied ``#SBATCH`` directives.

    Returns a string with a leading newline so it slots into the sbatch
    script f-string after the pre-existing directives, or empty string
    when nothing to emit.
    """
    user_block = _build_custom_sbatch_directives(sbatch_options)
    auto_time = _compute_time_directive(sbatch_options, partition_info,
                                        partition)
    if not auto_time:
        return user_block
    # user_block is either '' or '\n#SBATCH ...' (leading \n, no trailing).
    return '\n' + auto_time + user_block


def _plain_count(value: str) -> int:
    """The value of a Slurm count field such as CPUs/Task ('8' -> 8)."""
    if re.fullmatch(r'\d+', value or '') is None:
        raise ValueError(f'not a count: {value!r}')
    return int(value)


def _node_count_range(value: str) -> Tuple[int, int]:
    """The (min, max) of a NumNodes field ('2' -> (2, 2), '1-2' -> (1, 2))."""
    match = re.fullmatch(r'(\d+)(?:-(\d+))?', value or '')
    if match is None:
        raise ValueError(f'not a node count: {value!r}')
    low = int(match.group(1))
    high = int(match.group(2)) if match.group(2) is not None else low
    return low, high


def _requested_memory_gb(memory: Any) -> float:
    """The memory the batch script requests with --mem, in GB; 0 if none."""
    try:
        return max(float(memory), 0.0)
    except (TypeError, ValueError):
        return 0.0


def _min_cpus_node_set_by_user(sbatch_options: Dict[str, Any]) -> bool:
    """Whether user sbatch options set the per-node CPU minimum themselves.

    Slurm reports the minimum as MinCPUsNode, which options such as
    --ntasks-per-node or --mincpus raise legitimately (see
    _SBATCH_MIN_CPUS_NODE_OPTIONS), and which --gpus-per-task raises by
    making Slurm infer the tasks per node from the GPUs per task, so a value
    above the CPUs per task is then not a changed shape. A value of None or
    False means the option is not emitted, so it does not count as set.
    """
    for key, value in sbatch_options.items():
        if (key.replace('_', '-') in _SBATCH_MIN_CPUS_NODE_OPTIONS and
                value not in (None, False)):
            return True
    return False


def _cancel_quietly(client: 'slurm.SlurmClient',
                    job_id: str,
                    warn: bool = True) -> bool:
    """Cancel a job, logging rather than raising on failure.

    Args:
        warn: Log a failure as a warning, with the scancel to run. Callers
            that put the outcome in an error message pass False, so the
            advice is not printed twice.

    Returns:
        Whether the job was cancelled.
    """
    try:
        client.cancel_job(job_id)
        return True
    except Exception as e:  # pylint: disable=broad-except
        if warn:
            logger.warning(f'Failed to cancel Slurm job {job_id}: {e}. '
                           f'Cancel it manually with: scancel {job_id}')
        else:
            logger.debug(f'Failed to cancel Slurm job {job_id}: {e}')
        return False


# What is known about a job when it is cancelled, for the error message.
_HELD = 'held'  # Just read as held: it has not started.
_NOT_HELD = 'not held'  # Just read as not held: it may be running.
_UNKNOWN = 'unknown'  # Not read, or its release failed: it may be either.


def _cancel_and_describe(client: 'slurm.SlurmClient', job_id: str,
                         known_state: str) -> str:
    """Cancel a job and say, for an error message, how that went.

    Args:
        known_state: _HELD, _NOT_HELD or _UNKNOWN: what is known about the
            job, which decides what the message may claim.

    Returns:
        One or two sentences on the outcome, with what to run if the cancel
        failed.
    """
    if _cancel_quietly(client, job_id, warn=False):
        if known_state == _HELD:
            return f'Slurm job {job_id} was cancelled before it started.'
        return f'Slurm job {job_id} was cancelled.'
    if known_state == _HELD:
        return (f'Slurm job {job_id} could not be cancelled and is still held; '
                f'cancel it with `scancel {job_id}`.')
    if known_state == _NOT_HELD:
        return (
            f'Slurm job {job_id} could not be cancelled and may be running; '
            f'cancel it with `scancel {job_id}`.')
    return (f'Slurm job {job_id} could not be cancelled, and its state is '
            f'unknown; check it with `squeue -j {job_id}` and cancel it with '
            f'`scancel {job_id}`.')


class _Refusal(Exception):
    """Why a held job is not released. Never leaves _release_if_request_kept.

    Carries what to raise instead, so that the job is cancelled, and the
    outcome told, in one place.
    """

    def __init__(self,
                 error_type: Type[Exception],
                 message: str,
                 known_state: Optional[str],
                 detail: str = '') -> None:
        """Args:
            error_type: The exception to raise.
            message: Its message, before the cancellation outcome.
            known_state: What is known about the job (see
                _cancel_and_describe), or None if there is nothing left to
                cancel.
            detail: Appended after the cancellation outcome.
        """
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.known_state = known_state
        self.detail = detail


def _release_if_request_kept(client: 'slurm.SlurmClient', job_id: str,
                             cluster_name: str, partition: str,
                             cpus_per_task: int, num_nodes: int, memory: Any,
                             sbatch_options: Dict[str, Any]) -> None:
    """Release a held job only if Slurm kept the requested shape.

    Slurm can adjust a job at submission: when the requested memory exceeds
    MaxMemPerCPU, it raises the CPUs per task, or, on Slurm <= 24.11.0
    without --ntasks-per-node, the per-node CPU minimum (MinCPUsNode)
    instead. The job would then run, and be accounted for, on resources the
    user never asked for. A held job already shows Slurm's adjusted shape
    and cannot start, so it is compared with the request here: if Slurm
    kept it, the job is released (or, if Slurm already dropped the hold,
    kept as it is); otherwise it is cancelled and the launch refused,
    before anything is allocated.

    Whatever stops the release, including a Ctrl-C, the job is cancelled
    rather than left behind, unless it is no longer pending or running.

    Args:
        sbatch_options: The user's slurm.sbatch_options. Options that set
            the per-node CPU minimum (see _SBATCH_MIN_CPUS_NODE_OPTIONS)
            make a raised MinCPUsNode part of the requested shape, so it is
            then not compared. A whole-node job (OverSubscribe=NO) skips the
            per-node minimum as well, as it is billed for whole nodes either
            way; its CPUs per task is still compared, since a raised value
            that does not match SLURM_TRES_PER_TASK makes the batch script's
            srun calls fail (Slurm 25.05+).

    Raises:
        exceptions.ProvisionUnsupportedError: Slurm changed the request, or
            its shape could not be parsed from `scontrol show job`. Failover
            blocks this candidate, which is this partition only, and tries
            the next; the error is not retried.
        RuntimeError: A Slurm command failed, the job was no longer pending
            or running, or an administrator held it; worth retrying.
    """
    refused = False
    try:
        try:
            _verify_and_release(client, job_id, cluster_name, partition,
                                cpus_per_task, num_nodes, memory,
                                sbatch_options)
        except _Refusal as refusal:
            outcome = ''
            if refusal.known_state is not None:
                outcome = ' ' + _cancel_and_describe(client, job_id,
                                                     refusal.known_state)
            refused = True
            raise refusal.error_type(
                f'{refusal.message}{outcome}{refusal.detail}'
            ) from refusal.__cause__
    except BaseException:
        if not refused:
            # Interrupted, e.g. by a Ctrl-C, before the job was released or
            # the refusal handled.
            _cancel_quietly(client, job_id)
        raise


def _is_user_held(fields: Dict[str, str]) -> bool:
    """Whether `scontrol show job` fields show a job pending under a hold
    its user can release.

    A held job has priority 0. Its reason is normally JobHeldUser, but Slurm
    keeps some earlier reasons (e.g. BadConstraints) on a priority-0 job, so
    the priority is read as well. A hold by an administrator (JobHeldAdmin)
    is not one the user can release.
    """
    if (fields.get('JobState') != 'PENDING' or
            fields.get('Reason') == 'JobHeldAdmin'):
        return False
    return (fields.get('Reason') == 'JobHeldUser' or
            fields.get('Priority') == '0')


def _check_shape(fields: Dict[str, str], job_id: str, cluster_name: str,
                 partition: str, cpus_per_task: int, num_nodes: int,
                 memory: Any, sbatch_options: Dict[str, Any],
                 known_state: str) -> None:
    """Compare a job's `scontrol show job` fields with the request.

    See _verify_and_release for what is compared and why.

    Raises:
        _Refusal: ProvisionUnsupportedError if Slurm changed the shape or it
            cannot be parsed.
    """
    state = fields.get('JobState')
    # OverSubscribe=NO is exactly the whole-node cases: user --exclusive, or
    # a partition with OverSubscribe=EXCLUSIVE. (--exclusive=user/mcs/topo
    # prints USER/MCS/TOPO and is not whole-node.) The held job's own field
    # is authoritative rather than sbatch_options, since it also covers
    # exclusive partitions.
    whole_node = fields.get('OverSubscribe') == 'NO'
    if whole_node:
        logger.debug(f'Slurm job {job_id} takes whole nodes (OverSubscribe=NO)'
                     '; its per-node CPU minimum is not compared, as the job '
                     'is allocated and billed for every CPU on each node '
                     'either way.')
    try:
        slurm_cpus_per_task = _plain_count(fields.get('CPUs/Task', ''))
        slurm_min_cpus_node = None
        # On Slurm <= 24.11.0, a memory request above MaxMemPerCPU raises
        # MinCPUsNode rather than CPUs/Task when no --ntasks-per-node is
        # set, so the per-node minimum is checked as well. An output
        # without the field cannot be checked, options the user set may
        # raise it legitimately, and a whole-node job is billed for every
        # CPU on each node either way.
        if (not whole_node and 'MinCPUsNode' in fields and
                not _min_cpus_node_set_by_user(sbatch_options)):
            slurm_min_cpus_node = _plain_count(fields['MinCPUsNode'])
        slurm_num_nodes = fields.get('NumNodes', '')
        slurm_node_range = _node_count_range(slurm_num_nodes)
    except ValueError as e:
        raise _Refusal(exceptions.ProvisionUnsupportedError,
                       f'Could not read the shape Slurm gave job {job_id} '
                       f'for cluster {cluster_name!r}, so the launch was '
                       'refused.',
                       known_state,
                       detail=f' Error: {e}') from e

    changes = []
    if slurm_cpus_per_task != cpus_per_task:
        changes.append(f'{slurm_cpus_per_task} CPUs per task instead of the '
                       f'{cpus_per_task} requested')
    # A range (e.g. 1-2) lets Slurm schedule the job on more nodes than were
    # requested, so both ends must match the request. Checked even for a
    # whole-node job: its node count is still its shape.
    if slurm_node_range != (num_nodes, num_nodes):
        changes.append(f'{slurm_num_nodes} nodes instead of the {num_nodes} '
                       'requested')
    # A smaller MinCPUsNode is not an over-allocation, so only a greater one
    # is a changed shape.
    min_cpus_node_raised = (slurm_min_cpus_node is not None and
                            slurm_min_cpus_node > cpus_per_task)
    if min_cpus_node_raised:
        changes.append(f'{slurm_min_cpus_node} CPUs per node instead of the '
                       f'{cpus_per_task} requested')
    if changes:
        hint = ''
        # Only a --mem request can make Slurm raise the CPUs for MaxMemPerCPU;
        # without one (the batch script then sends no --mem) the cause is
        # something else, and naming the memory would mislead.
        if ((slurm_cpus_per_task > cpus_per_task or min_cpus_node_raised) and
                _requested_memory_gb(memory)):
            memory_gb = common_utils.format_float(_requested_memory_gb(memory))
            # Newer Slurm raises both; the larger value is the one that fits
            # the memory under MaxMemPerCPU.
            raised_cpus = max(slurm_cpus_per_task, slurm_min_cpus_node or 0)
            hint = (f' This usually means that the job\'s memory '
                    f'({memory_gb} GB) exceeds what {cpus_per_task} CPUs may '
                    f'use under MaxMemPerCPU, set for partition {partition!r} '
                    f'or for the whole cluster. Request --cpus '
                    f'{raised_cpus}, or less --memory.')
        # Pending (held or not), it has not started: Slurm would run it so.
        verb = 'would run' if state == 'PENDING' else 'runs'
        raise _Refusal(exceptions.ProvisionUnsupportedError,
                       f'Slurm {verb} cluster {cluster_name!r} on partition '
                       f'{partition!r} with {" and ".join(changes)}, so the '
                       'launch was refused there rather than run (and '
                       'accounted) on resources that were not requested.',
                       known_state,
                       detail=hint)


def _verify_and_release(client: 'slurm.SlurmClient', job_id: str,
                        cluster_name: str, partition: str, cpus_per_task: int,
                        num_nodes: int, memory: Any,
                        sbatch_options: Dict[str, Any]) -> None:
    """Check a submitted job's state and shape in one read, then release it.

    The job was submitted held. If it still is, its CPUs per task, per-node
    CPU minimum (MinCPUsNode) and node count are compared with the request,
    and it is released if they match. If Slurm already let it go (e.g. a
    job_submit plugin dropped the hold), there is nothing to release, but
    the shape is checked all the same.

    A whole-node job (OverSubscribe=NO: user --exclusive, or a partition
    with OverSubscribe=EXCLUSIVE) skips the per-node CPU minimum
    (MinCPUsNode): it is allocated and billed for every CPU on each node
    either way. Its CPUs per task is still compared, because a raised value
    that does not match SLURM_TRES_PER_TASK makes the batch script's srun
    calls fail (Slurm 25.05+). The node count is compared whatever the job's
    exclusivity.

    Args:
        sbatch_options: The user's slurm.sbatch_options; options that set
            the per-node CPU minimum (see _min_cpus_node_set_by_user) make
            a raised MinCPUsNode part of the requested shape, so it is then
            not compared.

    Raises:
        _Refusal: The job is not to be released, with what to raise instead.
            The caller cancels the job when there is one to cancel.
    """
    try:
        fields = client.get_job_fields(job_id)
    except Exception as e:  # pylint: disable=broad-except
        raise _Refusal(RuntimeError,
                       f'Could not read Slurm job {job_id} for cluster '
                       f'{cluster_name!r} to check its shape.',
                       _UNKNOWN,
                       detail=f' Error: {e}') from e

    state = fields.get('JobState')
    reason = fields.get('Reason')
    held = _is_user_held(fields)
    if state is None:
        raise _Refusal(
            RuntimeError, f'`scontrol show job` gave no state for Slurm job '
            f'{job_id} of cluster {cluster_name!r}.', _UNKNOWN)
    if state == 'PENDING' and reason == 'JobHeldAdmin':
        # Submitted with --hold, the job's own hold is a user hold; an
        # operator must have held it since (scontrol hold). That says nothing
        # about the partition, and the user cannot release it.
        raise _Refusal(
            RuntimeError, f'Slurm job {job_id} of cluster {cluster_name!r} '
            'was held by an administrator after it was submitted, so '
            'SkyPilot cannot release it.', _HELD)
    if not held and state not in ('PENDING', 'CONFIGURING', 'RUNNING'):
        # Cancelled, ended, or suspended by someone else: nothing to check
        # or release. Whatever is left of it is torn down with the cluster.
        raise _Refusal(
            RuntimeError, f'Slurm job {job_id} of cluster {cluster_name!r} '
            f'is {state}, not held as submitted, so it was not checked or '
            'released.', None)
    # What may be claimed about the job if it is cancelled.
    known_state = _HELD if held else _NOT_HELD

    _check_shape(fields, job_id, cluster_name, partition, cpus_per_task,
                 num_nodes, memory, sbatch_options, known_state)

    if not held:
        logger.debug(f'Slurm job {job_id} was not held ({state}, {reason}); '
                     'its shape matches the request, so it is kept.')
        return
    try:
        client.release_job(job_id)
    except Exception as e:  # pylint: disable=broad-except
        raise _Refusal(RuntimeError,
                       f'Could not release held Slurm job {job_id} for '
                       f'cluster {cluster_name!r}.',
                       _UNKNOWN,
                       detail=f' Error: {e}') from e


def _submit_held(slurm_cluster: str) -> bool:
    """Whether to submit a cluster's job held (`slurm.submit_held`).

    Default True. A site whose job_submit plugin refuses a user's
    `scontrol release` sets it False: the job is then submitted unheld and
    its shape is checked as soon as it is submitted, as for a job whose hold
    a plugin dropped (_verify_and_release); a changed job is cancelled.
    """
    return bool(
        skypilot_config.get_effective_region_config(cloud='slurm',
                                                    region=slurm_cluster,
                                                    keys=('submit_held',),
                                                    default_value=True))


def _submit_job(client: 'slurm.SlurmClient', partition: str, job_name: str,
                script_path: str, slurm_cluster: str) -> str:
    """Submits a cluster's job, held unless `slurm.submit_held` is false.

    If the submission returns no job ID, any job Slurm lists under the
    cluster's job name is cancelled (_cancel_unconfirmed_submission). The
    submission can fail after Slurm accepted the job: e.g. a Ctrl-C or an
    API request cancellation interrupts it before sbatch's reply arrives, or
    the reply cannot be parsed. Without this, such a job would be left
    behind, and if it was submitted unheld, it would take nodes unverified.
    """
    hold = _submit_held(slurm_cluster)
    try:
        return client.submit_job(partition, job_name, script_path, hold=hold)
    except BaseException:
        _cancel_unconfirmed_submission(client, job_name)
        raise


def _cancel_unconfirmed_submission(client: 'slurm.SlurmClient',
                                   job_name: str) -> None:
    """Cancel the jobs Slurm lists under a cluster's job name.

    Called when a submission returned no job ID. A job is only submitted
    when Slurm lists none under the cluster's name (the reuse path in
    _create_virtual_instance takes any that exists), so a job listed now
    was created by that submission.
    """
    try:
        job_ids = client.query_jobs(job_name,
                                    ['pending', 'configuring', 'running'])
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(
            f'The Slurm job submission for {job_name!r} did not complete, '
            f'and whether Slurm accepted it could not be checked: {e}. Check '
            f'with `squeue --me --name {job_name}` and cancel any job listed.')
        return
    for job_id in job_ids:
        logger.warning(f'Cancelling Slurm job {job_id}: it was submitted for '
                       f'{job_name!r}, but its submission did not complete.')
        _cancel_quietly(client, job_id)


def _check_reused_job(client: 'slurm.SlurmClient', job_id: str,
                      cluster_name: str, partition: str, cpus_per_task: int,
                      num_nodes: int, memory: Any,
                      sbatch_options: Dict[str, Any]) -> None:
    """Check a reused job's shape before it is waited on.

    With `slurm.submit_held: false`, a launch that died between submitting
    its job and checking it (_release_if_request_kept) leaves a job that is
    neither held nor checked. Reusing it, e.g. on `sky start`, would accept
    a shape Slurm changed. So its shape is compared with the request as a
    new job's is (_check_shape), whatever its state: one Slurm changed, or
    that cannot be parsed, is cancelled and the launch refused.

    If the job cannot be read, it is reused unchecked, with a warning, as it
    was before this check: failing the launch would make the provisioner
    tear the cluster down, losing an allocation that may be fine, or a
    running cluster's.

    Raises:
        exceptions.ProvisionUnsupportedError: Slurm changed the shape, or it
            cannot be parsed; the job was cancelled.
    """
    try:
        fields = client.get_job_fields(job_id)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Could not read Slurm job {job_id} of cluster '
                       f'{cluster_name!r} to check its shape before reusing '
                       f'it; it is reused unchecked. Error: {e}')
        return
    known_state = _HELD if _is_user_held(fields) else _NOT_HELD
    try:
        _check_shape(fields, job_id, cluster_name, partition, cpus_per_task,
                     num_nodes, memory, sbatch_options, known_state)
    except _Refusal as refusal:
        outcome = ' ' + _cancel_and_describe(client, job_id, known_state)
        raise refusal.error_type(f'{refusal.message}{outcome}{refusal.detail}'
                                ) from refusal.__cause__


def _is_left_held(client: 'slurm.SlurmClient', job_id: str) -> bool:
    """Whether a reused job is pending under a user hold (_is_user_held).

    A launch submits its job held and releases it once verified, so a launch
    that died in between leaves its job like this. `hold` is a protected
    option in slurm.sbatch_options, so such a hold is normally SkyPilot's
    own. A job whose fields cannot be read is not taken to be held.
    """
    try:
        fields = client.get_job_fields(job_id)
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Could not check Slurm job {job_id} for a hold: {e}')
        return False
    return _is_user_held(fields)


def _wait_for_job_nodes(
    client: 'slurm.SlurmClient',
    job_id: str,
    timeout: int,
    partition: str,
    on_pending: Callable[[str, Optional[str], Optional[int]], None],
    poll_interval: float = slurm_utils.DEFAULT_POLL_INTERVAL_SECONDS,
    max_poll_interval: float = slurm_utils.DEFAULT_MAX_POLL_INTERVAL_SECONDS,
) -> None:
    """Wait for a Slurm job to have nodes allocated.

    Each round runs several squeue commands, and a job can stay pending for
    hours, so the wait between rounds starts at poll_interval and doubles up
    to max_poll_interval, resetting whenever the job's state changes.

    Args:
        client: The Slurm client to use for queries.
        job_id: The Slurm job ID.
        timeout: Maximum time to wait in seconds. If negative, wait
            indefinitely.
        partition: Optional partition name for querying pending job count.
        on_pending: Optional callback invoked when the job is pending or
            configuring. Called with (state, reason, pending_count) where
            reason and pending_count may be None.
        poll_interval: Seconds before the first re-query.
        max_poll_interval: Upper bound for the backed-off interval.
    """
    start_time = time.time()
    last_state = None
    interval = poll_interval

    while True:
        state = client.get_job_state(job_id)

        if state != last_state:
            logger.debug(f'Job {job_id} state: {state}')
            last_state = state
            interval = poll_interval

        if state is None:
            raise RuntimeError(f'Job {job_id} not found. It may have been '
                               'cancelled or failed.')

        if state in ('COMPLETED', 'CANCELLED', 'FAILED', 'TIMEOUT'):
            raise RuntimeError(f'Job {job_id} terminated with state {state} '
                               'before nodes were allocated.')

        # Checked before the pending branch, not after: the state read above
        # can say CONFIGURING (or PENDING) while the nodes are granted moments
        # later in this same iteration, and recording a pending reason then
        # would write it in the same second as the caller's node-allocated
        # event. transitioned_at is whole seconds, so those two rows would tie
        # with nothing but the database's collation to separate them -- the
        # thing the two event types exist to avoid.
        if client.check_job_has_nodes(job_id):
            logger.debug(f'Job {job_id} has nodes allocated')
            return
        # Checked after the node check so the round at the deadline counts.
        if timeout >= 0 and time.time() - start_time >= timeout:
            break

        if state in ('PENDING', 'CONFIGURING') and on_pending is not None:
            try:
                reason = client.get_job_reason(job_id)
                pending_count: Optional[int] = None
                if partition is not None:
                    pending_count = client.get_pending_job_count(
                        partition, exclude_job_id=job_id)
                    if pending_count < 0:
                        pending_count = None
                on_pending(state, reason, pending_count)
            except Exception as e:  # pylint: disable=broad-except
                logger.debug(f'Failed to get pending status for job '
                             f'{job_id}: {e}')

        if timeout >= 0:
            interval = min(interval, timeout - (time.time() - start_time))
        time.sleep(max(0, interval))
        interval = min(interval * 2, max_poll_interval)

    raise TimeoutError(f'Job {job_id} did not get nodes allocated within '
                       f'{timeout} seconds. Last state: {last_state}')


def _record_pending_reason(cluster_name: str, reason: Optional[str],
                           partition: Optional[str]) -> None:
    """Persist the squeue pending reason as a cluster launch-progress event.

    The spinner is transient; this makes the reason visible in `sky jobs queue
    -v` details and in the job's event timeline. Only the reason is
    recorded (not the pending count) so nop_if_duplicate collapses repeated
    polls into one event.

    The partition rides along because a reader has no other way to get it: by
    the time anyone looks at the event the allocation may be gone, and Slurm's
    reason code alone ('Resources') cannot say *where* the job was waiting.
    Deliberately not recorded: node counts. They are a snapshot, and a
    "3 idle nodes" claim still sitting in the event log an hour later is worse
    than no claim -- a reader that wants counts should ask for them now.
    """
    if not reason:
        return
    detail = f'pending: {reason}'
    if partition:
        detail += f'; partition: {partition}'
    try:
        global_user_state.add_cluster_event(
            cluster_name,
            new_status=None,
            reason=f'Launching ({detail})',
            event_type=global_user_state.ClusterEventType.LAUNCH_PROGRESS,
            nop_if_duplicate=True,
        )
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to record pending reason for {cluster_name}: '
                     f'{e}')


def _record_allocation(cluster_name: str, slurm_cluster: str,
                       job_id: str) -> None:
    """Persist which Slurm allocation backs this cluster.

    The cluster row carries the same two facts -- its resources' region, and
    cluster_name_on_cloud on the handle -- but teardown removes it, while
    cluster events outlive it. Recording them is what lets a finished job
    still be asked what its allocation did, which is the whole reason to read
    sacct: it is the only source for a job squeue has already forgotten.

    Written at submission, so it survives a job cancelled while it was still
    queued -- the case most worth asking about afterwards.

    One event per allocation, by id: a recovery submits a new one and adds a
    row rather than replacing this one, so every attempt stays addressable.

    A DEBUG event rather than launch progress: which allocation backs a
    cluster is metadata. It never changes and the launch is not waiting on it,
    so it does not belong in the column that says what the launch *is* waiting
    on -- where it also landed in the same second as the first pending reason,
    leaving the database's collation to decide which of the two a reader saw.
    The launch-progress half is recorded once the nodes are granted, by which
    time it is strictly later than any pending reason.
    """
    try:
        global_user_state.add_cluster_event(
            cluster_name,
            new_status=None,
            reason=f'Slurm allocation {job_id} on {slurm_cluster}',
            event_type=global_user_state.ClusterEventType.DEBUG,
            nop_if_duplicate=True,
        )
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to record the Slurm allocation of '
                     f'{cluster_name}: {e}')


def _record_nodes_allocated(cluster_name: str, slurm_cluster: str,
                            job_id: str) -> None:
    """Record that the allocation has its nodes, as launch progress.

    Written once the wait returns, so `details` moves from why the queue was
    waiting to which allocation is now bootstrapping the runtime. The text
    leads with the transition rather than the id, because marking the end of
    the queue wait is what a reader watching that column is waiting for.
    """
    reason = (f'Launching (nodes allocated; Slurm job {job_id} '
              f'on {slurm_cluster})')
    try:
        global_user_state.add_cluster_event(
            cluster_name,
            new_status=None,
            reason=reason,
            event_type=global_user_state.ClusterEventType.LAUNCH_PROGRESS,
            nop_if_duplicate=True,
        )
    except Exception as e:  # pylint: disable=broad-except
        logger.debug(f'Failed to record the node allocation of '
                     f'{cluster_name}: {e}')


def _make_pending_callback(
    cluster_name: str,
    partition: Optional[str] = None,
) -> Callable[[str, Optional[str], Optional[int]], None]:
    """Callback for the pending phase of a Slurm allocation.

    Refreshes the launch spinner and records the squeue reason as a cluster
    event. Both are change-gated: the wait loop polls every few seconds, and
    the spinner message embeds the pending count (which moves far more often
    than the reason), so the two need separate memories.
    """
    last_status_msg: Optional[str] = None
    last_recorded_reason: Optional[str] = None

    def _on_pending(state: str, reason: Optional[str],
                    pending_count: Optional[int]) -> None:
        nonlocal last_status_msg, last_recorded_reason
        del state  # unused
        parts = []
        if reason:
            parts.append(f'pending: {reason}')
        if pending_count is not None and pending_count > 0:
            word = 'other' if pending_count == 1 else 'others'
            parts.append(f'{pending_count} {word} pending')
        msg = f'Launching ({", ".join(parts)})' if parts else 'Launching'
        status_msg = ux_utils.spinner_message(msg, cluster_name=cluster_name)
        if status_msg != last_status_msg:
            rich_utils.force_update_status(status_msg)
            last_status_msg = status_msg
        if reason != last_recorded_reason:
            _record_pending_reason(cluster_name, reason, partition)
            last_recorded_reason = reason

    return _on_pending


def _sky_cluster_home_dir(base_dir: str, cluster_name_on_cloud: str) -> str:
    """Returns the SkyPilot cluster's home directory path on the Slurm cluster.

    This path is assumed to be on a shared NFS mount accessible by all nodes.
    """
    return f'{base_dir}/.sky_clusters/{cluster_name_on_cloud}'


def _snapshot_dir(base_dir: str,
                  cluster_name_on_cloud: str,
                  snapshot_id: Optional[str] = None) -> str:
    """Returns the shared directory for a Slurm container snapshot."""
    # TODO(kevin): Verify that base_dir is on a shared filesystem (e.g., NFS)
    # visible to every allocated node before using it for snapshots.
    path = f'{base_dir}/{SNAPSHOT_DIRECTORY_NAME}/{cluster_name_on_cloud}'
    if snapshot_id is not None:
        if re.fullmatch(r'[0-9a-f]{32}', snapshot_id) is None:
            raise ValueError(f'Invalid Slurm snapshot ID: {snapshot_id!r}.')
        path = f'{path}/{snapshot_id}'
    return path


def _snapshot_manifest_path(snapshot_dir: str) -> str:
    return f'{snapshot_dir}/{SNAPSHOT_MANIFEST_FILENAME}'


def _snapshot_generation_dir(snapshot_dir: str, generation: str) -> str:
    return (f'{snapshot_dir}/{SNAPSHOT_GENERATIONS_DIRECTORY_NAME}/'
            f'{generation}')


def _snapshot_rank_path(generation_dir: str, rank: int) -> str:
    return f'{generation_dir}/rank{rank}.sqsh'


def _snapshot_job_db_path(generation_dir: str) -> str:
    return f'{generation_dir}/{SNAPSHOT_JOB_DB_FILENAME}'


def _run_on_login_node(
        login_node_runner: command_runner.CommandRunner,
        cmd: Union[str, List[str]],
        failure_message: str,
        tolerate_returncodes: Tuple[int, ...] = (),
) -> Tuple[int, str]:
    """Run a command on the login node and return (returncode, stdout).

    Raises on failure unless the exit code is in `tolerate_returncodes`,
    which is for commands that use dedicated exit codes to report state
    (e.g. `test -f`).
    """
    rc, stdout, stderr = login_node_runner.run(cmd,
                                               require_outputs=True,
                                               stream_logs=False)
    if rc not in tolerate_returncodes:
        subprocess_utils.handle_returncode(
            rc,
            cmd if isinstance(cmd, str) else shlex.join(cmd),
            failure_message,
            stderr=f'{stdout}\n{stderr}',
            stream_logs=False)
    return rc, stdout


def _file_exists_command(login_node_runner: command_runner.CommandRunner,
                         path: str) -> str:
    """Return 0 for a regular file, 1 for missing, and 2 for probe failure."""
    exists = login_node_runner.command_as_user(['test', '-f', path])
    missing = login_node_runner.command_as_user(['test', '!', '-f', path])
    # A successful predicate distinguishes file state from sudo/runuser failure,
    # even when login profiles or sudo emit unrelated output.
    return (f'if {exists}; then true; '
            f'elif {missing}; then (exit 1); else (exit 2); fi')


def _validate_snapshot_manifest(
        manifest: Any,
        expected_num_nodes: Optional[int] = None) -> Dict[str, Any]:
    """Validate a Slurm container snapshot manifest.

    The manifest stores only facts about the snapshot. The paths of the
    files it references are always derived from its generation (see
    `_manifest_paths`), so no path read from shared storage is ever
    trusted or embedded into a command.
    """
    if not isinstance(manifest, dict):
        raise RuntimeError('Slurm container snapshot manifest must be a JSON '
                           'object.')
    if manifest.get('version') != SNAPSHOT_MANIFEST_VERSION:
        raise RuntimeError(
            'Unsupported Slurm container snapshot manifest version: '
            f'{manifest.get("version")!r}.')
    generation = manifest.get('generation')
    if (not isinstance(generation, str) or
            re.fullmatch(r'[0-9a-f]{32}', generation) is None):
        raise RuntimeError('Slurm container snapshot manifest has an invalid '
                           f'generation: {generation!r}.')
    image_id = manifest.get('image_id')
    if not isinstance(image_id, str) or not image_id:
        raise RuntimeError('Slurm container snapshot manifest has no image ID.')
    nodes = manifest.get('nodes')
    if (not isinstance(nodes, list) or not nodes or
            not all(isinstance(node, str) and node for node in nodes)):
        raise RuntimeError('Slurm container snapshot manifest has an invalid '
                           f'source node list: {nodes!r}.')
    if expected_num_nodes is not None and len(nodes) != expected_num_nodes:
        raise RuntimeError(
            'Slurm container snapshot node count does not match the cluster: '
            f'manifest has {len(nodes)}, cluster requires '
            f'{expected_num_nodes}.')
    if not isinstance(manifest.get('has_job_db'), bool):
        raise RuntimeError('Slurm container snapshot manifest has no job '
                           'database entry.')
    return manifest


def _read_snapshot_manifest(
        login_node_runner: command_runner.CommandRunner,
        snapshot_dir: str,
        expected_num_nodes: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Read a snapshot manifest from the Slurm cluster's shared storage."""
    manifest_path = _snapshot_manifest_path(snapshot_dir)
    missing_exit_code = 44
    test_command = _file_exists_command(login_node_runner, manifest_path)
    read_command = login_node_runner.command_as_user(
        ['cat', '--', manifest_path])
    cmd = (f'{test_command}; rc=$?; '
           f'if [ "$rc" = 1 ]; then exit {missing_exit_code}; '
           f'elif [ "$rc" != 0 ]; then exit "$rc"; fi; {read_command}')
    rc, stdout = _run_on_login_node(
        login_node_runner,
        cmd,
        'Failed to read Slurm container snapshot manifest.',
        tolerate_returncodes=(missing_exit_code,))
    if rc == missing_exit_code:
        return None
    try:
        manifest = json.loads(stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError('Slurm container snapshot manifest is not valid '
                           f'JSON: {e}') from e
    return _validate_snapshot_manifest(manifest, expected_num_nodes)


def _manifest_paths(
        snapshot_dir: str,
        manifest: Dict[str, Any]) -> Tuple[List[str], Optional[str]]:
    """Derive the per-rank snapshot paths and job db path of a manifest."""
    generation_dir = _snapshot_generation_dir(snapshot_dir,
                                              manifest['generation'])
    rank_paths = [
        _snapshot_rank_path(generation_dir, rank)
        for rank in range(len(manifest['nodes']))
    ]
    job_db_path = (_snapshot_job_db_path(generation_dir)
                   if manifest['has_job_db'] else None)
    return rank_paths, job_db_path


def _write_snapshot_manifest(login_node_runner: command_runner.CommandRunner,
                             snapshot_dir: str, manifest: Dict[str,
                                                               Any]) -> None:
    """Atomically write a validated snapshot manifest to shared storage."""
    _validate_snapshot_manifest(manifest)
    manifest_path = _snapshot_manifest_path(snapshot_dir)
    remote_tmp_path = f'{manifest_path}.tmp'
    if isinstance(login_node_runner, command_runner.LocalProcessCommandRunner):
        # Inside the cluster (autostop), the shared filesystem is mounted
        # on the head node, so write the manifest directly.
        with open(remote_tmp_path, 'w', encoding='utf-8') as f:
            json.dump(manifest, f, sort_keys=True)
            f.write('\n')
        os.replace(remote_tmp_path, manifest_path)
        return
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json') as f:
        json.dump(manifest, f, sort_keys=True)
        f.write('\n')
        f.flush()
        login_node_runner.rsync(f.name,
                                remote_tmp_path,
                                up=True,
                                stream_logs=False)
    _run_on_login_node(login_node_runner,
                       ['mv', '-f', '--', remote_tmp_path, manifest_path],
                       'Failed to publish Slurm container snapshot manifest.')


def _run_on_login_node_best_effort(
    login_node_runner: command_runner.CommandRunner,
    cmd: Union[str, List[str]],
    failure_message: str,
) -> None:
    """Run a login-node command without letting its failure mask the result."""
    try:
        _run_on_login_node(login_node_runner, cmd, failure_message)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'{failure_message} '
                       f'{common_utils.format_exception(e, use_bracket=True)}')
        logger.debug('Full exception details:', exc_info=True)


def _remove_snapshot_path_best_effort(
    login_node_runner: command_runner.CommandRunner,
    path: str,
    description: str,
) -> None:
    """Remove an unreferenced snapshot path without masking the main result."""
    _run_on_login_node_best_effort(login_node_runner, ['rm', '-rf', '--', path],
                                   f'Failed to remove {description}.')


def _validate_snapshot_files(login_node_runner: command_runner.CommandRunner,
                             snapshot_dir: str, manifest: Dict[str,
                                                               Any]) -> None:
    """Raise if a file referenced by a snapshot manifest is missing."""
    rank_paths, job_db_path = _manifest_paths(snapshot_dir, manifest)
    labeled_paths = [
        (f'rank {rank}', path) for rank, path in enumerate(rank_paths)
    ]
    if job_db_path is not None:
        labeled_paths.append(('job database', job_db_path))
    missing = []
    for label, path in labeled_paths:
        rc, _ = _run_on_login_node(
            login_node_runner,
            _file_exists_command(login_node_runner, path),
            f'Failed to inspect the Slurm container snapshot ({label}).',
            tolerate_returncodes=(1,))
        if rc == 1:
            missing.append(f'{label}: {path}')
    if missing:
        raise RuntimeError('Slurm container snapshot is incomplete; missing ' +
                           ', '.join(missing) + '.')


def _sbatch_provision_script_path(base_dir: str,
                                  cluster_name_on_cloud: str) -> str:
    """Returns the path to the sbatch provision script on the login node."""
    # Put sbatch script in $HOME instead of /tmp as there can be
    # multiple login nodes, and different SSH connections
    # can land on different login nodes.
    return os.path.join(base_dir, PROVISION_SCRIPTS_DIRECTORY_NAME,
                        f'{cluster_name_on_cloud}.sh')


def _skypilot_runtime_dir(tmpdir: Optional[str],
                          cluster_name_on_cloud: str) -> str:
    """Returns the SkyPilot runtime directory path on the Slurm cluster."""
    tmp = tmpdir if tmpdir is not None else '/tmp'
    return os.path.join(tmp, cluster_name_on_cloud)


def _enroot_container_name_global_scope(cluster_name_on_cloud: str) -> str:
    """Get enroot container name when container_scope=global (the default)."""
    # Not publicly documented, but see:
    # https://github.com/NVIDIA/pyxis/blob/fb9c2d5a08a778346dd398d670deeb5a569904e5/pyxis_slurmstepd.c#L1104
    # Added in commit:
    # https://github.com/NVIDIA/pyxis/commit/a35027cf2ffa45cf702b117d215b1240aa6de22e
    return f'pyxis_{slurm_utils.pyxis_container_name(cluster_name_on_cloud)}'


def _enroot_container_name_job_scope(cluster_name_on_cloud: str,
                                     job_id: str) -> str:
    """Get enroot container name when container_scope=job."""
    return (f'pyxis_{job_id}_'
            f'{slurm_utils.pyxis_container_name(cluster_name_on_cloud)}')


def _make_slurm_client(provider_config: Dict[str, Any]) -> 'slurm.SlurmClient':
    ssh_config = provider_config['ssh']
    return slurm.SlurmClient(
        ssh_config['hostname'],
        int(ssh_config['port']),
        ssh_config['user'],
        ssh_config.get('private_key'),
        ssh_proxy_command=ssh_config.get('proxycommand'),
        ssh_proxy_jump=ssh_config.get('proxyjump'),
        identities_only=ssh_config.get('identities_only', False),
        slurm_user=provider_config.get('slurm_user'),
    )


def _make_login_node_runner(
    provider_config: Dict[str,
                          Any]) -> command_runner.SlurmLoginNodeCommandRunner:
    ssh_config = provider_config['ssh']
    identities_only = ssh_config.get('identities_only', False)
    return command_runner.SlurmLoginNodeCommandRunner(
        (ssh_config['hostname'], int(ssh_config['port'])),
        ssh_config['user'],
        ssh_config.get('private_key'),
        ssh_proxy_command=ssh_config.get('proxycommand'),
        ssh_proxy_jump=ssh_config.get('proxyjump'),
        enable_interactive_auth=True,
        disable_identities_only=not identities_only,
        slurm_user=provider_config.get('slurm_user'),
    )


def _make_client_and_login_runner(
    provider_config: Dict[str, Any],
    inside_slurm_cluster: bool,
) -> Tuple['slurm.SlurmClient', command_runner.CommandRunner]:
    """Build the client and runner used for Slurm control commands.

    Inside a Slurm allocation (skylet-driven autostop/autodown), the Slurm
    CLIs, the shared filesystem, and the allocation itself are reachable
    locally from the head node, and the client-side SSH key for the login
    node is not present on the cluster — so all commands run locally.
    """
    if inside_slurm_cluster:
        logger.debug('Running inside a Slurm cluster, using local execution')
        return (slurm.SlurmClient(is_inside_slurm_cluster=True),
                command_runner.LocalProcessCommandRunner())
    return (_make_slurm_client(provider_config),
            _make_login_node_runner(provider_config))


def _resolve_sky_base_dir(client: 'slurm.SlurmClient',
                          provider_config: Dict[str, Any]) -> str:
    """Resolve the shared base directory used for Slurm cluster state."""
    sky_base_dir = provider_config.get('sky_base_dir')
    if sky_base_dir is not None:
        if not isinstance(sky_base_dir, str) or not os.path.isabs(sky_base_dir):
            raise RuntimeError('Slurm sky_base_dir must be an absolute path, '
                               f'got {sky_base_dir!r}.')
        return sky_base_dir

    slurm_cluster = slurm_utils.get_slurm_cluster_from_config(provider_config)
    return slurm_utils.resolve_sky_base_dir(slurm_cluster, client)


def _resolve_skypilot_runtime_dir(client: 'slurm.SlurmClient',
                                  provider_config: Dict[str, Any],
                                  cluster_name_on_cloud: str,
                                  inside_slurm_cluster: bool = False) -> str:
    """Resolve the node-local SkyPilot runtime directory for a cluster."""
    if inside_slurm_cluster:
        # Skylet carries the runtime dir in its environment (attempt_skylet
        # serializes SKY_* variables into the keeper's start spec). A
        # config-based guess here could target an empty runtime directory
        # whose jobs database has never seen this cluster's jobs.
        runtime_dir = os.environ.get(
            skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY)
        if runtime_dir is None:
            raise RuntimeError(
                f'{skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY} is not set; '
                'cannot resolve the SkyPilot runtime directory from inside '
                'the cluster.')
        return runtime_dir
    slurm_cluster = slurm_utils.get_slurm_cluster_from_config(provider_config)
    tmpdir = skypilot_config.get_effective_region_config(cloud='slurm',
                                                         region=slurm_cluster,
                                                         keys=('tmpdir',),
                                                         default_value=None)
    if tmpdir is not None:
        # Resolve shell variables (e.g. $USER) in tmpdir using the remote
        # host's environment.
        tmpdir = slurm_utils.expand_path_vars(tmpdir, client.get_env())
        logger.debug(f'Resolved tmpdir: {tmpdir}')
    return _skypilot_runtime_dir(tmpdir, cluster_name_on_cloud)


def _allocation_exit_code_script(skypilot_runtime_dir: str) -> str:
    """Print the latest submitted job's exit code before deleting state."""
    db_path = f'{skypilot_runtime_dir}/.sky/jobs.db'
    export_runtime = (f'export {skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY}='
                      f'{shlex.quote(skypilot_runtime_dir)}')
    return f"""{export_runtime}
if [ ! -f {shlex.quote(db_path)} ]; then
    echo 0
else
{skylet_constants.SKY_SLURM_PYTHON_CMD} - {shlex.quote(db_path)} <<'SKY_JOB_EXIT_CODE'
import pathlib
import sqlite3
import sys

path = pathlib.Path(sys.argv[1])
code = 0
if path.exists():
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as conn:
        row = conn.execute(
            'SELECT status, exit_codes FROM jobs ORDER BY job_id DESC LIMIT 1'
        ).fetchone()
    if row is not None and row[0] != 'SUCCEEDED':
        codes = [int(value) for value in (row[1] or '').split(',') if value]
        code = next((value for value in codes if value != 0), 1)
        if code < 0:
            code = 128 - code
print(code)
SKY_JOB_EXIT_CODE
fi"""


def _stop_skylet_script(skypilot_runtime_dir: str) -> str:
    """Script that stops Skylet and keeps the keeper from restarting it."""
    skylet_start_file = (
        f'{skypilot_runtime_dir}/{skylet_constants.SKYLET_START_FILE}')
    skylet_pid_file = f'{skypilot_runtime_dir}/.sky/skylet_pid'
    # Remove the start spec first so the keeper cannot restart Skylet.
    return (
        f'rm -f -- {shlex.quote(skylet_start_file)}; '
        f'if [ -f {shlex.quote(skylet_pid_file)} ]; then '
        f'skylet_pid="$(cat {shlex.quote(skylet_pid_file)})"; '
        'if kill -0 "$skylet_pid" 2>/dev/null; then kill "$skylet_pid"; fi; '
        'fi')


def _srun_on_node(job_id: str, node: str, script: str) -> str:
    """Build an srun command that runs a script on one allocated node."""
    return ('srun --propagate=NONE --unbuffered --overlap --chdir=/tmp '
            f'--jobid={shlex.quote(job_id)} '
            f'--nodelist={shlex.quote(node)} --nodes=1 --ntasks=1 '
            f'bash -c {shlex.quote(script)}')


def _wait_for_job_ready(
    login_node_runner: 'command_runner.SSHCommandRunner',
    client: 'slurm.SlurmClient',
    job_id: str,
    ready_signal: str,
    slurm_log: str,
) -> None:
    """Wait for Slurm job initialization to complete.

    Polls while the job is running. Fails if:
    1. The job exits/fails (state not in PENDING/RUNNING/CONFIGURING)
    2. The ready signal file never appears
    """
    poll_interval_seconds = 1

    while True:
        rc, _ = _run_on_login_node(login_node_runner,
                                   _file_exists_command(login_node_runner,
                                                        ready_signal),
                                   'Failed to inspect Slurm startup readiness.',
                                   tolerate_returncodes=(1,))
        if rc == 0:
            return

        job_state = client.get_job_state(job_id)
        # Job states that indicate the job is still initializing
        # See: https://slurm.schedmd.com/squeue.html#SECTION_JOB-STATE-CODES
        if job_state not in ('PENDING', 'RUNNING', 'CONFIGURING'):
            raise RuntimeError(f'Slurm job {job_id} exited ({job_state}) '
                               'before initialization completed. See sbatch '
                               f'logs for details: {slurm_log}')

        time.sleep(poll_interval_seconds)


def _cancel_and_wait_until_gone(client: 'slurm.SlurmClient', job_id: str,
                                cluster_name_on_cloud: str,
                                description: str) -> None:
    """Cancel a held job, and wait until Slurm no longer lists it as active.

    Only then can a job with the same name be submitted in its place: the
    launch finds a cluster's job by name.

    Args:
        description: What the job is, starting an error message.

    Raises:
        RuntimeError: The job could not be cancelled, or is still listed
            after _JOB_TERMINATION_TIMEOUT_SECONDS.
    """
    if not _cancel_quietly(client, job_id, warn=False):
        raise RuntimeError(f'{description}. It could not be cancelled and is '
                           f'still held; cancel it with `scancel {job_id}`.')
    deadline = time.time() + _JOB_TERMINATION_TIMEOUT_SECONDS
    while job_id in client.query_jobs(cluster_name_on_cloud,
                                      ['pending', 'configuring', 'running']):
        if time.time() >= deadline:
            raise RuntimeError(
                f'{description}. It was cancelled, but Slurm still lists it '
                f'{_JOB_TERMINATION_TIMEOUT_SECONDS}s later; check it with '
                f'`squeue -j {job_id}`.')
        time.sleep(POLL_INTERVAL_SECONDS)


@timeline.event
def _create_virtual_instance(
        region: str, cluster_name: str, cluster_name_on_cloud: str,
        config: common.ProvisionConfig) -> common.ProvisionRecord:
    """Creates a Slurm virtual instance from the config.

    A Slurm virtual instance is created by submitting a long-running
    job with sbatch, to mimic a cloud VM.
    """
    provider_config = config.provider_config
    partition = slurm_utils.get_partition_from_config(provider_config)
    client = _make_slurm_client(provider_config)
    submit_user = provider_config.get('slurm_user')
    if submit_user is not None:
        client.validate_submit_user(region, submit_user)

    slurm_cluster = slurm_utils.get_slurm_cluster_from_config(provider_config)

    proctrack_type = slurm_utils.get_proctrack_type(slurm_cluster)
    partition_info = slurm_utils.get_partition_info(slurm_cluster, partition)
    if partition_info is None:
        raise ValueError(f'Partition info for {partition} not found '
                         f'for SLURM cluster {slurm_cluster}')

    # COMPLETING state occurs when a job is being terminated - during this
    # phase, slurmd sends SIGTERM to tasks, waits for KillWait period, sends
    # SIGKILL if needed, runs epilog scripts, and notifies slurmctld. This
    # typically happens when a previous job with the same name is being
    # cancelled or has finished. Jobs can get stuck in COMPLETING if epilog
    # scripts hang or tasks don't respond to signals, so we wait with a
    # timeout.
    completing_jobs = client.query_jobs(
        cluster_name_on_cloud,
        ['completing'],
    )
    start_time = time.time()
    while (completing_jobs and
           time.time() - start_time < _JOB_TERMINATION_TIMEOUT_SECONDS):
        logger.debug(f'Found {len(completing_jobs)} completing jobs. '
                     f'Waiting for them to finish: {completing_jobs}')
        time.sleep(POLL_INTERVAL_SECONDS)
        completing_jobs = client.query_jobs(
            cluster_name_on_cloud,
            ['completing'],
        )
    if completing_jobs:
        # TODO(kevin): Automatically handle this, following the suggestions in
        # https://slurm.schedmd.com/troubleshoot.html#completing
        raise RuntimeError(f'Found {len(completing_jobs)} jobs still in '
                           'completing state after '
                           f'{_JOB_TERMINATION_TIMEOUT_SECONDS}s. '
                           'This is typically due to non-killable processes '
                           'associated with the job.')

    # Check if job already exists
    existing_jobs = client.query_jobs(
        cluster_name_on_cloud,
        ['pending', 'configuring', 'running'],
    )

    provision_timeout: int = provider_config['provision_timeout']
    # Read here, not stored in provider_config, so `sky start` uses the
    # current config. An unset bound adapts to the set one; if both are set,
    # max_poll_interval wins.
    slurm_cluster = slurm_utils.get_slurm_cluster_from_config(provider_config)
    poll_interval, max_poll_interval = (
        skypilot_config.get_effective_region_config(cloud='slurm',
                                                    region=slurm_cluster,
                                                    keys=(key,),
                                                    default_value=None)
        for key in ('poll_interval', 'max_poll_interval'))
    if max_poll_interval is None:
        max_poll_interval = max(slurm_utils.DEFAULT_MAX_POLL_INTERVAL_SECONDS,
                                poll_interval or 0)
    if poll_interval is None:
        poll_interval = slurm_utils.DEFAULT_POLL_INTERVAL_SECONDS
    poll_interval = min(poll_interval, max_poll_interval)
    wait_str = ('indefinitely'
                if provision_timeout < 0 else f'for {provision_timeout}s')
    logger.debug(f'Waiting {wait_str} for '
                 f'job to be allocated on partition {partition}')

    num_nodes = config.count
    on_pending = _make_pending_callback(cluster_name, partition)

    if len(existing_jobs) == 1 and _is_left_held(client, existing_jobs[0]):
        # An earlier launch was killed between its held submission and the
        # release. The job never ran; it is replaced rather than released, as
        # it was submitted with that launch's options (e.g. its account), not
        # necessarily this one's. Jobs that depend on it (e.g. afterok) lose
        # their target: getting the shape and billing right comes first.
        job_id = existing_jobs[0]
        left_held = (f'Slurm job {job_id} for cluster {cluster_name!r} was '
                     'left held by an earlier launch')
        _cancel_and_wait_until_gone(client, job_id, cluster_name_on_cloud,
                                    left_held)
        logger.info(f'{left_held}; it was cancelled, and a new job is '
                    'submitted.')
        existing_jobs = []

    if existing_jobs:
        assert len(existing_jobs) == 1, (
            f'Multiple jobs found with name {cluster_name_on_cloud}: '
            f'{existing_jobs}')

        job_id = existing_jobs[0]
        logger.debug(f'Job with name {cluster_name_on_cloud} already exists '
                     f'(JOBID: {job_id})')
        if not _submit_held(slurm_cluster):
            # Submitted unheld, it may never have been checked.
            reused = config.node_config
            _check_reused_job(client, job_id, cluster_name, partition,
                              math.ceil(float(reused['cpus'])), num_nodes,
                              reused['memory'],
                              reused.get('sbatch_options', {}) or {})
        _record_allocation(cluster_name, slurm_cluster, job_id)

        # Wait for nodes to be allocated (job might be in PENDING state)
        _wait_for_job_nodes(client, job_id, provision_timeout, partition,
                            on_pending, poll_interval, max_poll_interval)
        _record_nodes_allocated(cluster_name, slurm_cluster, job_id)
        nodes, _ = client.get_job_nodes(job_id)
        # Reset spinner since nodes are now allocated
        rich_utils.force_update_status(
            ux_utils.spinner_message('Launching', cluster_name=cluster_name))
        return common.ProvisionRecord(provider_name='slurm',
                                      region=region,
                                      zone=partition,
                                      cluster_name=cluster_name_on_cloud,
                                      head_instance_id=slurm_utils.instance_id(
                                          job_id, nodes[0]),
                                      resumed_instance_ids=[],
                                      created_instance_ids=[])

    resources = config.node_config

    # Note: By default Slurm terminates the entire job allocation if any node
    # fails in its range of allocated nodes.
    # In the future we can consider running sbatch with --no-kill to not
    # automatically terminate a job if one of the nodes it has been
    # allocated fails.
    accelerator_type = resources.get('accelerator_type')
    accelerator_count_raw = resources.get('accelerator_count')
    try:
        accelerator_count = int(
            accelerator_count_raw) if accelerator_count_raw is not None else 0
    except (TypeError, ValueError):
        logger.warning(
            f'Invalid accelerator_count value: {accelerator_count_raw!r}. '
            'Defaulting to 0 (no accelerators).')
        accelerator_count = 0

    # To bootstrap things, we need to do it with SSHCommandRunner first.
    # SlurmCommandRunner is for after the virtual instances are created.
    login_node_runner = _make_login_node_runner(provider_config)
    remote_home_dir = login_node_runner.get_remote_home_dir()

    sky_base_dir = _resolve_sky_base_dir(client, provider_config)
    sbatch_log_base_dir = sky_base_dir

    provision_script_path = _sbatch_provision_script_path(
        sky_base_dir, cluster_name_on_cloud)
    provision_scripts_dir = os.path.dirname(provision_script_path)

    skypilot_runtime_dir = _resolve_skypilot_runtime_dir(
        client, provider_config, cluster_name_on_cloud)
    sky_cluster_home_dir = _sky_cluster_home_dir(sky_base_dir,
                                                 cluster_name_on_cloud)
    snapshot_dir = _snapshot_dir(sky_base_dir, cluster_name_on_cloud,
                                 provider_config.get('snapshot_id'))
    snapshot_manifest_path = _snapshot_manifest_path(snapshot_dir)
    snapshot_manifest = None
    if config.prev_cluster_ever_up:
        snapshot_manifest = _read_snapshot_manifest(
            login_node_runner, snapshot_dir, expected_num_nodes=num_nodes)
    if snapshot_manifest is not None:
        _validate_snapshot_files(login_node_runner, snapshot_dir,
                                 snapshot_manifest)
    ready_signal = f'{sky_cluster_home_dir}/.sky_sbatch_ready'

    # For non-Docker Hub registries, pyxis/enroot requires '#' separator
    # between registry and path. See:
    # https://github.com/NVIDIA/pyxis/wiki/Usage#registry-syntax
    container_image = resources.get('image_id')
    if snapshot_manifest is not None:
        if container_image is None:
            raise RuntimeError('A Slurm container snapshot exists for this '
                               'cluster, but its cluster record has no '
                               'container image.')
        if snapshot_manifest['image_id'] != container_image:
            raise RuntimeError(
                'Slurm container snapshot image does not match the cluster '
                f'record: manifest has {snapshot_manifest["image_id"]!r}, '
                f'cluster has {container_image!r}.')
    if container_image is not None:
        if container_image.endswith('.sqsh'):
            # Local .sqsh file, use path directly.
            pass
        else:
            parts = container_image.split('/', 1)
            if len(parts) > 1:
                maybe_domain, maybe_path = parts
                is_custom_registry = ('.' in maybe_domain or
                                      ':' in maybe_domain or
                                      maybe_domain == 'localhost')
                if is_custom_registry:
                    container_image = f'{maybe_domain}#{maybe_path}'
    container_name = slurm_utils.pyxis_container_name(cluster_name_on_cloud)

    # Build the appended sbatch directive block (auto-generated --time
    # + user-supplied options from sbatch_options).
    sbatch_options = resources.get('sbatch_options', {}) or {}
    extra_sbatch_directives = _build_sbatch_directives(sbatch_options,
                                                       partition_info,
                                                       partition)

    # Build the sbatch script
    gres_directive = _build_gres_directive(sbatch_options, accelerator_type,
                                           accelerator_count)

    # Build container initialization block if container image specified
    container_block = ''
    if container_image is not None:
        # Note: /dev/shm is NOT mounted here because enroot handles it:
        # - If ENROOT_RESTRICT_DEV is set: /dev is restricted but /dev/shm is
        #   explicitly mounted by the 10-devices.sh hook
        # - If ENROOT_RESTRICT_DEV is unset: /dev is not restricted, so
        #   /dev/shm is inherited from the host
        # See:
        # https://github.com/NVIDIA/enroot/blob/main/conf/hooks/10-devices.sh
        host_ccache_dir = '/tmp/ccache_$(id -u)'
        container_ccache_dir = '/var/cache/ccache'
        mount_paths = [
            f'{remote_home_dir}:{remote_home_dir}',
            f'{host_ccache_dir}:{container_ccache_dir}',
            # Share only skylet state between the host and container.
            # Mounting the full runtime dir exposes the host venv.
            # The container then skips its own venv.
            # The host python symlink is invalid inside the container.
            f'{skypilot_runtime_dir}/.sky:{skypilot_runtime_dir}/.sky',
        ]
        # The cluster state directory may be outside the remote home directory.
        if sky_base_dir != remote_home_dir:
            mount_paths.append(f'{sky_base_dir}:{sky_base_dir}')
        for volume_mount in resources.get('volume_mounts', []) or []:
            dst_path = volume_mount['path']
            volume_config = volume_mount['volume_config']
            host_path = volume_config['config']['host_path']
            _validate_pyxis_mount_path(host_path, 'source')
            _validate_pyxis_mount_path(dst_path, 'destination')
            mount = f'{host_path}:{dst_path}'
            # Fail closed: anything but an explicit 'rw' mounts read-only.
            if volume_config['config'].get('mode') != 'rw':
                mount += ':ro'
            mount_paths.append(mount)
        container_mounts = ','.join(mount_paths)
        # Add sudo alias to bashrc since we're already root in the container.
        # This allows scripts with 'sudo' commands to work without modification.
        # For containers, ~ is /root which is isolated inside the container,
        # so modifying bashrc doesn't affect non-containerized sessions.
        container_init_script = """\
set -e
echo "[container-init] Starting..."
INIT_START=$SECONDS
apt-get update
apt-get install -y ca-certificates rsync curl git wget fuse
echo 'alias sudo=""' >> ~/.bashrc
echo "[container-init] Packages installed in $((SECONDS - INIT_START))s"
"""
        container_init_done_dir = (
            f'{sky_cluster_home_dir}/.sky_container_init_done')
        pyxis_args = (f'--container-name={shlex.quote(container_name)}:create '
                      f'--container-mounts="{container_mounts}" '
                      f'--container-remap-root '
                      f'--no-container-mount-home '
                      f'--container-writable')
        global_enroot_name = _enroot_container_name_global_scope(
            cluster_name_on_cloud)
        remove_stale_container_script = f"""\
while IFS= read -r candidate; do
    if [ "$candidate" = {shlex.quote(global_enroot_name)} ]; then
        enroot remove -f "$candidate" || exit 1
    fi
done < <(enroot list)
"""
        remove_stale_container_step = (
            f'srun --overlap --unbuffered --nodes={num_nodes} '
            f'--ntasks-per-node=1 bash -c '
            f'{shlex.quote(remove_stale_container_script)} || '
            '{ echo "[container] ERROR: Failed to remove stale container '
            f'{global_enroot_name}." >&2; exit 1; }}')
        if snapshot_manifest is None:
            container_cmd = shlex.quote(
                f'{container_init_script}'
                f'touch {container_init_done_dir}/$SLURM_PROCID && '
                'sleep infinity')
            container_launch_block = (
                f'{remove_stale_container_step}\n'
                f'CONTAINER_PIDS=()\n'
                f'srun --overlap '
                f'--job-name={_CONTAINER_KEEPER_STEP_NAME} '
                f'{"--label " if num_nodes > 1 else ""}--unbuffered '
                f'--nodes={num_nodes} --ntasks-per-node=1 '
                f'--container-image={shlex.quote(container_image)} '
                f'{pyxis_args} bash -c {container_cmd} &\n'
                f'CONTAINER_PIDS+=("$!")')
        else:
            snapshot_rank_paths, snapshot_job_db_path = _manifest_paths(
                snapshot_dir, snapshot_manifest)
            restore_lines = [
                'mapfile -t SKY_NODES < <(scontrol show hostnames '
                '"$(squeue -h --jobs "$SLURM_JOB_ID" -o %N)")',
                f'if [ "${{#SKY_NODES[@]}}" -ne "{num_nodes}" ]; then',
                '  echo "[container] ERROR: Allocation node count does not '
                'match snapshot."',
                '  exit 1',
                'fi',
            ]
            if snapshot_job_db_path is not None:
                restored_job_db_path = (f'{skypilot_runtime_dir}/.sky/jobs.db')
                restored_job_db_dir = os.path.dirname(restored_job_db_path)
                restore_job_db_script = (
                    f'mkdir -p {shlex.quote(restored_job_db_dir)}; '
                    f'cp -f {shlex.quote(snapshot_job_db_path)} '
                    f'{shlex.quote(restored_job_db_path)}')
                restore_lines.append(
                    'srun --overlap --unbuffered --nodes=1 --ntasks=1 '
                    '-w "${SKY_NODES[0]}" bash -c '
                    f'{shlex.quote(restore_job_db_script)}')
            restore_lines.extend([
                remove_stale_container_step,
                'CONTAINER_PIDS=()',
            ])
            for rank, snapshot_path in enumerate(snapshot_rank_paths):
                container_cmd = shlex.quote(
                    f'touch {container_init_done_dir}/{rank} && '
                    'sleep infinity')
                restore_lines.extend([
                    f'echo "[container] Restoring rank {rank} on '
                    f'${{SKY_NODES[{rank}]}}"',
                    f'srun --overlap '
                    f'--job-name={_CONTAINER_KEEPER_STEP_NAME} '
                    f'--unbuffered --nodes=1 --ntasks=1 '
                    f'-w "${{SKY_NODES[{rank}]}}" '
                    f'--container-image={shlex.quote(snapshot_path)} '
                    f'{pyxis_args} bash -c {container_cmd} &',
                    'CONTAINER_PIDS+=("$!")',
                ])
            container_launch_block = '\n'.join(restore_lines)
        container_ready_script = f"""\
global_target={shlex.quote(global_enroot_name)}
job_target="pyxis_${{SLURM_JOB_ID}}_"{shlex.quote(container_name)}
for ((attempt = 1; attempt <= 30; attempt++)); do
    container_pid=
    while read -r name pid rest; do
        if [ "$name" = "$global_target" ] || [ "$name" = "$job_target" ]; then
            container_pid=$pid
        fi
    done < <(enroot list -f)
    case "$container_pid" in
        ''|*[!0-9]*) ;;
        *)
            if kill -0 "$container_pid" 2>/dev/null; then
                exit 0
            fi
            ;;
    esac
    sleep 1
done
echo "[container] ERROR: Container is not running as $global_target or $job_target." >&2
exit 1
"""
        snapshot_restore_complete_block = ''
        if snapshot_manifest is not None:
            snapshot_restore_complete_block = (
                f'if ! rm -rf -- {shlex.quote(snapshot_dir)}; then\n'
                '  echo "[container] ERROR: Failed to consume snapshot." '
                '>&2\n'
                '  exit 1\n'
                'fi\n')
        container_block = (
            f'srun --nodes={num_nodes} mkdir -p {host_ccache_dir}\n'
            f'CONTAINER_START=$SECONDS\n'
            f'echo "[container] Initializing {container_name} on all nodes"\n'
            f'rm -rf {container_init_done_dir}\n'
            f'mkdir -p {container_init_done_dir}\n'
            f'{container_launch_block}\n'
            f'while true; do\n'
            f'  for container_pid in "${{CONTAINER_PIDS[@]}}"; do\n'
            f'    if ! kill -0 "$container_pid" 2>/dev/null; then\n'
            f'      wait "$container_pid"\n'
            f'      container_rc=$?\n'
            f'      if [ "$container_rc" -eq 0 ]; then container_rc=1; fi\n'
            f'      echo "[container] ERROR: Container initialization '
            f'failed with exit code $container_rc."\n'
            f'      exit "$container_rc"\n'
            f'    fi\n'
            f'  done\n'
            f'  shopt -s nullglob\n'
            f'  ready_markers=({container_init_done_dir}/*)\n'
            f'  num_ready=${{#ready_markers[@]}}\n'
            f'  if [ "$num_ready" -ge "{num_nodes}" ]; then break; fi\n'
            f'  sleep 1\n'
            f'done\n'
            f'srun --overlap --unbuffered --nodes={num_nodes} '
            f'--ntasks-per-node=1 bash -c '
            f'{shlex.quote(container_ready_script)}'
            f' || exit 1\n'
            f'echo "[container] Ready in $((SECONDS - CONTAINER_START))s"\n'
            f'{snapshot_restore_complete_block}'
            f'touch {ready_signal}')

    # sbatch batch script ── lives as long as the allocation
    #   └─ keeper srun client (host side, never enters the container)
    #        └─ keeper step ── outer loop restarts the step
    #             └─ run the start spec FOREGROUND ── inner loop restarts skylet
    #                  └─ skylet (the step cgroup owns it)
    #
    # attempt_skylet (any shape, possibly in-container)
    #   └─ writes <runtime_dir>/.sky/skylet_start ──► read by the keeper loop
    #        (runtime dir = the same host path in both shapes)
    #
    # A nohup'd skylet dies here: proctrack/cgroup reaps whatever a short-lived
    # step leaves behind. The keeper stays out of the workload container because
    # the Slurm CLIs, munge, and slurm.conf exist only on the host.
    keeper_start_file = (
        f'{skypilot_runtime_dir}/{skylet_constants.SKYLET_START_FILE}')
    # A spec written in the container inherits HOME=/root.
    # The keeper restores the host HOME before running it.
    keeper_loop = (f'while true; do '
                   f'if [ -f {keeper_start_file} ]; then '
                   f'HOME={sky_cluster_home_dir} bash {keeper_start_file}; '
                   f'fi; '
                   f'sleep 5; done')
    skylet_keeper_block = (
        f'( while true; do '
        f'SKY_HEAD_NODE=$(scontrol show hostnames '
        f'"$(squeue -h --jobs "$SLURM_JOB_ID" -o %N)" | head -n1); '
        f'[ -n "$SKY_HEAD_NODE" ] && '
        f'srun --overlap --jobid=$SLURM_JOB_ID --nodes=1 --ntasks=1 '
        f'--job-name={_SKYLET_KEEPER_STEP_NAME} '
        f'--nodelist=$SKY_HEAD_NODE '
        f'bash -c {shlex.quote(keeper_loop)}; '
        f'sleep 5; done ) &')

    # By default stdout and stderr will be written to $HOME/slurm-%j.out
    # (because we invoke sbatch from $HOME). Redirect elsewhere to not pollute
    # the home directory.
    mem_directive = ''
    if float(resources['memory']) > 0:
        # Memory is in MB to support fractional GB values (e.g. 0.5GB ->
        # 512M), since Slurm's --mem requires integer values per unit.
        # Slurm's M suffix means MiB (1G = 1024M), matching SkyPilot's
        # GB convention.
        mem_in_mb = int(float(resources['memory']) * 1024)
        mem_directive = f'#SBATCH --mem={mem_in_mb}M\n'
    exit_code_path = (shlex.quote(skypilot_runtime_dir + '.exitcode.') +
                      '"${SLURM_JOB_ID}"')
    # pylint: disable=line-too-long
    # fmt: off
    provision_script = f"""\
#!/bin/bash
#SBATCH --job-name={cluster_name_on_cloud}
#SBATCH --output={_sbatch_log_path(sbatch_log_base_dir, '%j')}
#SBATCH --error={_sbatch_log_path(sbatch_log_base_dir, '%j')}
#SBATCH --nodes={num_nodes}
#SBATCH --wait-all-nodes=1
# Let the job be terminated rather than requeued implicitly.
#SBATCH --no-requeue
#SBATCH --cpus-per-task={math.ceil(float(resources["cpus"]))}
# Use the compute node's resource limits, not the login node's.
#SBATCH --propagate=NONE
{mem_directive}{gres_directive}{extra_sbatch_directives}

# Cleanup function to remove cluster dirs on job termination.
cleanup() {{
    saved_exit=$?
    # Preserve the result while teardown signals arrive during cleanup.
    trap '' TERM
    if [ -f {exit_code_path} ]; then
        saved_exit=$(cat {exit_code_path}) || saved_exit=1
    fi
    # Prevent the keeper from restarting Skylet during cleanup.
    rm -f "{skypilot_runtime_dir}/{skylet_constants.SKYLET_START_FILE}"
    echo "Terminating Skylet..."
    if [ -f "{skypilot_runtime_dir}/.sky/skylet_pid" ]; then
        kill $(cat "{skypilot_runtime_dir}/.sky/skylet_pid") 2>/dev/null || true
    fi
    echo "Cleaning up sky directories..."
    # Remove the per-node enroot container, if it exists.
    # This is only needed when container_scope=global.
    # When container_scope=job, named containers are removed automatically
    # at the end of the Slurm job, see: https://github.com/NVIDIA/pyxis/wiki/Setup#slurm-epilog
    srun --overlap --nodes={num_nodes} --ntasks-per-node=1 enroot remove -f {shlex.quote(_enroot_container_name_global_scope(cluster_name_on_cloud))} 2>/dev/null || true
    # Clean up sky runtime directory on each node.
    # NOTE: We can do this because --nodes for both this srun and the
    # sbatch is the same number. Otherwise, there are no guarantees
    # that this srun will run on the same subset of nodes as the srun
    # that created the sky directories.
    srun --overlap --nodes={num_nodes} rm -rf {skypilot_runtime_dir} {exit_code_path}
    # A stop publishes the snapshot manifest before cancellation. Keep the
    # logs referenced by the jobs database that start will restore.
    if [ -f {shlex.quote(snapshot_manifest_path)} ]; then
        find {shlex.quote(sky_cluster_home_dir)} -mindepth 1 -maxdepth 1 \\
            ! -name sky_logs \\
            -exec rm -rf -- {{}} +
    else
        rm -rf -- {shlex.quote(sky_cluster_home_dir)}
    fi
    exit $saved_exit
}}
# Run cleanup on any exit, including container init failures.
trap cleanup EXIT
# Preserve the last submitted task's result for Slurm dependencies.
terminate() {{
    if [ -f {exit_code_path} ]; then
        task_exit=$(cat {exit_code_path}) || exit 1
    else
        task_exit=$({_allocation_exit_code_script(skypilot_runtime_dir)}
) || exit 1
    fi
    exit "$task_exit"
}}
trap terminate TERM

# Create sky home directory and subdirectories for the cluster.
mkdir -p {sky_cluster_home_dir}/sky_logs {sky_cluster_home_dir}/sky_workdir {sky_cluster_home_dir}/.sky
# Create sky runtime directory on each node.
srun --nodes={num_nodes} mkdir -p {skypilot_runtime_dir}/.sky
# Marker file to indicate we're in a Slurm cluster.
srun --nodes={num_nodes} touch {skypilot_runtime_dir}/.sky/{slurm_utils.SLURM_MARKER_FILE}
# Store proctrack type for task executor to read.
echo '{proctrack_type or "unknown"}' > {sky_cluster_home_dir}/{skylet_constants.SLURM_PROCTRACK_TYPE_FILE}
# Suppress login messages.
touch {sky_cluster_home_dir}/.hushlogin
{container_block}
{f'touch {ready_signal}' if container_image is None else ''}
# Host-side keeper step that starts skylet and restarts it if it dies.
{skylet_keeper_block}
{'sleep infinity' if container_image is None else 'wait -n "${CONTAINER_PIDS[@]}"'}
"""
    # fmt: on
    # pylint: enable=line-too-long

    cmd = ['mkdir', '-p', '--', provision_scripts_dir]
    rc, stdout, stderr = login_node_runner.run(cmd,
                                               require_outputs=True,
                                               stream_logs=False)
    subprocess_utils.handle_returncode(
        rc,
        shlex.join(cmd),
        'Failed to create provision scripts directory on login node.',
        stderr=f'{stdout}\n{stderr}')
    if snapshot_manifest is not None:
        # A stop leaves only sky_logs in the shared home. If stale NFS
        # handles interrupted that cleanup, remove the leftovers now: the
        # runtime setup is not idempotent against a half-cleaned home
        # (e.g. a partially deleted uv-managed Python install breaks the
        # venv creation). This runs before the sbatch is submitted so it
        # only sees the stop's leftovers and a failure surfaces while the
        # snapshot is still unconsumed; the sbatch writes its control
        # files after it.
        _run_on_login_node(
            login_node_runner,
            _remove_shared_state_script(
                sky_cluster_home_dir,
                preserve_logs=True,
                command_builder=login_node_runner.command_as_user),
            'Failed to clean leftover shared state before restoring the '
            'Slurm cluster.')

    # Rsync the provision script to the login node
    with tempfile.NamedTemporaryFile(mode='w', suffix='.sh', delete=True) as f:
        f.write(provision_script)
        f.flush()
        src_path = f.name
        tgt_path = provision_script_path
        login_node_runner.rsync(src_path, tgt_path, up=True, stream_logs=False)

    # Submitted held (unless slurm.submit_held is false): Slurm may adjust the
    # request at submission, and the job must not start (or be accounted)
    # until the shape is verified.
    job_id = _submit_job(client, partition, cluster_name_on_cloud, tgt_path,
                         slurm_cluster)
    _release_if_request_kept(client, job_id, cluster_name, partition,
                             math.ceil(float(resources['cpus'])), num_nodes,
                             resources['memory'], sbatch_options)
    logger.debug(f'Successfully submitted Slurm job {job_id} to partition '
                 f'{partition} for cluster {cluster_name_on_cloud} '
                 f'with {num_nodes} nodes')
    _record_allocation(cluster_name, slurm_cluster, job_id)

    _wait_for_job_nodes(client, job_id, provision_timeout, partition,
                        on_pending, poll_interval, max_poll_interval)
    _record_nodes_allocated(cluster_name, slurm_cluster, job_id)
    nodes, _ = client.get_job_nodes(job_id)
    # Reset spinner since nodes are now allocated
    rich_utils.force_update_status(
        ux_utils.spinner_message('Launching', cluster_name=cluster_name))
    created_instance_ids = [
        slurm_utils.instance_id(job_id, node) for node in nodes
    ]

    # No timeout for job initialization: once nodes are allocated, the
    # provision has effectively succeeded. Container image pulls and
    # package installation can take a long time for large images, and
    # should not be subject to the provision timeout (which is meant for
    # the Slurm scheduler queue, not for container setup).

    # Wait for the sbatch script to create the cluster's sky directories,
    # to avoid a race condition where post-provision commands try to
    # access the directories before they are created.
    slurm_log = _sbatch_log_path(sbatch_log_base_dir, job_id)

    # Stream logs in background thread for visibility if debug mode
    if env_options.Options.SHOW_DEBUG_INFO.get():

        def _stream_logs():
            login_node_runner.run(['tail', '-n', '10', '-f', '--', slurm_log],
                                  require_outputs=False,
                                  stream_logs=True)

        log_thread = threading.Thread(target=_stream_logs, daemon=True)
        log_thread.start()

    try:
        _wait_for_job_ready(
            login_node_runner,
            client,
            job_id,
            ready_signal,
            slurm_log,
        )
    except (RuntimeError, exceptions.CommandError) as e:
        _, stdout, _ = login_node_runner.run(['cat', '--', slurm_log],
                                             require_outputs=True,
                                             stream_logs=False)
        if stdout:
            logger.error(f'=== Slurm job logs ({slurm_log}) ===\n'
                         f'{stdout}'
                         f'=== End of Slurm job logs ===')
        raise e

    return common.ProvisionRecord(provider_name='slurm',
                                  region=region,
                                  zone=partition,
                                  cluster_name=cluster_name_on_cloud,
                                  head_instance_id=created_instance_ids[0],
                                  resumed_instance_ids=[],
                                  created_instance_ids=created_instance_ids)


@common_utils.retry
def query_instances(
    cluster_name: str,
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    non_terminated_only: bool = True,
    retry_if_missing: bool = False,
) -> Dict[str, Tuple[Optional[status_lib.ClusterStatus], Optional[str]]]:
    """See sky/provision/__init__.py"""
    del cluster_name  # Unused for Slurm
    assert provider_config is not None, (cluster_name_on_cloud, provider_config)

    client = _make_slurm_client(provider_config)

    # Map Slurm job states to SkyPilot ClusterStatus
    # Slurm states:
    # https://slurm.schedmd.com/squeue.html#SECTION_JOB-STATE-CODES
    # TODO(kevin): Include more states here.
    status_map = {
        'pending': status_lib.ClusterStatus.INIT,
        'configuring': status_lib.ClusterStatus.INIT,
        'running': status_lib.ClusterStatus.UP,
        'completing': status_lib.ClusterStatus.UP,
        'completed': None,
        'cancelled': None,
        # NOTE: Jobs that get cancelled (from sky down) will go to failed state
        # with the reason 'NonZeroExitCode' and remain in the squeue output for
        # a while.
        'failed': None,
        'node_fail': None,
    }

    attempts = 0
    snapshot_checked = False
    while True:
        statuses: Dict[str, Tuple[Optional[status_lib.ClusterStatus],
                                  Optional[str]]] = {}
        found_any_job = False
        # One squeue for all states keeps the periodic refresh cheap for
        # slurmctld.
        for job_id, state in client.query_job_states(
                cluster_name_on_cloud).items():
            if state not in status_map:
                continue
            sky_status = status_map[state]
            found_any_job = True
            if state in ('pending', 'failed', 'node_fail', 'cancelled',
                         'completed'):
                reason = client.get_job_reason(job_id)
                if non_terminated_only and sky_status is None:
                    # TODO(kevin): For better UX, we should also find out
                    # which node(s) exactly that failed if it's a node_fail
                    # state.
                    logger.debug(f'Job {job_id} is terminated, but '
                                 'query_instances is called with '
                                 f'non_terminated_only=True. State: '
                                 f'{state}, Reason: {reason}')
                    continue
                statuses[job_id] = (sky_status, reason)
            else:
                nodes, _ = client.get_job_nodes(job_id)
                for node in nodes:
                    instance_id = slurm_utils.instance_id(job_id, node)
                    statuses[instance_id] = (sky_status, None)

        # TODO(kevin): Query sacct too to get more historical job info.
        # squeue only includes completed jobs that finished in the last
        # MinJobAge seconds (default 300s). Or could be earlier if it
        # reaches MaxJobCount first (default 10_000).

        non_terminated_statuses = {
            instance_id: status_and_reason
            for instance_id, status_and_reason in statuses.items()
            if status_and_reason[0] is not None
        }
        if non_terminated_statuses:
            return non_terminated_statuses

        if not snapshot_checked and provider_config.get('container_image'):
            # A snapshot is the stopped steady state. Check it before retrying
            # so stopped clusters do not pay for additional Slurm queries.
            login_node_runner = _make_login_node_runner(provider_config)
            sky_base_dir = _resolve_sky_base_dir(client, provider_config)
            snapshot_dir = _snapshot_dir(sky_base_dir, cluster_name_on_cloud,
                                         provider_config.get('snapshot_id'))
            manifest = _read_snapshot_manifest(login_node_runner, snapshot_dir)
            snapshot_checked = True
            if manifest is not None:
                return {
                    f'snapshot-rank-{rank}':
                    (status_lib.ClusterStatus.STOPPED, None)
                    for rank in range(len(manifest['nodes']))
                }

        if (found_any_job or not retry_if_missing or
                attempts >= _MAX_QUERY_INSTANCES_RETRIES):
            return statuses

        attempts += 1
        logger.debug(
            f'No Slurm jobs found for {cluster_name_on_cloud}; retrying '
            f'{attempts}/{_MAX_QUERY_INSTANCES_RETRIES} after '
            f'{_QUERY_INSTANCES_RETRY_INTERVAL_SECONDS} seconds.')
        time.sleep(_QUERY_INSTANCES_RETRY_INTERVAL_SECONDS)


def run_instances(region: str, cluster_name: str, cluster_name_on_cloud: str,
                  config: common.ProvisionConfig) -> common.ProvisionRecord:
    """Run instances for the given cluster (Slurm in this case)."""
    return _create_virtual_instance(region, cluster_name, cluster_name_on_cloud,
                                    config)


def wait_instances(region: str, cluster_name_on_cloud: str,
                   state: Optional[status_lib.ClusterStatus]) -> None:
    """See sky/provision/__init__.py"""
    del region, cluster_name_on_cloud, state
    # We already wait for the instances to be running in run_instances.
    # So we don't need to wait here.


def get_cluster_info(
        region: str,
        cluster_name_on_cloud: str,
        provider_config: Optional[Dict[str, Any]] = None) -> common.ClusterInfo:
    del region
    assert provider_config is not None, cluster_name_on_cloud

    # The SSH host is the remote machine running slurmctld daemon.
    # Cross-cluster operations are supported by interacting with
    # the current controller. For details, please refer to
    # https://slurm.schedmd.com/multi_cluster.html.
    ssh_config_dict = provider_config['ssh']
    ssh_host = ssh_config_dict['hostname']
    ssh_port = int(ssh_config_dict['port'])
    ssh_user = ssh_config_dict['user']
    ssh_key = ssh_config_dict.get('private_key', None)
    ssh_proxy_command = ssh_config_dict.get('proxycommand', None)
    ssh_proxy_jump = ssh_config_dict.get('proxyjump', None)
    identities_only = ssh_config_dict.get('identities_only', False)

    client = slurm.SlurmClient(
        ssh_host,
        ssh_port,
        ssh_user,
        ssh_key,
        ssh_proxy_command=ssh_proxy_command,
        ssh_proxy_jump=ssh_proxy_jump,
        identities_only=identities_only,
        slurm_user=provider_config.get('slurm_user'),
    )

    # Find running job for this cluster
    running_jobs = client.query_jobs(
        cluster_name_on_cloud,
        ['running'],
    )

    if not running_jobs:
        # No running jobs found - cluster may be in pending or terminated state
        return common.ClusterInfo(
            instances={},
            head_instance_id=None,
            provider_name='slurm',
            provider_config=provider_config,
        )
    assert len(running_jobs) == 1, (
        f'Multiple running jobs found for cluster {cluster_name_on_cloud}: '
        f'{running_jobs}')

    job_id = running_jobs[0]
    # Running jobs should already have nodes allocated
    nodes, node_ips = client.get_job_nodes(job_id)

    instances = {
        f'{slurm_utils.instance_id(job_id, node)}': [
            common.InstanceInfo(
                instance_id=slurm_utils.instance_id(job_id, node),
                internal_ip=node_ip,
                external_ip=ssh_host,
                ssh_port=ssh_port,
                tags={
                    constants.TAG_SKYPILOT_CLUSTER_NAME: cluster_name_on_cloud,
                    'job_id': job_id,
                    'node': node,
                },
                node_name=slurm_utils.instance_id(job_id, node),
            )
        ] for node, node_ip in zip(nodes, node_ips)
    }

    return common.ClusterInfo(
        instances=instances,
        head_instance_id=slurm_utils.instance_id(job_id, nodes[0]),
        provider_name='slurm',
        provider_config=provider_config,
    )


def stop_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    """Snapshot and stop a container-backed Slurm virtual instance."""
    assert provider_config is not None, cluster_name_on_cloud
    if worker_only:
        logger.warning(
            'worker_only=True is not supported for Slurm, this is a no-op.')
        return

    # Autostop runs this from the cluster's head node (skylet).
    inside_slurm_cluster = slurm_utils.is_inside_slurm_cluster()
    client, login_node_runner = _make_client_and_login_runner(
        provider_config, inside_slurm_cluster)
    sky_base_dir = _resolve_sky_base_dir(client, provider_config)
    snapshot_dir = _snapshot_dir(sky_base_dir, cluster_name_on_cloud,
                                 provider_config.get('snapshot_id'))

    running_jobs = client.query_jobs(cluster_name_on_cloud,
                                     ['running', 'suspended'])
    if not running_jobs:
        manifest = _read_snapshot_manifest(login_node_runner, snapshot_dir)
        if manifest is not None:
            logger.debug(f'Cluster {cluster_name_on_cloud} is already stopped.')
            return
        states = client.get_jobs_state_by_name(cluster_name_on_cloud)
        state_text = ', '.join(state.strip() for state in states) or 'missing'
        raise RuntimeError(
            f'Cannot stop Slurm cluster {cluster_name_on_cloud!r}: expected '
            f'one running allocation, found state {state_text}.')
    if len(running_jobs) != 1:
        raise RuntimeError(f'Multiple running jobs found for cluster '
                           f'{cluster_name_on_cloud}: {running_jobs}')
    job_id = running_jobs[0]
    nodes, _ = client.get_job_nodes(job_id)

    # Container-ness is persisted in the cluster config at launch
    # (provider.container_image) and never probed over the shared
    # filesystem: NFS attribute caching on the login node can hide the
    # marker file right after the allocation wrote it, which would
    # silently run a container cluster on the host as the login user.
    image_id = provider_config.get('container_image')
    if image_id is None:
        raise exceptions.NotSupportedError(
            'Stopping Slurm clusters is supported only for container '
            'clusters, and the cluster record has no container image. '
            'Relaunch the cluster with --image-id to use stop.')
    previous_manifest = _read_snapshot_manifest(login_node_runner, snapshot_dir)

    skypilot_runtime_dir = _resolve_skypilot_runtime_dir(
        client,
        provider_config,
        cluster_name_on_cloud,
        inside_slurm_cluster=inside_slurm_cluster)

    cancel_jobs_code = job_lib.JobLibCodeGen.cancel_jobs(None, cancel_all=True)
    # The cancel code sources the runtime venv, which a half-broken cluster
    # may no longer have. Skipping the cancel keeps stop working as the
    # recovery path: without a runtime there is no job driver left to cancel,
    # and the allocation teardown below reclaims everything regardless.
    runtime_venv_activate = shlex.quote(
        f'{skypilot_runtime_dir}/'
        f'{skylet_constants.SKY_REMOTE_PYTHON_ENV_NAME}/bin/activate')
    runtime_venv_check = f'test -f {runtime_venv_activate}'
    if inside_slurm_cluster:
        # Skylet runs in the same environment as the job driver, so the
        # cancel runs locally against the shared jobs database.
        rc, _, _ = login_node_runner.run(runtime_venv_check,
                                         require_outputs=True,
                                         stream_logs=False)
        has_runtime = rc == 0
        if has_runtime:
            cancel_cmd = (f'export '
                          f'{skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY}='
                          f'{shlex.quote(skypilot_runtime_dir)} && '
                          f'{cancel_jobs_code}')
            rc, stdout, stderr = login_node_runner.run(cancel_cmd,
                                                       require_outputs=True,
                                                       stream_logs=False)
    else:
        cluster_info = get_cluster_info('', cluster_name_on_cloud,
                                        provider_config)
        command_runners = get_command_runners(cluster_info)
        if not command_runners:
            raise RuntimeError('Cannot stop Slurm cluster because its head '
                               'node command runner is unavailable.')
        head_runner = command_runners[0]
        rc, _, _ = head_runner.run_driver(runtime_venv_check,
                                          require_outputs=True,
                                          stream_logs=False)
        has_runtime = rc == 0
        if has_runtime:
            rc, stdout, stderr = head_runner.run_driver(cancel_jobs_code,
                                                        require_outputs=True,
                                                        stream_logs=False)
    if not has_runtime:
        logger.warning(
            f'SkyPilot runtime venv missing on the head node '
            f'({skypilot_runtime_dir}/'
            f'{skylet_constants.SKY_REMOTE_PYTHON_ENV_NAME}); skipping job '
            'cancellation before the snapshot.')
    else:
        subprocess_utils.handle_returncode(
            rc,
            cancel_jobs_code,
            'Failed to cancel jobs before snapshotting the Slurm container.',
            stderr=f'{stdout}\n{stderr}',
            stream_logs=False)
    _drain_slurm_workload_steps(client, job_id)

    if not inside_slurm_cluster:
        # A skylet executing an inside-cluster stop would kill itself here.
        # Host-side skylet writes never reach the exported rootfs, and the
        # final scancel reaps skylet anyway.
        _run_on_login_node(
            login_node_runner,
            shlex.split(
                _srun_on_node(job_id, nodes[0],
                              _stop_skylet_script(skypilot_runtime_dir))),
            'Failed to stop Skylet before snapshotting the Slurm container.')

    global_enroot_name = _enroot_container_name_global_scope(
        cluster_name_on_cloud)
    job_enroot_name = _enroot_container_name_job_scope(cluster_name_on_cloud,
                                                       job_id)

    def _find_enroot_container_script(node: str) -> str:
        return f"""\
enroot_name=''
while IFS= read -r candidate; do
    if [ "$candidate" = {shlex.quote(global_enroot_name)} ] || [ "$candidate" = {shlex.quote(job_enroot_name)} ]; then
        if [ -n "$enroot_name" ]; then
            echo "Multiple matching Pyxis containers found" >&2
            exit 1
        fi
        enroot_name="$candidate"
    fi
done < <(enroot list)
if [ -z "$enroot_name" ]; then
    echo "Pyxis container not found on node {node}" >&2
    exit 1
fi
"""

    def _check_node_container(node: str) -> None:
        check_script = 'set -e\n' + _find_enroot_container_script(node)
        _run_on_login_node(
            login_node_runner,
            shlex.split(_srun_on_node(job_id, node, check_script)),
            f'Failed to verify the Slurm container on node {node} before '
            'preparing its snapshot.')

    subprocess_utils.run_in_parallel(_check_node_container, nodes)

    generation = uuid.uuid4().hex
    generation_dir = _snapshot_generation_dir(snapshot_dir, generation)
    staging_dir = f'{snapshot_dir}/.staging-{generation}'
    _run_on_login_node(
        login_node_runner,
        (login_node_runner.command_as_user(
            ['mkdir', '-p', '--',
             os.path.dirname(generation_dir)]) + ' && ' +
         login_node_runner.command_as_user(['mkdir', '--', staging_dir])),
        'Failed to prepare Slurm container snapshot directory.')

    # The directory to delete if the snapshot fails partway. Cleared before
    # publishing starts: the manifest rename may complete remotely even if
    # SSH loses its acknowledgement, so from that point the generation must
    # be kept for any manifest that now references it.
    cleanup_dir_on_failure: Optional[str] = staging_dir
    try:
        runtime_job_db_path = f'{skypilot_runtime_dir}/.sky/jobs.db'
        staging_job_db_path = _snapshot_job_db_path(staging_dir)
        backup_job_db_code = (
            'import sqlite3, sys; '
            'source = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", '
            'uri=True); '
            'destination = sqlite3.connect(sys.argv[2]); '
            'source.backup(destination); '
            'destination.close(); source.close()')
        backup_job_db_script = (
            f'export {skylet_constants.SKY_RUNTIME_DIR_ENV_VAR_KEY}='
            f'{shlex.quote(skypilot_runtime_dir)} && '
            f'if [ -f {shlex.quote(runtime_job_db_path)} ]; then '
            f'{skylet_constants.SKY_SLURM_PYTHON_CMD} -c '
            f'{shlex.quote(backup_job_db_code)} '
            f'{shlex.quote(runtime_job_db_path)} '
            f'{shlex.quote(staging_job_db_path)}; fi')
        _run_on_login_node(
            login_node_runner,
            shlex.split(_srun_on_node(job_id, nodes[0], backup_job_db_script)),
            'Failed to snapshot the Slurm cluster job database.')
        rc, _ = _run_on_login_node(
            login_node_runner,
            _file_exists_command(login_node_runner, staging_job_db_path),
            'Failed to inspect the Slurm cluster job database snapshot.',
            tolerate_returncodes=(1,))
        has_job_db = rc == 0

        def _export_node(rank_and_node: Tuple[int, str]) -> None:
            rank, node = rank_and_node
            staging_snapshot_path = _snapshot_rank_path(staging_dir, rank)
            export_script = f"""\
set -e
{_find_enroot_container_script(node)}\
sync
enroot export -f -o {shlex.quote(staging_snapshot_path)} "$enroot_name"
"""
            _run_on_login_node(
                login_node_runner,
                shlex.split(_srun_on_node(job_id, node, export_script)),
                f'Failed to snapshot Slurm container rank {rank} on node '
                f'{node}.')

        subprocess_utils.run_in_parallel(_export_node, list(enumerate(nodes)))
        manifest = {
            'version': SNAPSHOT_MANIFEST_VERSION,
            'generation': generation,
            'image_id': image_id,
            'created_at': time.time(),
            'has_job_db': has_job_db,
            'nodes': nodes,
        }
        _run_on_login_node(
            login_node_runner, (login_node_runner.command_as_user(
                ['test', '!', '-e', generation_dir]) + ' && ' +
                                login_node_runner.command_as_user(
                                    ['mv', '--', staging_dir, generation_dir])),
            'Failed to commit the Slurm container snapshot generation.')
        cleanup_dir_on_failure = generation_dir
        _validate_snapshot_files(login_node_runner, snapshot_dir, manifest)
        # Keep the previous generation reachable until its replacement is
        # complete and the manifest can switch to it atomically.
        cleanup_dir_on_failure = None
        _write_snapshot_manifest(login_node_runner, snapshot_dir, manifest)
    except Exception:
        if cleanup_dir_on_failure is not None:
            _remove_snapshot_path_best_effort(
                login_node_runner, cleanup_dir_on_failure,
                'incomplete Slurm snapshot generation')
        raise

    if previous_manifest is not None:
        _remove_snapshot_path_best_effort(
            login_node_runner,
            _snapshot_generation_dir(snapshot_dir,
                                     previous_manifest['generation']),
            'previous Slurm snapshot generation')
    pre_batch_cancel = None
    pre_step_cancel = None
    if not inside_slurm_cluster:
        pre_batch_cancel = lambda: _cleanup_slurm_allocation(
            client, login_node_runner, cluster_name_on_cloud, provider_config,
            job_id, nodes)
        pre_step_cancel = lambda: _cache_slurm_allocation_exit_code(
            client, login_node_runner, cluster_name_on_cloud, provider_config,
            job_id, nodes)
    _cancel_slurm_job(client,
                      cluster_name_on_cloud,
                      inside_slurm_cluster,
                      pre_batch_cancel=pre_batch_cancel,
                      pre_step_cancel=pre_step_cancel)
    if not inside_slurm_cluster:
        _remove_leftover_shared_state(client,
                                      login_node_runner,
                                      cluster_name_on_cloud,
                                      _sky_cluster_home_dir(
                                          sky_base_dir, cluster_name_on_cloud),
                                      preserve_logs=True)


def _drain_slurm_workload_steps(client: 'slurm.SlurmClient',
                                job_id: str) -> None:
    """Stop every non-infrastructure step before snapshotting an allocation."""
    deadline = time.monotonic() + _WORKLOAD_STEP_DRAIN_TIMEOUT_SECONDS
    term_sent_at: Dict[str, float] = {}
    kill_sent: Set[str] = set()
    infrastructure_step_ids = {f'{job_id}.batch', f'{job_id}.extern'}

    while True:
        active_steps = client.list_job_steps(job_id)
        workload_steps = [
            step for step in active_steps
            if step.step_id not in infrastructure_step_ids and
            step.name not in _WORKLOAD_KEEPER_STEP_NAMES
        ]
        if not workload_steps:
            return

        now = time.monotonic()
        for step in workload_steps:
            if step.step_id not in term_sent_at:
                logger.debug(f'Signalling Slurm workload step {step.step_id} '
                             f'({step.name}) with TERM before snapshotting.')
                client.signal_job_step(job_id, step.step_id, 'TERM')
                term_sent_at[step.step_id] = now
            elif (step.step_id not in kill_sent and
                  now - term_sent_at[step.step_id] >=
                  _WORKLOAD_STEP_TERM_GRACE_PERIOD_SECONDS):
                logger.warning(f'Slurm workload step {step.step_id} '
                               f'({step.name}) did not exit after TERM; '
                               'escalating to KILL.')
                client.signal_job_step(job_id, step.step_id, 'KILL')
                kill_sent.add(step.step_id)

        if now >= deadline:
            remaining = ', '.join(
                f'{step.step_id} ({step.name})' for step in workload_steps)
            raise RuntimeError(
                'Cannot snapshot the Slurm cluster because workload steps '
                f'are still running after '
                f'{_WORKLOAD_STEP_DRAIN_TIMEOUT_SECONDS}s: {remaining}')
        time.sleep(
            min(POLL_INTERVAL_SECONDS, max(0, deadline - time.monotonic())))


def _wait_for_job_states(client: 'slurm.SlurmClient', job_name: str,
                         states: Set[str], timeout: float) -> bool:
    """Wait until every job with this name is in `states` or gone.

    Returns False if the timeout expires first. Transient query failures
    are tolerated until the deadline: this is only called after the
    termination signals were already delivered, so one failed poll must
    not fail the whole teardown.
    """
    deadline = time.time() + timeout
    while True:
        try:
            jobs_state: Optional[List[str]] = client.get_jobs_state_by_name(
                job_name)
        except exceptions.CommandError as e:
            logger.debug(f'Failed to query the state of job {job_name}, '
                         f'retrying: {e}')
            jobs_state = None
        if jobs_state is not None and all(
                state.strip() in states for state in jobs_state):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_SECONDS)


# An NFS client can transiently serve stale file handles that make rm fail
# partway through a directory. Retrying clears them once the client
# revalidates; the sleep between attempts gives that time to happen.
_SHARED_STATE_CLEANUP_ATTEMPTS = 3
_SHARED_STATE_CLEANUP_RETRY_INTERVAL_SECONDS = 10


def _remove_shared_state_script(
        sky_cluster_home_dir: str,
        preserve_logs: bool,
        command_builder: Callable[[List[str]], str] = shlex.join) -> str:
    """Build a script that empties the shared cluster home on the login node.

    A stop keeps the logs referenced by the jobs database that start restores;
    teardown removes the whole home. Nothing left to remove is the common case,
    because the allocation's own cleanup trap already emptied the home, so the
    script checks that first and never reaches the removal. The removal is
    verified and retried: a stale-file-handle failure would otherwise leave a
    half-deleted home, and the leftovers (e.g. a partially deleted uv-managed
    Python install) break the next start's runtime setup.
    """
    if preserve_logs:
        logs = f'{sky_cluster_home_dir}/sky_logs'
        remove_cmd = command_builder([
            'find', sky_cluster_home_dir, '-depth', '-mindepth', '1', '!',
            '-path', logs, '!', '-path', f'{logs}/*', '-delete'
        ])
        inspect_cmd = command_builder([
            'find', sky_cluster_home_dir, '-mindepth', '1', '-maxdepth', '1',
            '!', '-name', 'sky_logs', '-print', '-quit'
        ])
        verify_cmd = f'leftovers="$({inspect_cmd})" && [ -z "$leftovers" ]'
    else:
        remove_cmd = command_builder(['rm', '-rf', '--', sky_cluster_home_dir])
        verify_cmd = command_builder(['test', '!', '-e', sky_cluster_home_dir])
    # GNU find must be able to return to its starting directory.
    return ('cd /tmp || exit $?\n'
            f'{verify_cmd} && exit 0\n'
            f'for attempt in $(seq {_SHARED_STATE_CLEANUP_ATTEMPTS}); do\n'
            f'  {remove_cmd} && {verify_cmd} && exit 0\n'
            f'  [ "$attempt" = {_SHARED_STATE_CLEANUP_ATTEMPTS} ] || '
            f'sleep {_SHARED_STATE_CLEANUP_RETRY_INTERVAL_SECONDS}\n'
            'done\n'
            'exit 1')


def _cache_slurm_allocation_exit_code(
    client: 'slurm.SlurmClient',
    login_node_runner: command_runner.CommandRunner,
    cluster_name_on_cloud: str,
    provider_config: Dict[str, Any],
    job_id: str,
    nodes: List[str],
) -> None:
    """Capture the result before stopping container keepers triggers EXIT."""
    runtime_dir = _resolve_skypilot_runtime_dir(client, provider_config,
                                                cluster_name_on_cloud)
    script = ('set -e\n'
              f'({_allocation_exit_code_script(runtime_dir)}\n'
              f') > {shlex.quote(runtime_dir + ".exitcode." + job_id)}')
    command = ('srun --propagate=NONE --unbuffered --overlap --chdir=/tmp '
               f'--jobid={shlex.quote(job_id)} '
               f'--nodes={len(nodes)} --ntasks-per-node=1 '
               f'bash -c {shlex.quote(script)}')
    _run_on_login_node(login_node_runner, shlex.split(command),
                       'Failed to preserve the Slurm allocation exit code.')


def _cleanup_slurm_allocation(
    client: 'slurm.SlurmClient',
    login_node_runner: command_runner.CommandRunner,
    cluster_name_on_cloud: str,
    provider_config: Dict[str, Any],
    job_id: str,
    nodes: List[str],
) -> None:
    """Remove per-node state while the Slurm allocation is still active."""
    skypilot_runtime_dir = _resolve_skypilot_runtime_dir(
        client, provider_config, cluster_name_on_cloud)
    global_enroot_name = _enroot_container_name_global_scope(
        cluster_name_on_cloud)
    job_enroot_name = _enroot_container_name_job_scope(cluster_name_on_cloud,
                                                       job_id)
    cleanup_node_script = f"""\
set -e
{_stop_skylet_script(skypilot_runtime_dir)}
if command -v enroot > /dev/null; then
    container_exists() {{
        while IFS= read -r existing; do
            if [ "$existing" = "$1" ]; then
                return 0
            fi
        done < <(enroot list)
        return 1
    }}
    for enroot_name in {shlex.quote(global_enroot_name)} {shlex.quote(job_enroot_name)}; do
        removed=false
        for ((attempt = 1; attempt <= 30; attempt++)); do
            if ! container_exists "$enroot_name"; then
                removed=true
                break
            fi
            if enroot remove -f "$enroot_name" && ! container_exists "$enroot_name"; then
                removed=true
                break
            fi
            sleep 1
        done
        if [ "$removed" != true ]; then
            echo "Failed to remove Enroot container $enroot_name" >&2
            exit 1
        fi
    done
fi
# Keep the task result available to the batch TERM trap after state removal.
if [ ! -f {shlex.quote(skypilot_runtime_dir + ".exitcode." + job_id)} ]; then
    ({_allocation_exit_code_script(skypilot_runtime_dir)}
    ) > {shlex.quote(skypilot_runtime_dir + ".exitcode." + job_id)}
fi
rm -rf -- {shlex.quote(skypilot_runtime_dir)}
"""
    cleanup_node_cmd = (
        'srun --propagate=NONE --unbuffered --overlap --chdir=/tmp '
        f'--jobid={shlex.quote(job_id)} '
        f'--nodes={len(nodes)} --ntasks-per-node=1 '
        f'bash -c {shlex.quote(cleanup_node_script)}')
    _run_on_login_node(
        login_node_runner, shlex.split(cleanup_node_cmd),
        'Failed to clean up the Slurm allocation before cancellation.')


def _remove_leftover_shared_state(
    client: 'slurm.SlurmClient',
    login_node_runner: command_runner.CommandRunner,
    cluster_name_on_cloud: str,
    sky_cluster_home_dir: str,
    preserve_logs: bool,
) -> None:
    """Clean the shared cluster home if the sbatch EXIT trap could not.

    The trap empties the home from inside the allocation, as the job owner, so
    this is the fallback for an allocation that could not run it: a lost node,
    or a job already gone when teardown started. A COMPLETING job may still
    have processes running, the batch script among them, so wait for the job
    to leave the queue rather than race the trap for the same directory.
    """
    if not _wait_for_job_states(client, cluster_name_on_cloud,
                                _TERMINAL_JOB_STATES,
                                _TERMINATION_GRACE_PERIOD_SECONDS):
        logger.debug(f'Job for cluster {cluster_name_on_cloud} has not left '
                     'the queue; leaving the shared cluster state to its '
                     'cleanup trap.')
        return
    _run_on_login_node_best_effort(
        login_node_runner,
        _remove_shared_state_script(
            sky_cluster_home_dir,
            preserve_logs=preserve_logs,
            command_builder=login_node_runner.command_as_user),
        'Failed to clean up shared Slurm cluster state.')


def _cancel_slurm_job(
    client: 'slurm.SlurmClient',
    cluster_name_on_cloud: str,
    inside_slurm_cluster: bool,
    pre_batch_cancel: Optional[Callable[[], None]] = None,
    pre_step_cancel: Optional[Callable[[], None]] = None,
) -> None:
    """Cancel a Slurm virtual-instance allocation and verify it exits."""
    assert not inside_slurm_cluster or (
        pre_batch_cancel is None and pre_step_cancel is None), (
            'Inside-cluster cancellation must leave cleanup to the sbatch EXIT '
            'trap.')
    jobs_state = client.get_jobs_state_by_name(cluster_name_on_cloud)
    if not jobs_state:
        logger.debug(f'Job for cluster {cluster_name_on_cloud} not found, '
                     'it may have been terminated.')
        return
    assert len(jobs_state) == 1, (
        f'Multiple jobs found for cluster {cluster_name_on_cloud}: {jobs_state}'
    )

    job_state = jobs_state[0].strip()
    if job_state in _TERMINAL_JOB_STATES:
        logger.debug(
            f'Job for cluster {cluster_name_on_cloud} is already in a terminal '
            f'state {job_state}. No action needed.')
        return

    if job_state in ('PENDING', 'CONFIGURING'):
        # For pending/configuring jobs, cancel without signal to avoid hangs.
        client.cancel_jobs_by_name(cluster_name_on_cloud, signal=None)
    elif job_state == 'COMPLETING':
        # Job is already being terminated. No action needed.
        logger.debug(
            f'Job for cluster {cluster_name_on_cloud} is already completing. '
            'No action needed.')
    elif inside_slurm_cluster:
        # The sbatch EXIT trap performs cleanup after Slurm accepts the
        # cancellation. A post-cancel wait cannot complete because scancel
        # reaps the skylet performing this stop.
        client.cancel_jobs_by_name(cluster_name_on_cloud,
                                   signal='TERM',
                                   full=True)
    elif job_state not in _ESCALATION_JOB_STATES:
        # Transient states (e.g. STAGING_OUT, SIGNALING) are not holding a
        # steady allocation; a graceful signal is sufficient.
        client.cancel_jobs_by_name(cluster_name_on_cloud,
                                   signal='TERM',
                                   full=True)
    else:
        # For RUNNING/SUSPENDED jobs, TERM all job steps first. This stops
        # processes that hold the container rootfs busy while preserving the
        # allocation for the node cleanup. Signal the batch script only after
        # that cleanup finishes.
        # Both scancel invocations are needed: without --full, scancel signals
        # all job steps but not the batch script; with --full, it signals the
        # batch script and its child processes.
        if pre_step_cancel is not None:
            pre_step_cancel()
        client.cancel_jobs_by_name(cluster_name_on_cloud, signal='TERM')
        if pre_batch_cancel is not None:
            try:
                pre_batch_cancel()
            except Exception as e:  # pylint: disable=broad-except
                logger.warning(
                    'Failed to clean up the Slurm allocation before '
                    'cancellation; proceeding with cancellation. Details: '
                    f'{common_utils.format_exception(e, use_bracket=True)}')
                logger.debug('Full exception details:', exc_info=True)
        client.cancel_jobs_by_name(cluster_name_on_cloud,
                                   signal='TERM',
                                   full=True)
        # Graceful termination is not guaranteed to bring the job down: if
        # any step survives the TERM, it keeps the allocation busy, which
        # blocks the batch script's cleanup srun from starting a step and
        # leaves the job RUNNING indefinitely. Verify the job exits within
        # a grace period, and escalate to a plain scancel (Slurm's own
        # TERM -> KillWait -> KILL sequence) if it does not.
        if _wait_for_job_states(client, cluster_name_on_cloud,
                                _EXITING_JOB_STATES,
                                _TERMINATION_GRACE_PERIOD_SECONDS):
            return
        logger.warning(
            f'Job for cluster {cluster_name_on_cloud} did not exit within '
            f'{_TERMINATION_GRACE_PERIOD_SECONDS}s of the termination '
            'signal. Escalating to a full cancellation.')
        client.cancel_jobs_by_name(cluster_name_on_cloud)
        # The plain scancel moves the job to COMPLETING while Slurm runs
        # its TERM -> KillWait -> KILL sequence, so here require the job to
        # actually leave the queue: a job wedged in COMPLETING (typically
        # non-killable processes) still holds the allocation and must be
        # reported, not treated as success.
        if not _wait_for_job_states(client, cluster_name_on_cloud,
                                    _TERMINAL_JOB_STATES,
                                    _JOB_TERMINATION_TIMEOUT_SECONDS):
            raise RuntimeError(
                f'Slurm job for cluster {cluster_name_on_cloud} is still '
                f'running {_JOB_TERMINATION_TIMEOUT_SECONDS}s after scancel. '
                'The allocation may be leaked; check squeue and cancel the '
                'job manually if needed.')


def terminate_instances(
    cluster_name_on_cloud: str,
    provider_config: Optional[Dict[str, Any]] = None,
    worker_only: bool = False,
) -> None:
    """See sky/provision/__init__.py"""
    assert provider_config is not None, cluster_name_on_cloud

    if worker_only:
        logger.warning(
            'worker_only=True is not supported for Slurm, this is a no-op.')
        return

    # Check if we are running inside a Slurm cluster (only happens with
    # autostop or autodown, where the skylet invokes terminate_instances on
    # the remote cluster). In this case, use local execution instead of SSH.
    # This assumes that the compute node is able to run scancel.
    # TODO(kevin): Validate this assumption.
    inside_slurm_cluster = slurm_utils.is_inside_slurm_cluster()
    client, login_node_runner = _make_client_and_login_runner(
        provider_config, inside_slurm_cluster)
    pre_batch_cancel = None
    pre_step_cancel = None
    if not inside_slurm_cluster:
        running_jobs = client.query_jobs(cluster_name_on_cloud,
                                         ['running', 'suspended'])
        if len(running_jobs) > 1:
            raise RuntimeError(f'Multiple running jobs found for cluster '
                               f'{cluster_name_on_cloud}: {running_jobs}')
        if len(running_jobs) == 1:
            job_id = running_jobs[0]
            nodes, _ = client.get_job_nodes(job_id)
            pre_batch_cancel = lambda: _cleanup_slurm_allocation(
                client, login_node_runner, cluster_name_on_cloud,
                provider_config, job_id, nodes)
            if provider_config.get('container_image') is not None:
                pre_step_cancel = lambda: _cache_slurm_allocation_exit_code(
                    client, login_node_runner, cluster_name_on_cloud,
                    provider_config, job_id, nodes)
    _cancel_slurm_job(client,
                      cluster_name_on_cloud,
                      inside_slurm_cluster,
                      pre_batch_cancel=pre_batch_cancel,
                      pre_step_cancel=pre_step_cancel)
    sky_base_dir = _resolve_sky_base_dir(client, provider_config)
    if not inside_slurm_cluster:
        _remove_leftover_shared_state(client,
                                      login_node_runner,
                                      cluster_name_on_cloud,
                                      _sky_cluster_home_dir(
                                          sky_base_dir, cluster_name_on_cloud),
                                      preserve_logs=False)
    # Only a container cluster ever creates a snapshot directory.
    if provider_config.get('container_image') is not None:
        snapshot_dir = _snapshot_dir(sky_base_dir, cluster_name_on_cloud,
                                     provider_config.get('snapshot_id'))
        _remove_snapshot_path_best_effort(login_node_runner, snapshot_dir,
                                          'Slurm container snapshot')


def open_ports(
    cluster_name_on_cloud: str,
    ports: List[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> None:
    """See sky/provision/__init__.py"""
    del cluster_name_on_cloud, ports, provider_config
    pass


def cleanup_ports(
    cluster_name_on_cloud: str,
    ports: List[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> None:
    """See sky/provision/__init__.py"""
    del cluster_name_on_cloud, ports, provider_config
    pass


def _build_pyxis_args(cluster_name_on_cloud: str) -> str:
    """Build pyxis/enroot container args for srun.

    Uses :exec flag to attach to the already-running container (started with
    sleep infinity in sbatch). Container settings like --container-remap-root,
    --container-writable are preserved from when the container was created.
    """
    container_name = slurm_utils.pyxis_container_name(cluster_name_on_cloud)
    quoted_name = shlex.quote(container_name)
    return f'--container-remap-root --container-name={quoted_name}:exec'


def get_command_runners(
    cluster_info: common.ClusterInfo,
    **credentials: Dict[str, Any],
) -> List[command_runner.SlurmCommandRunner]:
    """Get a command runner for the given cluster."""
    # For Slurm, we use the login node credentials from provider_config['ssh']
    # instead of `credentials` which is for ssh'ing to the SkyPilot cluster.
    del credentials
    assert cluster_info.provider_config is not None, cluster_info

    if cluster_info.head_instance_id is None:
        # No running job found
        return []

    head_instance = cluster_info.get_head_instance()
    assert head_instance is not None, 'Head instance not found'
    cluster_name_on_cloud = head_instance.tags.get(
        constants.TAG_SKYPILOT_CLUSTER_NAME, None)
    assert cluster_name_on_cloud is not None, cluster_info

    # There can only be one InstanceInfo per instance_id.
    instances = [
        instance_infos[0] for instance_infos in cluster_info.instances.values()
    ]

    provider_config = cluster_info.provider_config

    # Get login node SSH credentials.
    login_node_ssh_config = provider_config['ssh']
    login_node_ssh_hostname = login_node_ssh_config['hostname']
    login_node_ssh_port = int(login_node_ssh_config.get('port', 22))
    login_node_ssh_user = login_node_ssh_config['user']
    login_node_ssh_private_key = login_node_ssh_config.get('private_key', None)
    login_node_ssh_proxy_command = login_node_ssh_config.get(
        'proxycommand', None)
    login_node_ssh_proxy_jump = login_node_ssh_config.get('proxyjump', None)
    login_node_identities_only = login_node_ssh_config.get(
        'identities_only', False)
    # For Slurm, multiple SkyPilot clusters may share the same underlying
    # Slurm login node. By using a fixed ssh_control_name ('__default__'),
    # we ensure that all connections to the same login node reuse the same
    # SSH ControlMaster process, avoiding repeated SSH handshakes.
    #
    # The %C token in ControlPath (see ssh_options_list) ensures that
    # connections to different login nodes use different sockets, avoiding
    # collisions between different Slurm clusters.
    ssh_control_name = command_runner.DEFAULT_SSH_CONTROL_NAME

    slurm_user = provider_config.get('slurm_user')
    client = slurm.SlurmClient(
        login_node_ssh_hostname,
        login_node_ssh_port,
        login_node_ssh_user,
        login_node_ssh_private_key,
        ssh_proxy_command=login_node_ssh_proxy_command,
        ssh_proxy_jump=login_node_ssh_proxy_jump,
        identities_only=login_node_identities_only,
        slurm_user=slurm_user,
    )
    skypilot_runtime_dir = _resolve_skypilot_runtime_dir(
        client, provider_config, cluster_name_on_cloud)
    sky_base_dir = _resolve_sky_base_dir(client, provider_config)
    sky_cluster_home_dir = _sky_cluster_home_dir(sky_base_dir,
                                                 cluster_name_on_cloud)
    # Container-ness is persisted in the cluster config at launch
    # (provider.container_image). It must not be probed over the shared
    # filesystem: NFS attribute caching on the login node can hide the
    # marker file right after the allocation wrote it, which would
    # silently run a container cluster on the host as the login user.
    container_image = provider_config.get('container_image')
    container_args = (_build_pyxis_args(cluster_name_on_cloud)
                      if container_image is not None else None)

    runners = [
        # Note: For Slurm, the external IP for all instances is the same,
        # it is the login node's. The internal IP is the private IP of the node.
        command_runner.SlurmCommandRunner(
            (instance_info.external_ip or '', instance_info.ssh_port),
            login_node_ssh_user,
            login_node_ssh_private_key,
            sky_dir=sky_cluster_home_dir,
            skypilot_runtime_dir=skypilot_runtime_dir,
            job_id=instance_info.tags['job_id'],
            slurm_node=instance_info.tags['node'],
            ssh_proxy_jump=login_node_ssh_proxy_jump,
            ssh_proxy_command=login_node_ssh_proxy_command,
            ssh_control_name=ssh_control_name,
            container_args=container_args,
            slurm_user=slurm_user,
            enable_interactive_auth=True,
            # Allow ssh-agent and default key fallback for Slurm.
            disable_identities_only=True) for instance_info in instances
    ]

    return runners
