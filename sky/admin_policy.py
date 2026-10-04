"""Interface for admin-defined policy for user requests."""
import abc
import dataclasses
import typing
from typing import Optional

import colorama
import pydantic

import sky
from sky import exceptions
from sky import models
from sky.adaptors import common as adaptors_common
from sky.server.requests import request_names
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import ux_utils
from sky.utils import yaml_utils

if typing.TYPE_CHECKING:
    import requests
else:
    requests = adaptors_common.LazyImport('requests')


class RequestOptions(pydantic.BaseModel):
    """Request options for admin policy.

    Args:
        cluster_name: Name of the cluster to create/reuse. It is None if not
            specified by the user.
        idle_minutes_to_autostop: Autostop setting requested by a user. The
            cluster will be set to autostop after this many minutes of idleness.
        down: If true, use autodown rather than autostop.
        dryrun: Is the request a dryrun?
    """
    cluster_name: Optional[str]
    # Keep these two fields for backward compatibility. The values are copied
    # from task.resources.autostop_config, so that legacy admin policy plugins
    # can still read the correct autostop config from request options before
    # we drop the compatibility.
    # TODO(aylei): remove these fields after 0.12.0
    idle_minutes_to_autostop: Optional[int]
    down: bool
    dryrun: bool


class _UserRequestBody(pydantic.BaseModel):
    """Auxiliary model to validate and serialize a user request."""
    # We have to use serialized YAML string, instead of a dict, because dict
    # will be converted to JSON string, which will lose the None key.
    task: str
    skypilot_config: str
    request_name: str
    request_options: Optional[RequestOptions] = None
    at_client_side: bool = False
    user: str
    # Client version information (server-side only)
    client_api_version: Optional[int] = None
    client_version: Optional[str] = None


@dataclasses.dataclass
class UserRequest:
    """A user request.

    A "user request" is defined as a `sky launch / exec` command or its API
    equivalent.

    `sky jobs launch / serve up` involves multiple launch requests, including
    the launch of controller and clusters for a job (which can have multiple
    tasks if it is a pipeline) or service replicas. Each launch is a separate
    request.

    This class wraps the underlying task, the global skypilot config used to run
    a task, and the request options.

    Args:
        task: User specified task.
        skypilot_config: Global skypilot config to be used in this request,
              with `active_workspace` set to the workspace resolved for this
              request.
        request_options: Request options. It is None for jobs and services.
        at_client_side: Is the request intercepted by the policy at client-side?
        user: User who made the request.
              Only available on the server side.
              This value is None if at_client_side is True.
        client_api_version: The API version of the client making the request.
              Only available on the server side (None at client-side).
              Can be used to enforce minimum client versions.
        client_version: The package version string of the client (e.g., "1.0.0"
              or "1.0.0-dev0 (commit: abc1234)").
              Only available on the server side (None at client-side).
    """
    task: 'sky.Task'
    skypilot_config: 'sky.Config'
    request_name: request_names.AdminPolicyRequestName
    request_options: Optional['RequestOptions'] = None
    at_client_side: bool = False
    user: Optional['models.User'] = None
    client_api_version: Optional[int] = None
    client_version: Optional[str] = None

    def encode(self) -> str:
        return _UserRequestBody(
            task=yaml_utils.dump_yaml_str(self.task.to_yaml_config()),
            skypilot_config=yaml_utils.dump_yaml_str(dict(
                self.skypilot_config)),
            request_name=self.request_name.value,
            request_options=self.request_options,
            at_client_side=self.at_client_side,
            user=(yaml_utils.dump_yaml_str({
                **self.user.to_dict(),
                'groups': self.user.groups,
            }) if self.user is not None else ''),
            client_api_version=self.client_api_version,
            client_version=self.client_version,
        ).model_dump_json()

    @classmethod
    def decode(cls, body: str) -> 'UserRequest':
        user_request_body = _UserRequestBody.model_validate_json(body)
        user_dict = yaml_utils.read_yaml_str(
            user_request_body.user) if user_request_body.user != '' else None
        user = models.User(
            id=user_dict['id'],
            name=user_dict['name'],
            groups=user_dict.get('groups')) if user_dict is not None else None
        return cls(
            task=sky.Task.from_yaml_config(
                yaml_utils.read_yaml_all_str(user_request_body.task)[0]),
            skypilot_config=config_utils.Config.from_dict(
                yaml_utils.read_yaml_all_str(
                    user_request_body.skypilot_config)[0]),
            request_name=request_names.AdminPolicyRequestName(
                user_request_body.request_name),
            request_options=user_request_body.request_options,
            at_client_side=user_request_body.at_client_side,
            user=user,
            client_api_version=user_request_body.client_api_version,
            client_version=user_request_body.client_version,
        )


class _MutatedUserRequestBody(pydantic.BaseModel):
    """Auxiliary model to validate and serialize a user request."""
    task: str
    skypilot_config: str


@dataclasses.dataclass
class MutatedUserRequest:
    """Mutated user request."""

    task: 'sky.Task'
    skypilot_config: 'sky.Config'

    def encode(self) -> str:
        return _MutatedUserRequestBody(
            task=yaml_utils.dump_yaml_str(self.task.to_yaml_config()),
            skypilot_config=yaml_utils.dump_yaml_str(dict(
                self.skypilot_config),)).model_dump_json()

    @classmethod
    def decode(cls, mutated_user_request_body: str,
               original_request: UserRequest) -> 'MutatedUserRequest':
        mutated_user_request_body = _MutatedUserRequestBody.model_validate_json(
            mutated_user_request_body)
        task = sky.Task.from_yaml_config(
            yaml_utils.read_yaml_all_str(mutated_user_request_body.task)[0])
        # Some internal Task fields are not serialized. We need to manually
        # restore them from the original request.
        task.managed_job_dag = original_request.task.managed_job_dag
        task.service_name = original_request.task.service_name
        return cls(task=task,
                   skypilot_config=config_utils.Config.from_dict(
                       yaml_utils.read_yaml_all_str(
                           mutated_user_request_body.skypilot_config)[0],))


class PolicyInterface:
    """Interface for admin-defined policy for user requests."""

    @abc.abstractmethod
    def apply(self, user_request: UserRequest) -> MutatedUserRequest:
        """Apply the admin policy to the user request."""

    def __str__(self):
        return f'{self.__class__.__name__}'


# pylint: disable=line-too-long
class AdminPolicy(PolicyInterface):
    """Abstract interface of an admin-defined policy for all user requests.

    Admins can implement a subclass of AdminPolicy with the following signature:

        import sky

        class SkyPilotPolicyV1(sky.AdminPolicy):
            def validate_and_mutate(user_request: UserRequest) -> MutatedUserRequest:
                ...
                return MutatedUserRequest(task=..., skypilot_config=...)

    The policy can mutate both task and skypilot_config. Admins then distribute
    a simple module that contains this implementation, installable in a way
    that it can be imported by users from the same Python environment where
    SkyPilot is running.

    At server side, setting `active_workspace` in skypilot_config routes the
    request to that workspace, if the user can write to it (read, for
    optimize): a policy can route a request but cannot grant access. Requests
    on an existing cluster, updates of an existing service or pool, and jobs
    attached to a job group, move only to the workspace of what they act on;
    launches issued by controllers never move.

    Users can register a subclass of AdminPolicy in the SkyPilot config file
    under the key 'admin_policy', e.g.

        admin_policy: my_package.SkyPilotPolicyV1
    """

    @classmethod
    @abc.abstractmethod
    def validate_and_mutate(cls,
                            user_request: UserRequest) -> MutatedUserRequest:
        """Validates and mutates the user request and returns mutated request.

        Args:
            user_request: The user request to validate and mutate.
                UserRequest contains (sky.Task, sky.Config)

        Returns:
            MutatedUserRequest: The mutated user request.

        Raises:
            Exception to throw if the user request failed the validation.
        """
        raise NotImplementedError(
            'Your policy must implement validate_and_mutate')

    def apply(self, user_request: UserRequest) -> MutatedUserRequest:
        return self.validate_and_mutate(user_request)


class PolicyTemplate(PolicyInterface):
    """Admin policy template that can be instantiated to create a policy."""

    @abc.abstractmethod
    def validate_and_mutate(self,
                            user_request: UserRequest) -> MutatedUserRequest:
        """Validates and mutates the user request and returns mutated request.

        Args:
            user_request: The user request to validate and mutate.
                UserRequest contains (sky.Task, sky.Config)

        Returns:
            MutatedUserRequest: The mutated user request.

        Raises:
            Exception to throw if the user request failed the validation.
        """
        raise NotImplementedError(
            'Your policy must implement validate_and_mutate')

    def apply(self, user_request: UserRequest) -> MutatedUserRequest:
        return self.validate_and_mutate(user_request)


class RestfulAdminPolicy(PolicyTemplate):
    """Admin policy that calls a RESTful API for validation."""

    def __init__(self, policy_url: str):
        super().__init__()
        self.policy_url = policy_url

    def validate_and_mutate(self,
                            user_request: UserRequest) -> MutatedUserRequest:
        try:
            response = requests.post(
                self.policy_url,
                json=user_request.encode(),
                headers={'Content-Type': 'application/json'},
                # TODO(aylei): make this configurable
                timeout=30)
            if response.status_code == 400:
                raise exceptions.UserRequestRejectedByPolicy(
                    f'{colorama.Fore.RED}User request is rejected by admin '
                    f'policy {self.policy_url}{colorama.Fore.RESET}: '
                    f'{response.text}')
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            with ux_utils.print_exception_no_traceback():
                raise exceptions.RestfulPolicyError(
                    f'Failed to call admin policy URL '
                    f'{self.policy_url}: {e}') from None

        try:
            mutated_user_request = MutatedUserRequest.decode(
                response.json(), user_request)
        except Exception as e:  # pylint: disable=broad-except
            with ux_utils.print_exception_no_traceback():
                raise exceptions.RestfulPolicyError(
                    f'Failed to decode response from admin policy URL '
                    f'{self.policy_url}: {common_utils.format_exception(e, use_bracket=True)}'
                ) from None
        return mutated_user_request

    def __repr__(self):
        return f'RestfulAdminPolicy(policy_url={self.policy_url})'
