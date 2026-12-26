"""Exceptions."""
import builtins
import enum
import traceback
import types
import typing
from typing import Any, Dict, List, Optional, Sequence

from sky.backends import backend
from sky.utils import env_options
from sky.utils import serialize_utils

if typing.TYPE_CHECKING:
    from sky import jobs as managed_jobs
    from sky.skylet import job_lib
    from sky.utils import status_lib

# Return code for keyboard interruption and SIGTSTP
KEYBOARD_INTERRUPT_CODE = 130
SIGTSTP_CODE = 146
RSYNC_FILE_NOT_FOUND_CODE = 23
# Arbitrarily chosen value. Used in SkyPilot's storage mounting scripts
MOUNT_PATH_NON_EMPTY_CODE = 42
# Arbitrarily chosen value. Used to provision Kubernetes instance in Skypilot
INSUFFICIENT_PRIVILEGES_CODE = 52
# Return code when git command is ran in a dir that is not git repo
GIT_FATAL_EXIT_CODE = 128
# Return code from bash when a command is not found
COMMAND_NOT_FOUND_EXIT_CODE = 127
# Architecture, such as arm64, not supported by the dependency
ARCH_NOT_SUPPORTED_EXIT_CODE = 133


def is_safe_exception(exc: BaseException) -> bool:
    """Returns True if the exception is safe to send to clients.

    Safe exceptions are:
    1. Built-in exceptions
    2. SkyPilot's own exceptions

    Args:
        exc: The exception to check, accept BaseException to handle SystemExit
            and KeyboardInterrupt.

    Returns:
        True if the exception is safe to send to clients, False otherwise.
    """
    module = type(exc).__module__

    # Builtin exceptions (e.g., ValueError, RuntimeError)
    if module == 'builtins':
        return True

    # SkyPilot exceptions
    if module.startswith('sky.'):
        return True

    return False


def wrap_exception(exc: BaseException) -> BaseException:
    """Wraps non-safe exceptions into SkyPilot exceptions

    This is used to wrap exceptions that are not safe to deserialize at clients.

    Examples include exceptions from cloud providers whose packages are not
    available at clients.
    """
    if is_safe_exception(exc):
        return exc

    return CloudError(message=str(exc),
                      cloud_provider=type(exc).__module__.split('.')[0],
                      error_type=type(exc).__name__)


# Accept BaseException to handle SystemExit and KeyboardInterrupt
def serialize_exception(e: BaseException) -> Dict[str, Any]:
    """Serialize the exception.

    This function also wraps any unsafe exceptions (e.g., cloud exceptions)
    into SkyPilot's CloudError before serialization to ensure clients can
    deserialize them without needing cloud provider packages installed.
    """
    # Wrap unsafe exceptions before serialization
    e = wrap_exception(e)

    stacktrace = getattr(e, 'stacktrace', None)
    attributes = e.__dict__.copy()
    if 'stacktrace' in attributes:
        del attributes['stacktrace']
    for attr_k in list(attributes.keys()):
        attr_v = attributes[attr_k]
        if isinstance(attr_v, types.TracebackType):
            attributes[attr_k] = traceback.format_tb(attr_v)
        if isinstance(attr_v, backend.ResourceHandle):
            attributes[attr_k] = (
                serialize_utils.prepare_handle_for_backwards_compatibility(
                    attr_v))

    data = {
        'type': e.__class__.__name__,
        'message': str(e),
        'args': e.args,
        'attributes': attributes,
        'stacktrace': stacktrace,
    }
    if isinstance(e, SkyPilotExcludeArgsBaseException):
        data['args'] = tuple()
    return data


def deserialize_exception(serialized: Any) -> Exception:
    """Deserialize the exception.

    Handles non-standard inputs gracefully (None, str, partial dicts) to
    avoid crashing when the server returns unexpected error responses.
    """
    if serialized is None:
        return RuntimeError('Unknown server error (no detail in response)')
    if isinstance(serialized, str):
        return RuntimeError(serialized)
    if not isinstance(serialized, dict) or 'type' not in serialized:
        return RuntimeError(f'Server error: {serialized}')
    exception_type = serialized['type']
    if hasattr(builtins, exception_type):
        exception_class = getattr(builtins, exception_type)
    else:
        exception_class = globals().get(exception_type, None)
    if exception_class is None:
        # Unknown exception type.
        return Exception(
            f'{exception_type}: {serialized.get("message", serialized)}')
    e = exception_class(*serialized.get('args', ()),
                        **serialized.get('attributes', {}))
    stacktrace = serialized.get('stacktrace')
    if stacktrace is not None:
        setattr(e, 'stacktrace', stacktrace)
    return e


class CloudError(Exception):
    """Wraps cloud-specific errors into a SkyPilot exception."""

    def __init__(self, message: str, cloud_provider: str, error_type: str):
        super().__init__(message)
        self.cloud_provider = cloud_provider
        self.error_type = error_type

    def __str__(self):
        return (f'{self.cloud_provider} error ({self.error_type}): '
                f'{super().__str__()}')


class InvalidSkyPilotConfigError(ValueError):
    """Raised when the SkyPilot config is invalid."""
    pass


class ResourcesUnavailableError(Exception):
    """Raised when resources are unavailable.

    This is mainly used for the APIs in sky.execution; please refer to
    the docstring of sky.launch for more details about how the
    failover_history will be set.
    """

    def __init__(self,
                 message: str,
                 no_failover: bool = False,
                 failover_history: Optional[List[Exception]] = None) -> None:
        super().__init__(message)
        self.no_failover = no_failover
        if failover_history is None:
            failover_history = []
        # Copy the list to avoid modifying from outside.
        self.failover_history: List[Exception] = list(failover_history)

    def with_failover_history(
            self,
            failover_history: List[Exception]) -> 'ResourcesUnavailableError':
        # Copy the list to avoid modifying from outside.
        self.failover_history = list(failover_history)
        return self

    def refused_by_config(self) -> bool:
        """Whether every failover candidate was refused by its config, so no
        retry can succeed."""
        return bool(self.failover_history) and all(
            isinstance(e, InvalidCloudConfigs) for e in self.failover_history)


class KubernetesResourceNotServedError(Exception):
    """The Kubernetes API server does not serve a resource type.

    For example, the CRD that defines it is not installed.
    """
    pass


class KubeAPIUnreachableError(ResourcesUnavailableError):
    """Raised when the Kubernetes API is currently unreachable.

    This is a subclass of ResourcesUnavailableError to trigger same failover
    behavior as other ResourcesUnavailableError.
    """
    pass


class KubernetesValidationError(Exception):
    """Raised when the Kubernetes validation fails.

    It stores a list of strings that represent the path to the field which
    caused the validation error.
    """

    def __init__(self, path: List[str], message: str):
        super().__init__(message)
        self.path = path


class InvalidCloudConfigs(Exception):
    """Raised when invalid configurations are provided for a given cloud.

    Raise it only before provisioning: its handlers assume nothing was
    provisioned. During a launch, the launchable it refuses is blocked in
    every region, except on Kubernetes and SSH, where only its context is
    (see RetryingVmProvisioner._retry_zones).
    """
    pass


class InvalidCloudCredentials(Exception):
    """Raised when the cloud credentials are invalid."""
    pass


class InconsistentHighAvailabilityError(Exception):
    """Raised when the high availability property in the user config
    is inconsistent with the actual cluster."""
    pass


class ProvisionPrechecksError(Exception):
    """Raised when a managed job fails prechecks before provision.

    Developer note: For now this should only be used by managed
    jobs code path (technically, this can/should be raised by the
    lower-level sky.launch()). Please refer to the docstring of
    `jobs.recovery_strategy._launch` for more details about when
    the error will be raised.

    Args:
        reasons: (Sequence[Exception]) The reasons why the prechecks failed.
    """

    def __init__(self, reasons: Sequence[Exception]) -> None:
        super().__init__()
        self.reasons = reasons


class ManagedJobReachedMaxRetriesError(Exception):
    """Raised when a managed job fails to be launched after maximum retries.

    Developer note: For now this should only be used by managed jobs code
    path. Please refer to the docstring of `jobs.recovery_strategy._launch`
    for more details about when the error will be raised.
    """
    pass


class ManagedJobStatusError(Exception):
    """Raised when a managed job task status update is invalid.

    For instance, a RUNNING job cannot become PENDING.
    """
    pass


class ManagedJobRecordMissingError(Exception):
    """Raised when a managed job's database record no longer exists.

    A job-state read or write found no row for the job, so callers should
    stop retrying bookkeeping that can never be recorded.
    """
    pass


class ResourcesMismatchError(Exception):
    """Raised when resources are mismatched."""
    pass


class ProvisionUnsupportedError(Exception):
    """Raised when a provisioner cannot ever satisfy a request.

    Distinct from ResourcesUnavailableError, which means "not enough room
    right now" and is worth retrying or failing over for. This means the
    request itself cannot be served by this target no matter how long we
    wait: an input shape the provisioner does not implement, a feature the
    target lacks, a combination it has no way to render.

    Provisioners raise it from their own launch path once they can tell,
    which is often only after the config has been resolved. Failover treats
    the candidate as permanently unusable rather than capacity-starved, and
    a caller that retries until resources appear stops instead of waiting
    for a condition that will never change.
    """
    pass


class ProvisionPolicyError(Exception):
    """A provisioning policy rejected this launch.

    Other requested offers may still succeed.
    """

    def __reduce__(self):
        # Older clients can still read the message when this error is pickled
        # inside a launch's failover history.
        return deserialize_exception, (serialize_exception(self),)


class SpotPriceAboveCapError(ProvisionPolicyError, ResourcesUnavailableError):
    """The policy rejected this offer at the current spot price."""

    WAITING_REASON = ('Waiting for the spot price to fall to or below '
                      'the policy cap.')


def spot_price_retry_reason(
        failover_history: Sequence[Exception]) -> Optional[str]:
    """Explain the wait if price blocked every offer that could be retried."""
    retryable = [
        e for e in failover_history if isinstance(e, ResourcesUnavailableError)
    ]
    if retryable and all(
            isinstance(e, SpotPriceAboveCapError) for e in retryable):
        return SpotPriceAboveCapError.WAITING_REASON
    return None


class SkyPilotExcludeArgsBaseException(Exception):
    """Base class for exceptions that don't need args while serialization.

    Due to our serialization/deserialization logic, when an exception does
    not take `args` as an argument in __init__, `args` should not be included
    in the serialized exception.

    This is useful when an exception needs to construct the error message based
    on the arguments passed in instead of directly having the error message as
    the first argument in __init__. Refer to `CommandError` for an example.
    """
    pass


class CommandFailureException(SkyPilotExcludeArgsBaseException):
    """Raised if a command fails for some reason.

    Args:
        command: The command that was run.
        failure: The mode of failure.
        error_msg: The error message to print.
        detailed_reason: Detailed output from the failure, if possible.
    """

    def __init__(self, command: str, failure: str, error_msg: str,
                 detailed_reason: Optional[str]) -> None:
        self.command = command
        self.failure = failure
        self.error_msg = error_msg
        self.detailed_reason = detailed_reason

        if not command:
            message = error_msg
        else:
            if (len(command) > 100 and
                    not env_options.Options.SHOW_DEBUG_INFO.get()):
                # Chunk the command to avoid overflow.
                command = command[:100] + '...'
            message = (f'Command {command} {failure}.\n'
                       f'{error_msg}\n{detailed_reason}')
        super().__init__(message)


class CommandError(CommandFailureException):
    """Raised when a command returns a non-zero exit code.

    Args:
        returncode: The returncode of the command.
        command: The command that was run.
        error_msg: The error message to print.
        detailed_reason: The stderr of the command.
        failure: Normally constructed from returncode, but included for serde.
    """

    def __init__(self,
                 returncode: int,
                 command: str,
                 error_msg: str,
                 detailed_reason: Optional[str],
                 failure: Optional[str] = None) -> None:
        self.returncode = returncode
        if failure is None:
            failure = f'failed with return code {returncode}'
        super().__init__(command, failure, error_msg, detailed_reason)


class ClusterNotUpError(Exception):
    """Raised when a cluster is not up."""

    def __init__(self,
                 message: str,
                 cluster_status: Optional['status_lib.ClusterStatus'] = None,
                 handle: Optional['backend.ResourceHandle'] = None) -> None:
        super().__init__(message)
        self.cluster_status = cluster_status
        self.handle = handle


class ClusterSetUpError(Exception):
    """Raised when a cluster has setup error."""
    pass


class ClusterDoesNotExist(ValueError):
    """Raise when trying to operate on a cluster that does not exist."""
    # This extends ValueError for compatibility reasons - we used to throw
    # ValueError instead of this.
    pass


class CachedClusterUnavailable(Exception):
    """Raised when a cached cluster record is unavailable."""
    pass


class NotSupportedError(Exception):
    """Raised when a feature is not supported."""
    pass


class QueueCursorNotSupportedError(NotSupportedError):
    """Raised when the managed jobs queue cannot be paged by `after_job_id`."""
    pass


class StorageError(Exception):
    pass


class StorageSpecError(ValueError):
    # Errors raised due to invalid specification of the Storage object
    pass


class StorageWorkspaceError(StorageSpecError):
    """The storage named exists, but not in a workspace the caller can read,
    or the controller runs for, or the active one when that is required."""
    pass


class StorageInitError(StorageError):
    # Error raised when Initialization fails - either due to permissions,
    # unavailable name, or other reasons.
    pass


class StorageBucketCreateError(StorageInitError):
    # Error raised when bucket creation fails.
    pass


class StorageBucketGetError(StorageInitError):
    # Error raised if attempt to fetch an existing bucket fails.
    pass


class StorageBucketDeleteError(StorageError):
    # Error raised if attempt to delete an existing bucket fails.
    pass


class StorageUploadError(StorageError):
    # Error raised when bucket is successfully initialized, but upload fails,
    # either due to permissions, ctrl-c, or other reasons.
    pass


class StorageSourceError(StorageSpecError):
    # Error raised when the source of the storage is invalid. E.g., does not
    # exist, malformed path, or other reasons.
    pass


class StorageNameError(StorageSpecError):
    # Error raised when the source of the storage is invalid. E.g., does not
    # exist, malformed path, or other reasons.
    pass


class StorageModeError(StorageSpecError):
    # Error raised when the storage mode is invalid or does not support the
    # requested operation (e.g., passing a file as source to MOUNT mode)
    pass


class StorageExternalDeletionError(StorageBucketGetError):
    # Error raised when the bucket is attempted to be fetched while it has been
    # deleted externally.
    pass


class NonExistentStorageAccountError(StorageExternalDeletionError):
    # Error raise when storage account provided through config.yaml or read
    # from store handle(local db) does not exist.
    pass


class FetchClusterInfoError(Exception):
    """Raised when fetching the cluster info fails."""

    class Reason(enum.Enum):
        HEAD = 'HEAD'
        WORKER = 'WORKER'
        UNKNOWN = 'UNKNOWN'

    def __init__(self, reason: Reason) -> None:
        super().__init__()
        self.reason = reason


class NetworkError(Exception):
    """Raised when network fails."""
    pass


class ClusterStatusFetchingError(Exception):
    """Raised when fetching the cluster status fails."""
    pass


class ManagedJobUserCancelledError(Exception):
    """Raised when a user cancels a managed job."""
    pass


class InvalidClusterNameError(Exception):
    """Raised when the cluster name is invalid."""
    pass


class InvalidRecipeNameError(Exception):
    """Raised when the recipe name is invalid."""
    pass


class InvalidWorkspaceNameError(Exception):
    """Raised when the workspace name is invalid."""
    pass


class InvalidUserIdError(Exception):
    """Raised when a user id does not have the expected form."""
    pass


class WorkspaceConfigConflictError(Exception):
    """Raised when a workspace update was based on an outdated config.

    The caller sent the config it started from (``expected_config``) and the
    workspace no longer holds it, i.e. someone else changed the workspace in
    the meantime.
    """
    pass


class WorkspaceAmbiguousError(SkyPilotExcludeArgsBaseException):
    """Raised when a user belongs to multiple workspaces and none is chosen.

    Carries the list of accessible workspace names so callers (CLI / API
    handlers) can format consistent guidance pointing the user at
    `sky workspace use <name>` or `~/.sky/config.yaml`. The `--workspace`
    flag is listed as a footnote because it only exists on the launch
    commands (`sky launch` / `sky jobs launch`); listing it as a main
    fix would mislead users of the other commands that write.

    `note` is an optional drift explanation populated when the user has a
    saved preference that is no longer accessible — so the user understands
    why their previous default stopped working.
    """

    # Recovery guidance shared between the exception message and the
    # `sky workspace info` hint paragraph. Kept as a classmethod so the
    # two surfaces don't drift; not parameterized on `accessible` because
    # both call sites already show the list separately (the exception
    # message via the preamble, the CLI via the `Accessible:` tree row).
    @classmethod
    def recovery_hint(cls) -> str:
        return ('SkyPilot can\'t pick one automatically for this command. '
                'To proceed:\n'
                '  - run `sky workspace use <name>` to set your default, or\n'
                '  - set `active_workspace: <name>` in `~/.sky/config.yaml`.\n'
                '\n'
                'Or, for a one-shot override on `sky launch` / '
                '`sky jobs launch`, pass `--workspace <name>`.')

    def __init__(self, accessible: List[str], note: Optional[str] = None):
        self.accessible = sorted(accessible)
        self.note = note
        names = ', '.join(self.accessible)
        note_line = f'\nNote: {note}.' if note else ''
        super().__init__(f'You belong to multiple workspaces: {names}.'
                         f'{note_line}\n{self.recovery_hint()}')

    def __reduce__(self):
        # SkyPilot's request executor pickles exceptions raised by a
        # request (see sky/server/requests/serializers/encoders.py)
        # and unpickles them in the client. The default exception
        # pickle protocol reconstructs via `cls(*self.args)`, where
        # `self.args` is the (already-formatted) message string set
        # by super().__init__ above. Reconstructing via
        # `WorkspaceAmbiguousError(message_string)` would then sort
        # the individual characters of that string into `accessible`
        # and rebuild a garbled guidance message. Override
        # `__reduce__` to preserve the real constructor arguments
        # across the round-trip.
        return (self.__class__, (self.accessible, self.note))


class RecipeAlreadyExistsError(Exception):
    """Raised when attempting to create a recipe with an existing name."""
    pass


class CloudUserIdentityError(Exception):
    """Raised when the cloud identity is invalid."""
    pass


class ClusterOwnerIdentityMismatchError(Exception):
    """The cluster's owner identity does not match the current user identity."""
    pass


class NoCloudAccessError(Exception):
    """Raised when all clouds are disabled."""
    pass


class AWSAzFetchingError(SkyPilotExcludeArgsBaseException):
    """Raised when fetching the AWS availability zone fails."""

    class Reason(enum.Enum):
        """Reason for fetching availability zone failure."""

        AUTH_FAILURE = 'AUTH_FAILURE'
        AZ_PERMISSION_DENIED = 'AZ_PERMISSION_DENIED'
        ENDPOINT_CONNECTION_ERROR = 'ENDPOINT_CONNECTION_ERROR'

        @property
        def message(self) -> str:
            if self == self.AUTH_FAILURE:
                return ('Failed to access AWS services. Please check your AWS '
                        'credentials.')
            elif self == self.AZ_PERMISSION_DENIED:
                return (
                    'Failed to retrieve availability zones. '
                    'Please ensure that the `ec2:DescribeAvailabilityZones` '
                    'action is enabled for your AWS account in IAM. '
                    'Ref: https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeAvailabilityZones.html.'  # pylint: disable=line-too-long
                )
            elif self == self.ENDPOINT_CONNECTION_ERROR:
                return ('Failed to connect to the AWS EC2 endpoint. '
                        'This may be due to network issues or the region being '
                        'unreachable from the current network environment.')
            else:
                raise ValueError(f'Unknown reason {self}')

    def __init__(self, region: str,
                 reason: 'AWSAzFetchingError.Reason') -> None:
        self.region = region
        self.reason = reason

        super().__init__(reason.message)


class ServeUserTerminatedError(Exception):
    """Raised by serve controller when a user tear down the service."""
    pass


class PortDoesNotExistError(Exception):
    """Raised when the port does not exist."""


class PoolDoesNotExistError(Exception):
    """Raised when the pool a managed job is bound to no longer exists.

    This is unrecoverable for the job: it can never launch into the pool
    again, so callers should fail the job instead of retrying.
    """


class UserRequestRejectedByPolicy(Exception):
    """Raised when a user request is rejected by an admin policy."""
    pass


class NoClusterLaunchedError(Exception):
    """No cluster launched, so cleanup can be skipped during failover."""
    pass


class RequestCancelled(Exception):
    """Raised when a request is cancelled."""
    pass


class ApiServerConnectionError(RuntimeError):
    """Raised when the API server cannot be connected."""

    def __init__(self,
                 server_url: str,
                 reason: Optional[str] = None,
                 health_check_command: Optional[str] = None):
        reason_str = f' ({reason})' if reason else ''
        if health_check_command is None:
            health_check_command = f'curl {server_url}/api/health'
        super().__init__(
            f'Could not connect to SkyPilot API server at {server_url}'
            f'{reason_str}. Please ensure that the server is running. '
            f'Try: {health_check_command}')


class ApiServerAuthenticationError(RuntimeError):
    """Raised when authentication is required for the API server."""

    def __init__(self, server_url: str):
        super().__init__(
            f'Authentication required for SkyPilot API server at {server_url}. '
            f'Please run:\n'
            f'  sky api login -e {server_url}')


class APIVersionMismatchError(RuntimeError):
    """Raised when the API version mismatch."""
    pass


class APINotSupportedError(RuntimeError):
    """Raised when the API is not supported by the remote peer."""
    pass


class PortForwardStartupError(RuntimeError):
    """Raised when `kubectl port-forward` never becomes ready.

    Subclasses RuntimeError, which is what these call sites raised before, so
    existing broad handlers keep working. Lets the metrics federation separate
    "the tunnel never came up" from "the Prometheus behind it answered badly".
    """
    pass


class JobExitCode(enum.IntEnum):
    """Job exit code enum.

    These codes are used as return codes for job-related operations and as
    process exit codes to indicate job status.
    """

    SUCCEEDED = 0
    """The job completed successfully"""

    FAILED = 100
    """The job failed (due to user code, setup, or driver failure)"""

    NOT_FINISHED = 101
    """The job has not finished yet"""

    NOT_FOUND = 102
    """The job was not found"""

    CANCELLED = 103
    """The job was cancelled by the user"""

    @classmethod
    def from_job_status(cls,
                        status: Optional['job_lib.JobStatus']) -> 'JobExitCode':
        """Convert a job status to an exit code."""
        # Import here to avoid circular imports
        # pylint: disable=import-outside-toplevel
        from sky.skylet import job_lib

        if status is None:
            return cls.NOT_FOUND

        if not status.is_terminal():
            return cls.NOT_FINISHED

        if status == job_lib.JobStatus.SUCCEEDED:
            return cls.SUCCEEDED

        if status == job_lib.JobStatus.CANCELLED:
            return cls.CANCELLED

        if status in job_lib.JobStatus.user_code_failure_states(
        ) or status == job_lib.JobStatus.FAILED_DRIVER:
            return cls.FAILED

        # Should not hit this case, but included to avoid errors
        return cls.FAILED

    @classmethod
    def from_managed_job_status(
            cls,
            status: Optional['managed_jobs.ManagedJobStatus']) -> 'JobExitCode':
        """Convert a managed job status to an exit code."""
        # Import here to avoid circular imports
        # pylint: disable=import-outside-toplevel
        from sky import jobs as managed_jobs

        if status is None:
            return cls.NOT_FOUND

        if not status.is_terminal():
            return cls.NOT_FINISHED

        if status == managed_jobs.ManagedJobStatus.SUCCEEDED:
            return cls.SUCCEEDED

        if status == managed_jobs.ManagedJobStatus.CANCELLED:
            return cls.CANCELLED

        if status.is_failed():
            return cls.FAILED

        # Should not hit this case, but included to avoid errors
        return cls.FAILED


class ExecutionRetryableError(Exception):
    """Raised when task execution fails and should be retried."""

    def __init__(self, message: str, hint: str,
                 retry_wait_seconds: int) -> None:
        super().__init__(message)
        self.hint = hint
        self.retry_wait_seconds = retry_wait_seconds

    def __reduce__(self):
        # Make sure the exception is picklable
        return (self.__class__, (str(self), self.hint, self.retry_wait_seconds))


class ExecutionPausedError(ExecutionRetryableError):
    """Pause execution mid-attempt while keeping provisioned resources.

    Raised from inside an in-progress attempt waiting on an external condition
    (e.g. a cluster lock held by another operation). Any partially provisioned
    resources are kept so the request can resume, so teardown layers must not
    clean up the resources.

    ``continue_condition`` optionally says how to wait for the resume signal
    (see ``continue_condition.py``); it must be picklable, as the error crosses
    the worker/scheduler process boundary. ``retry_wait_seconds`` is the
    fallback wait when it is absent.

    ``resume_state`` is an opaque string for the re-run. The executor stores it
    with the request, and the re-run reads it with
    ``common_utils.get_resume_state()``. A pause that leaves it None keeps the
    state of the previous pause.
    """

    def __init__(self,
                 message: str,
                 hint: str,
                 retry_wait_seconds: int,
                 continue_condition: Optional[Any] = None,
                 resume_state: Optional[str] = None) -> None:
        super().__init__(message, hint, retry_wait_seconds)
        self.continue_condition = continue_condition
        self.resume_state = resume_state

    def __reduce__(self):
        # Make sure the exception is picklable
        return (self.__class__, (str(self), self.hint, self.retry_wait_seconds,
                                 self.continue_condition, self.resume_state))


class ExecutionPoolFullError(Exception):
    """Raised when the execution pool is full."""


class RequestAlreadyExistsError(Exception):
    """Raised when a request is already exists."""
    pass


class PermissionDeniedError(Exception):
    """Raised when a user does not have permission to access a resource."""
    pass


class StorageReadOnlyError(StorageSpecError, PermissionDeniedError):
    """The storage named is in a workspace the caller can only read.

    A ``StorageSpecError`` so a managed job naming it fails its prechecks,
    and a ``PermissionDeniedError`` so callers that handle denials still
    catch it."""
    pass


class QueueNotAllowedError(PermissionDeniedError):
    """Raised when a job's queue is not in its workspace's allowed queues."""
    pass


class InfraTargetNotFoundError(ValueError):
    """Raised when a named Kubernetes context or Slurm cluster is not found.

    Also what a caller gets for a target outside their workspaces, so a hidden
    target reads the same as a missing one.
    """
    pass


class NoWorkspaceAccessError(PermissionDeniedError):
    """Raised when the user has no accessible workspaces at all.

    A subclass of PermissionDeniedError so existing handlers still catch it,
    while specific tests / UI can distinguish "zero accessible workspaces"
    from a per-workspace permission denial.
    """
    pass


class VolumeNotReadyError(Exception):
    """Raised when a volume is not ready."""
    pass


class VolumeNotFoundError(Exception):
    """Raised when a volume is not found."""
    pass


class VolumeTopologyConflictError(Exception):
    """Raised when the there is conflict in the volumes and compute topology"""
    pass


class ServerTemporarilyUnavailableError(Exception):
    """Raised when the server is temporarily unavailable."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def __str__(self):
        return ('SkyPilot API server is temporarily unavailable: '
                f'{self.message}. Please try again later.')


class RestfulPolicyError(Exception):
    """Raised when failed to call a RESTful policy."""
    pass


class GitError(Exception):
    """Raised when a git operation fails."""
    pass


class RequestInterruptedError(Exception):
    """Raised when a request is interrupted by the server.
    Client is expected to retry the request immediately when
    this error is raised.
    """
    pass


class SkyletInternalError(Exception):
    """Raised when a Skylet internal error occurs."""
    pass


class SkyletMethodNotImplementedError(Exception):
    """Raised when a Skylet gRPC method is not implemented on the server."""
    pass


class SkyletUnavailableError(Exception):
    """Raised when the Skylet gRPC server is unreachable."""
    pass


class PoolRefusedError(Exception):
    """The jobs controller refused a pool for the job's workspace.

    Raised and handled on the API server, which words the error the user sees.
    """

    def __init__(self, exists: bool, workspace: Optional[str]) -> None:
        # The workspace stays out of the message: it may be one the caller
        # cannot read, and a chained exception's message reaches the client.
        super().__init__('Pool refused by the jobs controller.')
        self.exists = exists
        self.workspace = workspace


class UserIdConflictError(Exception):
    """A user's id is already held by a user with a different name."""

    def __init__(self, user_id: str, existing_name: Optional[str],
                 incoming_name: str) -> None:
        # The existing name stays out of the message: it is another user's
        # identity, and callers may surface the message to the client.
        super().__init__(f'User id {user_id} for {incoming_name!r} is already '
                         'held by another user.')
        self.user_id = user_id
        self.existing_name = existing_name
        self.incoming_name = incoming_name


# Exception types that indicate gRPC failed and the caller should fall
# back to the legacy SSH code path.
SKYLET_GRPC_FALLBACK_ERRORS = (
    SkyletMethodNotImplementedError,
    SkyletUnavailableError,
)


class ClientError(Exception):
    """Raised when a there is a client error occurs.

    If a request encounters a ClientError, it will not be retried to the server.
    """
    pass


class ConcurrentWorkerExhaustedError(Exception):
    """Raised when the concurrent worker is exhausted."""
    pass


class PolicyLockTimeoutError(RuntimeError):
    """The casbin policy lock was not acquired in time.

    A `RuntimeError` so existing handlers keep catching it; not a
    `LockTimeout`, whose handlers expect a different lock.
    """
    pass
