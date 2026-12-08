"""Load plugins for the SkyPilot API server."""
import abc
import dataclasses
import enum
import importlib
import os
import re
import typing
from typing import Any, ClassVar, Dict, FrozenSet, List, Optional, Tuple, Union

from fastapi import FastAPI

from sky import sky_logging
from sky.skylet import constants as skylet_constants
from sky.utils import common_utils
from sky.utils import config_utils
from sky.utils import yaml_utils

if typing.TYPE_CHECKING:
    from sky.server.auth import impersonation as impersonation_mod
    from sky.server.blob import blob_storage as blob_storage_mod
    from sky.server.requests import log_provider as log_provider_mod
    from sky.server.requests import storage as storage_mod
    from sky.server.requests.queues import base as queue_base_mod

logger = sky_logging.init_logger(__name__)

# Default paths for plugins configuration
_DEFAULT_PLUGINS_CONFIG_PATH = '~/.sky/plugins.yaml'
# Default path for remote plugins configuration
_DEFAULT_REMOTE_PLUGINS_CONFIG_PATH = '~/.sky/remote_plugins.yaml'
# Remote path for plugins config on the cluster
REMOTE_PLUGINS_CONFIG_PATH = '~/.sky/plugins.yaml'

_PLUGINS_CONFIG_ENV_VAR = (
    f'{skylet_constants.SKYPILOT_SERVER_ENV_VAR_PREFIX}PLUGINS_CONFIG')
_REMOTE_PLUGINS_CONFIG_ENV_VAR = (
    f'{skylet_constants.SKYPILOT_SERVER_ENV_VAR_PREFIX}REMOTE_PLUGINS_CONFIG')


class PluginContext(enum.Enum):
    """The process context in which plugins are being loaded.

    Used by plugins to declare via ``BasePlugin.load_contexts`` which process
    types they want to be installed in. Plugins that don't override
    ``load_contexts`` load in every context (backward compatible).
    """
    # The API server's main process (the entrypoint that runs bootstrap:
    # DB init, request reset, RBAC pre-load, then uvicorn.run). No FastAPI
    # ``app`` is exposed here. Use this for plugins that need to register
    # backends BEFORE main-process bootstrap consumes them.
    MAIN = 'main'
    # A uvicorn worker process (or the main process when uvicorn runs
    # in-process with ``--deploy=false`` / single worker, on the second
    # plugin load). Has the FastAPI ``app`` available; use this for
    # registering routes / middleware.
    UVICORN = 'uvicorn'
    # A request executor worker subprocess that runs sky API request bodies.
    EXECUTOR = 'executor'
    # A jobs/serve controller process, including the codegen prefix that runs
    # on the remote managed-jobs controller cluster.
    CONTROLLER = 'controller'


# All known contexts. Used as the default for ``BasePlugin.load_contexts`` so
# that plugins which don't opt in stay loaded in every context.
ALL_PLUGIN_CONTEXTS: FrozenSet[PluginContext] = frozenset(PluginContext)


class ManagedSecretsProvider(abc.ABC):
    """Abstract provider for resolving managed secret references."""

    @abc.abstractmethod
    async def resolve(
        self,
        secret_refs: list,
        user_hash: str,
        workspace: str,
    ) -> 'ResolvedSecrets':
        """Resolve secret references to env vars, secrets and file mounts.

        Args:
            secret_refs: List of ManagedSecretRef from the task YAML.
            user_hash: The user hash for scoping.
            workspace: The workspace name for scoping.

        Returns:
            ResolvedSecrets with env_vars, secrets and file_mounts populated.
        """
        raise NotImplementedError

    async def resolve_image_login(
        self,
        images: List[str],
        user_hash: str,
        workspace: str,
    ) -> 'ResolvedSecrets':
        """Resolve a registry login for a task's container images.

        Called for a task that runs in a container image and brings no
        docker login of its own, so that a provider holding registry
        credentials can supply the one for the image's registry. Optional:
        by default no login is supplied.

        Args:
            images: The distinct container images the task may run in, as
                written in ``image_id`` without the ``docker:`` prefix. More
                than one when the task lists several candidate resources.
            user_hash: The user hash for scoping.
            workspace: The workspace name for scoping.

        Returns:
            ResolvedSecrets whose ``secrets`` hold the docker login variables
            (SKYPILOT_DOCKER_USERNAME, SKYPILOT_DOCKER_PASSWORD and
            SKYPILOT_DOCKER_SERVER), or an empty one to leave the task as is.
        """
        del images, user_hash, workspace  # Unused.
        return ResolvedSecrets()


@dataclasses.dataclass
class ResolvedFileMount:
    """A file mount resolved from a managed secret."""
    mount_path: str
    content: bytes


@dataclasses.dataclass
class ResolvedSecrets:
    """Result of resolving managed secret references."""
    env_vars: Dict[str, str] = dataclasses.field(default_factory=dict)
    file_mounts: List[ResolvedFileMount] = dataclasses.field(
        default_factory=list)
    # Like env_vars, but applied as task secrets: redacted wherever the task
    # is shown or stored. Last, so positional construction keeps its meaning.
    secrets: Dict[str, str] = dataclasses.field(default_factory=dict)


class ExtensionContext:
    """Context provided to plugins during installation.

    Attributes:
        app: The FastAPI application instance.

    RBAC rules are declared through ``BasePlugin.rbac_rules``, not here: the
    server collects them before any plugin is installed.
    """

    def __init__(
        self,
        # Default exists for backward compatibility.
        context: PluginContext = PluginContext.UVICORN,
        app: Optional[FastAPI] = None,
    ):
        self.context = context
        self.app = app
        self._managed_secrets_provider: Optional[ManagedSecretsProvider] = None

    def register_managed_secrets_provider(
        self,
        provider: ManagedSecretsProvider,
    ) -> None:
        """Register a provider for resolving managed secrets."""
        self._managed_secrets_provider = provider

    @property
    def managed_secrets_provider(self,) -> Optional[ManagedSecretsProvider]:
        return self._managed_secrets_provider

    def register_request_storage(
        self,
        backend: 'storage_mod.RequestBackend',
    ) -> None:
        """Register a custom request backend."""
        # pylint: disable=import-outside-toplevel
        from sky.server.requests import storage as rs
        rs.set_request_backend(backend)

    def register_queue_backend_factory(
        self,
        factory: 'queue_base_mod.QueueBackendFactory',
    ) -> None:
        """Register a custom queue backend factory."""
        # pylint: disable=import-outside-toplevel
        from sky.server.requests.queues import base as qb
        qb.set_queue_backend_factory(factory)

    def register_blob_storage(
        self,
        backend: 'blob_storage_mod.BlobStorage',
    ) -> None:
        """Register a custom blob storage backend."""
        # pylint: disable=import-outside-toplevel
        from sky.server.blob import blob_storage as bs
        bs.set_blob_storage(backend)

    def register_log_provider(
        self,
        log_provider: 'log_provider_mod.LogProvider',
    ) -> None:
        """Register a custom log provider."""
        # pylint: disable=import-outside-toplevel
        from sky.server.requests import log_provider as lp
        lp.set_log_provider(log_provider)

    def register_impersonation_policy(
        self,
        policy: 'impersonation_mod.ImpersonationPolicy',
    ) -> None:
        """Register who may act as whom through the impersonation header.

        Replaces the default policy (admin service accounts, when
        `rbac.allow_impersonation` is on). The policy is called on a worker
        thread with the authenticated caller and the resolved target user, and
        returns None to allow or the reason for refusing. The server still
        refuses callers that are not service accounts, service accounts and
        built-in users as targets, targets whose role outranks the caller's,
        endpoints the caller's own role denies, and changes to users or
        service account tokens. A plugin endpoint that issues a session or
        token for the authenticated user must refuse when
        `request.state.impersonator` is set.
        """
        # pylint: disable=import-outside-toplevel
        from sky.server.auth import impersonation
        impersonation.set_policy(policy)


@dataclasses.dataclass
class RBACRule:
    """RBAC rule for a plugin endpoint.

    Attributes:
        path: The path pattern to match (supports wildcards with keyMatch2).
              Example: '/plugins/api/credentials/*'
        method: The HTTP method to restrict. Example: 'POST', 'DELETE'
        description: Optional description of what this rule protects.
        permission: Optional permission, or list of permissions, that lets
            a user through this rule (`user`-role blocklist rules only). The
            request passes when the registered permission authorizer
            (`sky.users.permission.register_permission_authorizer`) says the
            caller holds every permission named by every blocklist rule
            matching it; a list means all of them are required. Only honored
            on plain plugin paths: under `/plugins/`, the first two segments
            after it literal, and only letters, digits, `_`, `-`, `:param`
            and `*`.
        workspace_independent: Whether the route acts on infrastructure
            rather than inside a workspace (cordoning a node, changing a
            queue's quota), on a rule that names a `permission`. A request
            from an admin, or from a user the authorizer lets through, is then
            not checked against the caller's active workspace; it runs in the
            workspace passed as `active_workspace` when it is scheduled, or the
            default. A route is workspace-independent only if every user-role
            blocklist rule matching it sets this. Leave it unset for a route
            that acts inside a workspace: the workspace check then applies to
            holders and admins as before.

            On a `viewer_allowlist` entry that names a `permission`, it marks
            a read that holders of that permission need for the work it
            delegates (the views behind it): a user the authorizer confirms
            holds any one of the named permissions reads the route without the
            workspace check. Admins, other users and viewers keep the check.
            The same path rules as for `permission` apply.
    """
    path: str
    method: str
    description: Optional[str] = None
    permission: Optional[Union[str, List[str]]] = None
    workspace_independent: bool = False


class BasePlugin(abc.ABC):
    """Base class for all SkyPilot server plugins."""

    # Process contexts in which this plugin should be loaded. Defaults to all
    # known contexts so existing plugins keep loading everywhere.
    load_contexts: ClassVar[FrozenSet[PluginContext]] = ALL_PLUGIN_CONTEXTS

    @classmethod
    def should_load(cls, context: PluginContext) -> bool:
        """Return whether this plugin should be loaded in the given context."""
        return context in cls.load_contexts

    @property
    def name(self) -> Optional[str]:
        """Plugin name for display purposes."""
        return None

    @property
    def js_extension_path(self) -> Optional[str]:
        """Optional API route to the JavaScript extension to load."""
        return None

    @property
    def requires_early_init(self) -> bool:
        """Whether this plugin needs to initialize before dashboard API calls.

        Set to True if the plugin needs to intercept fetch requests or
        otherwise must be ready before the dashboard makes API calls.
        The dashboard will wait for window.__skyPluginsReady before
        proceeding with API calls when this is True.
        """
        return False

    @property
    def version(self) -> Optional[str]:
        """Plugin version."""
        return None

    @property
    def commit(self) -> Optional[str]:
        """Plugin git commit hash."""
        return None

    @property
    def hidden_from_display(self) -> bool:
        """Whether this plugin should be hidden from version display.

        Set to True to exclude this plugin from appearing in the version
        information tooltip. Defaults to False.
        """
        return False

    @property
    def rbac_rules(self) -> List[Tuple[str, 'RBACRule']]:
        """RBAC rules for this plugin.

        Override this property to declare RBAC rules that should be
        enforced for plugin endpoints. Rules are collected during
        server initialization before plugins are fully installed.

        Returns:
            List of (role, RBACRule) tuples. Rules added to 'user' role
            block regular users but allow admins.

        Example:
            @property
            def rbac_rules(self):
                return [
                    ('user', RBACRule(path='/plugins/api/foo/*',
                      method='POST')),
                    ('user', RBACRule(path='/plugins/api/foo/*',
                      method='DELETE')),
                ]
        """
        return []

    @property
    def viewer_allowlist(self) -> List['RBACRule']:
        """Endpoints this plugin exposes to viewer-role users.

        Override this property to opt the plugin's read endpoints in to
        the strictly-read-only `viewer` role.  Endpoints NOT declared
        here are denied for viewers by default.

        IMPORTANT -- dual contract: this list also classifies an endpoint as
        read-only for *workspace access* (see
        `sky.server.requests.workspace_access` /
        `rbac.get_read_only_endpoints`). An endpoint declared here therefore
        (a) becomes callable by the viewer role AND (b) needs only *read* on
        the caller's active workspace, which lets a non-member of a read-only
        workspace call it. Only declare endpoints that genuinely read; never
        list one that creates or mutates a workspace-scoped resource, or a
        non-member could reach it. Endpoints omitted here default to requiring
        active-workspace *write* (the fail-safe direction), so a plugin's
        mutating endpoints need no extra declaration to be gated.

        Path patterns use the same Casbin `keyMatch2` syntax as
        `rbac_rules` (e.g. `/plugins/api/foo/*`, `/plugins/api/foo/:id`).

        Returns:
            List of `RBACRule` instances (the same dataclass used by
            `rbac_rules`).  The `description` field is optional; the
            rule is interpreted as "allow viewers to call this
            (path, method)".

        Example:
            @property
            def viewer_allowlist(self):
                return [
                    RBACRule(path='/plugins/api/foo/list',
                             method='GET'),
                    RBACRule(path='/plugins/api/foo/status',
                             method='POST'),
                ]
        """
        return []

    @abc.abstractmethod
    def install(self, extension_context: ExtensionContext):
        """Hook called by API server to let the plugin install itself."""
        raise NotImplementedError

    def install_late(self, extension_context: ExtensionContext):
        """Second install pass, run after every plugin's `install`.

        For middleware that must sit *inside* the middleware other plugins
        register — anything that reads state an earlier middleware populates,
        `request.state.auth_user` above all.

        Middleware order is install order: `add_middleware_last` appends to
        `app.user_middleware`, and the stack is built by wrapping that list in
        reverse, so an entry appended earlier ends up further out. A plugin
        registering an authorization middleware in `install` therefore runs
        outside the authentication middleware of any plugin that happens to be
        listed after it in the server config, sees no identity, and — since
        "no identity" conventionally means "local caller, allow" — fails open.
        Registering it here instead makes it innermost regardless of the
        configured plugin order.

        Only for that ordering need. Everything else belongs in `install`.

        A middleware that sets `request.state.auth_user` must first ensure the
        user's row in the users table and its role: requests from an
        authenticated user run without upserting either.

        Raising here aborts the load, exactly as raising from `install` does:
        plugins are infrastructure, and a half-installed one is not something
        to serve requests with. "Second pass" does not mean optional.
        """
        del extension_context  # Unused by the default no-op.

    def shutdown(self):
        """Hook called by API server to let the plugin shutdown."""
        pass


def _config_schema():
    """Schema for plugins.yaml (API server plugins only)."""
    plugin_schema = {
        'type': 'object',
        'required': ['class'],
        'additionalProperties': False,
        'properties': {
            'class': {
                'type': 'string',
            },
            'parameters': {
                'type': 'object',
                'required': [],
                'additionalProperties': True,
            },
        },
    }
    return {
        'type': 'object',
        'required': [],
        'additionalProperties': False,
        'properties': {
            'controller_wheel_path': {
                # Path to a directory containing prebuilt
                # plugin wheel files (.whl).
                # All .whl files in this directory will be uploaded
                # to controllers.
                # The wheels will be uploaded to remote clusters and installed.
                'type': 'string',
            },
            'plugins': {
                'type': 'array',
                'items': plugin_schema,
                'default': [],
            },
        },
    }


def _remote_config_schema():
    """Schema for remote_plugins.yaml (plugins for remote controllers)."""
    plugin_schema = {
        'type': 'object',
        'required': ['class'],
        'additionalProperties': False,
        'properties': {
            'class': {
                'type': 'string',
            },
            'parameters': {
                'type': 'object',
                'required': [],
                'additionalProperties': True,
            },
        },
    }
    return {
        'type': 'object',
        'required': [],
        'additionalProperties': False,
        'properties': {
            'plugins': {
                'type': 'array',
                'items': plugin_schema,
                'default': [],
            },
        },
    }


def _load_plugin_config() -> Optional[config_utils.Config]:
    """Load plugin config."""
    config_path = os.getenv(_PLUGINS_CONFIG_ENV_VAR,
                            _DEFAULT_PLUGINS_CONFIG_PATH)
    config_path = os.path.expanduser(config_path)
    if not os.path.exists(config_path):
        return None
    config = yaml_utils.read_yaml(config_path) or {}
    common_utils.validate_schema(config,
                                 _config_schema(),
                                 err_msg_prefix='Invalid plugins config: ')
    return config_utils.Config.from_dict(config)


def _load_remote_plugin_config() -> Optional[config_utils.Config]:
    """Load remote plugin config from remote_plugins.yaml."""
    config_path = os.getenv(_REMOTE_PLUGINS_CONFIG_ENV_VAR,
                            _DEFAULT_REMOTE_PLUGINS_CONFIG_PATH)
    config_path = os.path.expanduser(config_path)
    if not os.path.exists(config_path):
        return None
    config = yaml_utils.read_yaml(config_path) or {}
    common_utils.validate_schema(
        config,
        _remote_config_schema(),
        err_msg_prefix='Invalid remote plugins config: ')
    return config_utils.Config.from_dict(config)


def get_remote_plugin_packages() -> List[Dict[str, Any]]:
    """Get the list of remote plugin packages with their configurations.

    Returns:
        A list of dictionaries containing plugin configurations from
        remote_plugins.yaml, each with at least 'class' and
        optionally 'parameters'.
    """
    config = _load_remote_plugin_config()
    if not config:
        return []

    plugin_configs = config.get('plugins', [])
    return [dict(p) for p in plugin_configs]


def get_remote_controller_wheel_path() -> Optional[str]:
    """Get the controller wheel path from the plugin config.

    Returns:
        The controller_wheel_path if specified in plugins.yaml,
        None otherwise.
    """
    config = _load_plugin_config()
    if not config:
        return None
    return config.get('controller_wheel_path')


def get_remote_plugins_config_path() -> Optional[str]:
    """Get the path to the remote plugins config file.

    Returns:
        The expanded path to remote_plugins.yaml if it exists,
        None otherwise.
    """
    config_path = os.getenv(_REMOTE_PLUGINS_CONFIG_ENV_VAR,
                            _DEFAULT_REMOTE_PLUGINS_CONFIG_PATH)
    config_path = os.path.expanduser(config_path)
    if not os.path.exists(config_path):
        return None
    return config_path


_PLUGINS: Dict[str, BasePlugin] = {}
_EXTENSION_CONTEXT: Optional[ExtensionContext] = None

# Whether plugins have finished loading. On the server, schema validation
# should only enforce additionalProperties: False after plugins have had
# a chance to register their extra properties. Before that, we allow
# additional properties so that plugin-provided fields are not rejected.
_plugins_loaded: bool = False


def plugins_loaded() -> bool:
    """Return whether plugins have finished loading."""
    return _plugins_loaded


def load_plugins(extension_context: ExtensionContext):
    """Load and initialize plugins from the config."""
    global _EXTENSION_CONTEXT, _plugins_loaded
    _EXTENSION_CONTEXT = extension_context

    config = _load_plugin_config()
    if not config:
        _plugins_loaded = True
        return

    installed_now: List[Tuple[str, BasePlugin]] = []
    for plugin_config in config.get('plugins', []):
        class_path = plugin_config['class']
        logger.debug(f'Loading plugins: {class_path}')
        module_path, class_name = class_path.rsplit('.', 1)
        try:
            module = importlib.import_module(module_path)
        except ImportError as e:
            raise ImportError(
                f'Failed to import plugin module: {module_path}. '
                'Please check if the module is installed in your Python '
                'environment.') from e
        try:
            plugin_cls = getattr(module, class_name)
        except AttributeError as e:
            raise AttributeError(
                f'Could not find plugin {class_name} class in module '
                f'{module_path}. ') from e
        if not issubclass(plugin_cls, BasePlugin):
            raise TypeError(
                f'Plugin {class_path} must inherit from BasePlugin.')
        if not plugin_cls.should_load(extension_context.context):
            logger.debug(f'Skipping plugin {class_path}: not enabled for '
                         f'context {extension_context.context.value}')
            continue
        parameters = plugin_config.get('parameters') or {}
        plugin = plugin_cls(**parameters)
        plugin.install(extension_context)
        _PLUGINS[class_path] = plugin
        installed_now.append((class_path, plugin))

    # Second pass, after every plugin has installed: see
    # `BasePlugin.install_late`. A plugin whose middleware must be innermost
    # (because it reads what another plugin's middleware sets) cannot get
    # there from `install`, where its position depends on where it happens to
    # sit in the configured plugin list.
    #
    # Over what this call installed, not over `_PLUGINS`: that dict is
    # module-global and never cleared, so in a process that loads plugins more
    # than once (MAIN, then UVICORN in-process) it still holds instances from
    # the earlier load — including ones whose `load_contexts` excludes the
    # context we are in now. Those must not get a late install here.
    for class_path, plugin in installed_now:
        try:
            plugin.install_late(extension_context)
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f'Plugin {class_path} failed its late install pass: '
                         f'{common_utils.format_exception(e)}')
            raise

    _plugins_loaded = True


def get_plugins() -> List[BasePlugin]:
    """Return shallow copies of the registered plugins."""
    return list(_PLUGINS.values())


_PLUGIN_RBAC_RULES: Dict[str, List[Dict[str, str]]] = {}
# User-role blocklist rules with the permissions each names (or None). See
# `get_plugin_user_rules`.
_PLUGIN_USER_RULES: List[Dict[str, Any]] = []
# True once a load has read the rules of every configured plugin. Until then
# the collected rules may be missing some.
_PLUGIN_RBAC_RULES_COMPLETE = False


def load_plugin_rbac_rules() -> Dict[str, List[Dict[str, str]]]:
    """Load RBAC rules from plugins without calling install().

    This is called in the main process before permission service
    initialization to collect plugin RBAC rules. It instantiates
    plugins and reads their rbac_rules property without calling
    install(), avoiding side effects.

    Returns:
        Dictionary mapping role names to lists of blocklist rules.
    """
    global _PLUGIN_RBAC_RULES, _PLUGIN_USER_RULES, _PLUGIN_RBAC_RULES_COMPLETE

    config = _load_plugin_config()
    if not config:
        _PLUGIN_USER_RULES = []
        _PLUGIN_RBAC_RULES_COMPLETE = True
        return {}

    rules_by_role: Dict[str, List[Dict[str, str]]] = {}
    user_rules: List[Dict[str, Any]] = []
    complete = True

    for plugin_config in config.get('plugins', []):
        class_path = plugin_config['class']
        module_path, class_name = class_path.rsplit('.', 1)
        try:
            module = importlib.import_module(module_path)
            plugin_cls = getattr(module, class_name)
            if not issubclass(plugin_cls, BasePlugin):
                continue
            # RBAC is an API-server concern; skip plugins that don't load
            # in either API-server context, even if they declare rbac_rules.
            if not (plugin_cls.should_load(PluginContext.MAIN) or
                    plugin_cls.should_load(PluginContext.UVICORN)):
                continue
            parameters = plugin_config.get('parameters') or {}
            plugin = plugin_cls(**parameters)

            # Collect rules from the rbac_rules property
            for role, rule in plugin.rbac_rules:
                rules_by_role.setdefault(role, []).append({
                    'path': rule.path,
                    'method': rule.method,
                })
                rule_permission = _rule_permission(class_path, role, rule)
                if role == 'user':
                    user_rules.append({
                        'path': rule.path,
                        'method': rule.method,
                        'permission': rule_permission,
                        'workspace_independent': _rule_workspace_independent(
                            class_path, rule, rule_permission),
                    })
                logger.debug(f'Collected RBAC rule from {class_path}: '
                             f'{role} {rule.method} {rule.path}')
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Failed to load RBAC rules from {class_path}: {e}')
            complete = False

    _PLUGIN_RBAC_RULES = rules_by_role
    _PLUGIN_USER_RULES = user_rules
    _PLUGIN_RBAC_RULES_COMPLETE = complete
    return rules_by_role


# Paths a permission may open. Casbin `keyMatch2` turns a pattern into a regex
# without escaping it, so only plain path characters are accepted (`|`, `(` or
# `.` would match routes outside the plugin). The first two segments after
# `/plugins/` are literal, so one rule cannot open every plugin's routes.
_PERMISSION_RULE_PATH = re.compile(
    r'/plugins/[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+(/[A-Za-z0-9_:*-]*)*)?')


def _permission_names(rule_permission: Any) -> Optional[List[str]]:
    """The names in a rule's `permission`, sorted and without repeats, or
    None unless it is a non-empty string or a non-empty list or tuple of
    non-empty strings."""
    if isinstance(rule_permission, str):
        return [rule_permission] if rule_permission else None
    if not isinstance(rule_permission, (list, tuple)) or not rule_permission:
        return None
    if not all(isinstance(n, str) and n for n in rule_permission):
        return None
    return sorted(set(rule_permission))


def _rule_permission(class_path: str, role: str,
                     rule: RBACRule) -> Optional[List[str]]:
    """The permissions the rule names, all required, or None if it names
    none or misuses them.

    A misused permission is ignored with a warning, so the rule still blocks.
    """
    rule_permission = getattr(rule, 'permission', None)
    if rule_permission is None:
        return None
    names = _permission_names(rule_permission)
    if (role != 'user' or names is None or not isinstance(rule.path, str) or
            not _PERMISSION_RULE_PATH.fullmatch(rule.path)):
        logger.warning(f'Ignoring permission {rule_permission!r} on RBAC rule '
                       f'{role} {rule.method} {rule.path} from {class_path}: '
                       'only user-role rules on plain plugin paths '
                       '(/plugins/<name>/...) may name a permission, and it '
                       'must be a non-empty string or a non-empty list of '
                       'them.')
        return None
    return names


def _rule_workspace_independent(class_path: str, rule: RBACRule,
                                rule_permission: Optional[List[str]]) -> bool:
    """Whether the rule marks its route workspace-independent. Only a rule
    whose permission is honored can; otherwise it is ignored with a warning.
    """
    if getattr(rule, 'workspace_independent', False) is not True:
        return False
    if rule_permission is None:
        logger.warning(f'Ignoring workspace_independent on RBAC rule '
                       f'{rule.method} {rule.path} from {class_path}: only a '
                       'rule that names a permission can set it.')
        return False
    return True


def _independent_read_permissions(class_path: str,
                                  rule: RBACRule) -> Optional[List[str]]:
    """For a viewer-allowlist entry: the permissions whose holders (any one of
    them) read the route without the workspace check, or None.

    Honored only on an entry that names a permission, sets
    `workspace_independent` and is on a plain plugin path; otherwise the
    fields are ignored with a warning and the entry stays a plain read.
    """
    rule_permission = getattr(rule, 'permission', None)
    independent = getattr(rule, 'workspace_independent', False) is True
    if rule_permission is None and not independent:
        return None
    names = (_permission_names(rule_permission)
             if rule_permission is not None else None)
    if (not independent or names is None or not isinstance(rule.path, str) or
            not _PERMISSION_RULE_PATH.fullmatch(rule.path)):
        logger.warning(f'Ignoring permission {rule_permission!r} and '
                       f'workspace_independent on viewer allowlist entry '
                       f'{rule.method} {rule.path} from {class_path}: an '
                       'entry needs both, on a plain plugin path '
                       '(/plugins/<name>/...).')
        return None
    return names


def get_plugin_user_rules() -> List[Dict[str, Any]]:
    """User-role blocklist rules from plugins, each with its permission.

    Collected by `load_plugin_rbac_rules`. Each record is
    `{path, method, permission, workspace_independent}`, where `permission`
    is the sorted list of permissions the rule requires (all of them), or
    None for a rule that names none, and `workspace_independent` is True
    only for a rule that names a permission and sets it.
    """
    return _PLUGIN_USER_RULES


def plugin_rbac_rules_complete() -> bool:
    """Whether the last load read the rules of every configured plugin."""
    return _PLUGIN_RBAC_RULES_COMPLETE


def get_plugin_rbac_rules() -> Dict[str, List[Dict[str, str]]]:
    """Collect RBAC rules from all loaded plugins.

    Returns rules collected by load_plugin_rbac_rules() which runs in the
    main process before permission service initialization.

    Returns:
        Dictionary mapping role names to lists of blocklist rules.
        Example:
        {
            'user': [
                {'path': '/plugins/api/credentials/*', 'method': 'POST'},
                {'path': '/plugins/api/credentials/*', 'method': 'DELETE'}
            ]
        }
    """
    return _PLUGIN_RBAC_RULES


_PLUGIN_VIEWER_ALLOWLIST: List[Dict[str, Any]] = []


def load_plugin_viewer_allowlist() -> List[Dict[str, Any]]:
    """Load viewer-allowlist entries from plugins without calling install().

    Mirrors `load_plugin_rbac_rules`: instantiates each configured
    plugin in API-server-loading contexts and reads its
    `viewer_allowlist` property.  Side-effect-free.

    Plugins that don't override `viewer_allowlist` inherit the
    BasePlugin default (empty list), so default behaviour for any
    plugin endpoint is "denied for viewer".

    Returns:
        Flat list of `{path, method}` records to add to the viewer
        allowlist. An entry that marks a read for permission holders
        (`RBACRule.workspace_independent`) also carries `read_permissions`.
    """
    global _PLUGIN_VIEWER_ALLOWLIST

    config = _load_plugin_config()
    if not config:
        return []

    allowlist: List[Dict[str, Any]] = []

    for plugin_config in config.get('plugins', []):
        class_path = plugin_config['class']
        module_path, class_name = class_path.rsplit('.', 1)
        try:
            module = importlib.import_module(module_path)
            plugin_cls = getattr(module, class_name)
            if not issubclass(plugin_cls, BasePlugin):
                continue
            # RBAC is an API-server concern; skip plugins that don't load
            # in either API-server context, even if they declare viewer
            # rules.
            if not (plugin_cls.should_load(PluginContext.MAIN) or
                    plugin_cls.should_load(PluginContext.UVICORN)):
                continue
            parameters = plugin_config.get('parameters') or {}
            plugin = plugin_cls(**parameters)

            for rule in plugin.viewer_allowlist:
                entry: Dict[str, Any] = {
                    'path': rule.path,
                    'method': rule.method,
                }
                read_permissions = _independent_read_permissions(
                    class_path, rule)
                if read_permissions is not None:
                    entry['read_permissions'] = read_permissions
                allowlist.append(entry)
                logger.debug(f'Collected viewer allowlist entry from '
                             f'{class_path}: {rule.method} {rule.path}')
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Failed to load viewer allowlist from '
                           f'{class_path}: {e}')

    _PLUGIN_VIEWER_ALLOWLIST = allowlist
    return allowlist


def get_plugin_viewer_allowlist() -> List[Dict[str, Any]]:
    """Return the cached viewer-allowlist entries collected from plugins."""
    return _PLUGIN_VIEWER_ALLOWLIST


def get_extension_context() -> Optional[ExtensionContext]:
    """Return the extension context created during plugin loading."""
    return _EXTENSION_CONTEXT
