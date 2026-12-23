"""Permission service for SkyPilot API Server."""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import logging
import os
import queue
import shutil
import tempfile
import threading
import time
import typing
from typing import (Any, Callable, ContextManager, Dict, FrozenSet, Generator,
                    Iterable, List, NamedTuple, Optional, Set, Tuple)

from sky.adaptors import common as adaptors_common
from sky.utils.db import sqlalchemy_deps

_SA_MSG = sqlalchemy_deps.SQLALCHEMY_INSTALL_MSG
if typing.TYPE_CHECKING:
    import casbin
    import casbin.util as casbin_util
    import sqlalchemy
    import sqlalchemy_adapter
else:
    casbin = adaptors_common.LazyImport('casbin', import_error_message=_SA_MSG)
    sqlalchemy = adaptors_common.LazyImport('sqlalchemy',
                                            import_error_message=_SA_MSG)
    casbin_util = adaptors_common.LazyImport('casbin.util',
                                             import_error_message=_SA_MSG)
    sqlalchemy_adapter = adaptors_common.LazyImport(
        'sqlalchemy_adapter', import_error_message=_SA_MSG)

# pylint: disable=wrong-import-position,ungrouped-imports
from sky import exceptions
from sky import global_user_state
from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.server import plugin_hooks
from sky.skylet import constants
from sky.users import rbac
from sky.utils import common
from sky.utils import common_utils
from sky.utils import locks
from sky.utils.db import db_utils
from sky.utils.db import kv_cache
from sky.workspaces import constants as workspace_constants
from sky.workspaces import utils as workspaces_utils

logging.getLogger('casbin.policy').setLevel(sky_logging.ERROR)
logging.getLogger('casbin.role').setLevel(sky_logging.ERROR)
logging.getLogger('casbin.model').setLevel(sky_logging.ERROR)
logging.getLogger('casbin.rbac').setLevel(sky_logging.ERROR)
logger = sky_logging.init_logger(__name__)

# Distributed lock id guarding casbin policy writes.
POLICY_UPDATE_LOCK_ID = 'casbin-policy-update'
POLICY_UPDATE_LOCK_TIMEOUT_SECONDS = 20
# Retry the (short-held) policy lock every 100ms instead of the Postgres lock's
# 1s default, so a contended waiter on the hot path (login seeds a role, each
# reconcile calls update_role / workspace policy writes) doesn't sleep up to ~1s
# after the holder releases. See sky/utils/locks.py PostgresLock.acquire.
POLICY_UPDATE_LOCK_POLL_INTERVAL_SECONDS = 0.1

# Upper bound for `_read_only_endpoint_cache`. The key is the real request path,
# which can carry user-supplied dynamic segments (e.g. `/ssh_node_pools/{name}/
# down`, plugin `:id` routes), so the key space grows with traffic and the cache
# is otherwise only cleared on allowlist rebuild (boot / config reload). Reset
# the whole cache once it exceeds this, trading a rare cold miss (58 regexes)
# for a hard memory bound in a long-lived server process.
_READ_ONLY_ENDPOINT_CACHE_MAX = 4096

# How long a worker remembers "this principal has no role I recognize" before
# paying for another policy load. Bounds the cost of the permanent case (a
# genuinely role-less principal) without letting the transient one (a role
# assigned on another worker moments ago) stay wrong for long.
_NO_ROLE_PROBE_TTL_SECONDS = 30
# Upper bound on that memo, cleared wholesale on overflow like
# `_read_only_endpoint_cache`. Keys are authenticated user ids, so the space is
# bounded by real principals rather than by traffic.
_NO_ROLE_PROBE_CACHE_MAX = 4096
# How often a worker repeats the denial warning for the same principal. Long
# enough that a client retrying in a loop cannot flood the log, short enough
# that the operator sees the condition is ongoing.
_DENIED_LOG_TTL_SECONDS = 300

# Share of a worker's wall time it may spend reloading the policy for
# principals it does not recognize. The per-principal memo does not bound this
# (it expires, and one contended provisioning strands many principals at once),
# and each reload holds the enforcer's write lock. Expressed as a duty cycle so
# it self-tunes to policy size: after a reload takes D, the next waits
# D * (1/duty - 1).
_PROBE_DUTY_CYCLE = 0.1

# Cap on repairs queued but not yet run. The per-principal claim bounds the
# rate; this bounds a burst, so one bulk change that strands hundreds cannot
# grow an unbounded queue behind a single worker thread.
_REPAIR_MAX_IN_FLIGHT = 64

# How often the server's poller reads the policy version, and each worker reads
# what it published. One database read per server, not per worker: deploy mode
# runs a worker per CPU, and the policy changes a few times a day.
_POLICY_REFRESH_INTERVAL_SECONDS = 5
# A published version older than this means the poller is gone; workers then
# read the database themselves.
_POLLER_STALE_SECONDS = 30
# Bounds connecting and the query on the read. Not a wait in a pooler's queue
# or on a dead socket: the stale check above covers those.
_POLLER_DB_TIMEOUT_SECONDS = 5
# How often a worker rebuilds while the stored version cannot be trusted.
_UNVERSIONED_RELOAD_INTERVAL_SECONDS = 60
# Where the poller publishes, inherited by the workers it spawns.
_POLICY_VERSION_FILE_ENV = 'SKYPILOT_SERVER_RBAC_POLICY_VERSION_FILE'
# Published when the read worked but the version cannot be trusted (no row, or
# the trigger is disabled), and when the read failed.
_UNVERSIONED = 'unversioned'
_READ_ERROR = 'error'

# Materialized once: the role set is a static enum, and this is consulted on
# every request.
_SUPPORTED_ROLES = frozenset(rbac.get_supported_roles())


def _env_true(name: str) -> bool:
    return os.environ.get(name, 'false').lower() == 'true'


def _can_log_in_without_token(user: models.User) -> bool:
    """Whether `user` can still log in as a person, by proxy or password."""
    if user.user_type in (models.UserType.SSO.value,
                          models.UserType.LEGACY.value):
        return True
    # A row from before user types existed has no type; a password shows it
    # was a basic-auth user.
    if (user.user_type == models.UserType.BASIC.value or
            user.user_type is None and user.password is not None):
        # Off once the deployment moved to SSO, which leaves these unusable.
        # (Disabling only the middleware hands basic auth to a plugin.)
        return _env_true(constants.ENV_VAR_ENABLE_BASIC_AUTH)
    return False


def _is_service_account(user: models.User) -> bool:
    # An untyped `sa-` row alone proves nothing (a client without
    # authentication picks its own id); the caller also requires a token.
    return (user.user_type == models.UserType.SA.value or
            user.user_type is None and user.is_service_account())


def _service_accounts_with_live_tokens() -> Set[str]:
    if not _env_true(constants.ENV_VAR_ENABLE_SERVICE_ACCOUNTS):
        return set()
    now = int(time.time())
    return {
        token['service_account_user_id']
        for token in global_user_state.get_all_service_account_tokens()
        if token['expires_at'] is None or token['expires_at'] >= now
    }


def _take_ttl_permit(cache: Dict[str, float], key: str, ttl: float,
                     cap: int) -> bool:
    """Take `key`'s permit for the work behind it, if the last one has expired.

    One permit per key per `ttl`, consumed by taking it: a caller that asks
    twice for one request gets False the second time. The shape behind every
    per-principal rate limit here -- a probe's policy reload, a seed attempt, a
    denial log line.

    Over the cap it drops what has expired, and if that is not enough the oldest
    half of what remains -- so a live permit can be revoked early under
    sustained pressure. Deliberately not the whole cache: these entries all
    expire, so clearing them wholesale would let one eviction send every
    principal back through the work the limit exists to space out.
    """
    now = time.time()
    if now - cache.get(key, 0.0) < ttl:
        return False
    if len(cache) >= cap:
        # Snapshot with list() and remove with pop(): several auth-executor
        # threads reach this at once, and iterating a dict another thread is
        # writing raises, as does deleting a key it already removed. Losing
        # that race should change which entries go, not fail the request.
        for cached, at in list(cache.items()):
            if now - at >= ttl:
                cache.pop(cached, None)
        if len(cache) >= cap:
            # Everything is live and we are still over: drop the oldest half,
            # which costs those principals one extra pass, not all of them.
            oldest = sorted(list(cache.items()), key=lambda kv: kv[1])
            for cached, _ in oldest[:cap // 2]:
                cache.pop(cached, None)
    cache[key] = now
    return True


def _system_user_roles() -> Dict[str, str]:
    """The server's own identities and the role each of them has.

    Fixed, not a default: `sky.users.server` refuses to delete these users or
    change their role, so the policy can only agree or be wrong about them.
    """
    return {
        common.SERVER_ID: rbac.RoleName.ADMIN.value,
        constants.SKYPILOT_SYSTEM_USER_ID: rbac.RoleName.ADMIN.value,
        constants.SKYPILOT_SYSTEM_VIEWER_USER_ID: rbac.RoleName.VIEWER.value,
    }


def _recognized_roles(roles: List[str]) -> List[str]:
    """The subset of `roles` the policy system actually knows about.

    An unrecognized name is not a weaker role, it is no role: nothing in the
    blocklist mentions it, so `enforce` permits it everywhere. Databases
    predating the update-role validation can still hold one.
    """
    return [role for role in roles if role in _SUPPORTED_ROLES]


def _system_role(user_id: str) -> Optional[str]:
    """The role this identity has by definition, or None if it is not one.

    Checked before the policy, so the server can authorize its own calls
    whatever the policy holds -- and without a reload.
    """
    return _system_user_roles().get(user_id)


# TODO(hailong): Remove in the release after this one. Older servers cache
# workspace member checks under this prefix for an hour and rely on writers
# to clear them, so a rolling update or a rollback would otherwise serve them
# stale entries.
_LEGACY_MEMBER_CACHE_PREFIX = 'perm:ws:'


def _clear_legacy_member_cache() -> None:
    """Drops every member check an older server cached. After a commit: the
    write stands, so a failure only logs."""
    try:
        kv_cache.delete_cache_entries_by_prefix(_LEGACY_MEMBER_CACHE_PREFIX)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning('Failed to clear member checks cached by older '
                       f'servers: {common_utils.format_exception(e)}')


_enforcer_instance: Optional['PermissionService'] = None

_MODEL_PATH = os.path.join(os.path.dirname(__file__), 'model.conf')

# Triggers on casbin_rule that bump rbac_policy_version on every write
# (global_user_state migration 027).
_POLICY_VERSION_PG_TRIGGER = 'casbin_rule_bump_policy_version'
_POLICY_VERSION_SQLITE_TRIGGERS = (
    'casbin_rule_bump_policy_version_insert',
    'casbin_rule_bump_policy_version_update',
    'casbin_rule_bump_policy_version_delete',
)
# Health is read with the version: a disabled trigger is caught on next call.
# Plain SQL, wrapped in sqlalchemy.text() at use: SQLAlchemy is not installed
# on a client-only install, so nothing here may touch it at import.
_POLICY_VERSION_PG_SQL = (
    'SELECT v.version, t.tgenabled FROM rbac_policy_version v '
    'LEFT JOIN pg_trigger t ON t.tgrelid = to_regclass(\'casbin_rule\') '
    'AND t.tgname = :trigger WHERE v.id = 1')
_POLICY_VERSION_SQLITE_SQL = (
    'SELECT version FROM rbac_policy_version WHERE id = 1')

# Fields per rule: `g` is (user, role), `p` is (subject, object, action).
_RULE_WIDTH = {'g': 2, 'p': 3}
# Ids per IN list in a multi-user write. Bound the IN list so we stay under
# SQLite's SQLITE_MAX_VARIABLE_NUMBER (default 999 on sqlite < 3.32, 32766+ on
# newer builds) and avoid pathological IN-clause planning on PostgreSQL. 500
# is comfortably under both ceilings.
_IDS_PER_STATEMENT = 500


def _chunks(ids: List[str]) -> Iterable[List[str]]:
    for start in range(0, len(ids), _IDS_PER_STATEMENT):
        yield ids[start:start + _IDS_PER_STATEMENT]


class _PolicyRows:
    """Reads and writes policy rows on one connection, inside its transaction.

    Multi-row writes go to the adapter's table directly: the adapter commits
    every row on its own, and its batch calls either do the same or match the
    wrong rows.
    """

    def __init__(self, conn: sqlalchemy.engine.Connection,
                 table: sqlalchemy.Table):
        self.conn = conn
        self.c = table.c
        self._table = table

    def _fields(self, ptype: str) -> List[sqlalchemy.Column]:
        return [self.c[f'v{i}'] for i in range(_RULE_WIDTH[ptype])]

    def select(self, ptype: str,
               *where: sqlalchemy.ColumnElement) -> List[Tuple[str, ...]]:
        rows = self.conn.execute(
            sqlalchemy.select(*self._fields(ptype)).where(
                self.c.ptype == ptype, *where))
        return [tuple(row) for row in rows]

    def delete_where(self, ptype: str, *where: sqlalchemy.ColumnElement) -> int:
        return self.conn.execute(
            sqlalchemy.delete(self._table).where(self.c.ptype == ptype,
                                                 *where)).rowcount

    def delete(self, ptype: str, rules: Iterable[Tuple[str, ...]]) -> None:
        """Deletes every stored copy of each rule."""
        params = [{f'f{i}': v for i, v in enumerate(rule)} for rule in rules]
        if params:
            self.conn.execute(
                sqlalchemy.delete(self._table).where(
                    self.c.ptype == ptype,
                    *(field == sqlalchemy.bindparam(f'f{i}')
                      for i, field in enumerate(self._fields(ptype)))), params)

    def insert(self, ptype: str, rules: Iterable[Tuple[str, ...]]) -> None:
        rows = [{
            'ptype': ptype,
            **{f'v{i}': v for i, v in enumerate(rule)}
        } for rule in rules]
        if rows:
            self.conn.execute(sqlalchemy.insert(self._table), rows)


class _PolicyVersion:
    """The stored policy version an enforcer last loaded, and how to read it.

    Shared by every PermissionService over one enforcer.
    """

    def __init__(self, enforcer: casbin.SyncedEnforcer,
                 adapter: sqlalchemy_adapter.Adapter,
                 engine: sqlalchemy.engine.Engine):
        self.enforcer = enforcer
        self.adapter = adapter
        self.engine = engine
        # One stale reader builds while the others wait for its result,
        # instead of each building a copy of the policy. Local writes hold it
        # too, so a build never misses one (see `_local_write`).
        self.reload_lock = threading.Lock()
        self.loaded: Optional[int] = None
        self._is_postgres = (
            engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value)
        self._is_sqlite = (
            engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value)
        self._trigger_ok = True
        # SQLite has no runtime toggle for triggers, so checking once is enough.
        self._sqlite_triggers_ok = (self._is_sqlite and
                                    self._sqlite_triggers_present())

    def _sqlite_triggers_present(self) -> bool:
        try:
            with self.engine.connect() as conn:
                names = conn.execute(
                    sqlalchemy.text('SELECT name FROM sqlite_master '
                                    'WHERE type = \'trigger\'')).scalars()
                return set(_POLICY_VERSION_SQLITE_TRIGGERS) <= set(names)
        except Exception:  # pylint: disable=broad-except
            return False

    def read(self) -> Optional[int]:
        """The stored version, or None when it cannot be trusted."""
        try:
            with self.engine.connect() as conn:
                return self.read_on(conn)
        except Exception as e:  # pylint: disable=broad-except
            logger.debug(f'Failed to read the policy version: {e}')
            return None

    def read_on(self, conn: sqlalchemy.engine.Connection) -> Optional[int]:
        """Like `read`, on the caller's connection, and raising on error."""
        if not self._is_postgres and not self._is_sqlite:
            return None
        if self._is_postgres:
            query = sqlalchemy.text(_POLICY_VERSION_PG_SQL).bindparams(
                trigger=_POLICY_VERSION_PG_TRIGGER)
        else:
            query = sqlalchemy.text(_POLICY_VERSION_SQLITE_SQL)
        row = conn.execute(query).first()
        if row is None:
            return None
        # 'O' and 'A' fire in normal sessions; 'D' is disabled and 'R' fires
        # only under session_replication_role=replica.
        trigger_ok = (row[1] in ('O', 'A')
                      if self._is_postgres else self._sqlite_triggers_ok)
        if not trigger_ok and self._trigger_ok:
            logger.warning('The casbin_rule version trigger is missing or '
                           'disabled; changes to the policy are picked up '
                           'only by full reloads.')
        self._trigger_ok = trigger_ok
        return row[0] if trigger_ok else None

    def is_loaded(self, version: Optional[int]) -> bool:
        return version is not None and version == self.loaded


def _swap_enforcer(synced: casbin.SyncedEnforcer, fresh: casbin.Enforcer,
                   state: _PolicyVersion, version: Optional[int]) -> None:
    """Make `synced` serve `fresh`, built from the policy at `version`.

    Caller holds `state.reload_lock` and read `version` before the build.
    Under the write lock this only swaps a pointer: no database I/O, so a
    slow database never holds up readers, some of which run on the event
    loop. A write from another process that landed during the build leaves
    the model newer than `version`, which costs one extra rebuild later.
    casbin has no public API for this, so if its private names change,
    reload in place as before, which does read the database under the lock.
    """
    # pylint: disable=protected-access
    if not (isinstance(getattr(synced, '_e', None), casbin.Enforcer) and
            hasattr(synced, '_wl')):
        synced.load_policy()
        state.loaded = version
        return
    with synced._wl:
        synced._e = fresh
        # After the model: no reader sees a version its model lacks.
        state.loaded = version


class EndpointAuthorization(NamedTuple):
    """The RBAC check's decision on one request (`authorize_endpoint`)."""
    # Whether the request is refused (403).
    blocked: bool
    # Whether it skips the workspace check (`may_skip_workspace_check`); None
    # if that could not be decided.
    skip_workspace_check: Optional[bool]


class PermissionService:
    """Permission service for SkyPilot API Server."""

    # None when the enforcer was set up elsewhere: reload unconditionally.
    # A class default, so instances built without __init__ still have it.
    _policy_version: Optional[_PolicyVersion] = None

    def __init__(self):
        self.enforcer: Optional[casbin.SyncedEnforcer] = None
        self._lock = threading.Lock()
        # Viewer role's endpoint allowlist, materialised at boot.
        self._viewer_allowlist: List[tuple] = []
        # Endpoints that only read, for workspace-access purposes: the viewer
        # allowlist plus the entries the viewer role cannot express. Also
        # materialised at boot. See `rbac.get_read_only_endpoints`.
        self._read_only_endpoints: List[tuple] = []
        # Per-(path, method) memo for `is_read_only_endpoint`, which runs on
        # every request in the main event loop. Cleared whenever the allowlist
        # is rebuilt (`_build_viewer_allowlist_no_lock`).
        self._read_only_endpoint_cache: Dict[Tuple[str, str], bool] = {}
        # Per-(path, method) memo for `is_workspace_independent_endpoint`.
        self._workspace_independent_cache: Dict[Tuple[str, str], bool] = {}
        # Every declared user-role blocklist rule as (path pattern, method,
        # the permissions it requires, or None), for workspace
        # classification. Materialised at boot. See
        # `_declared_route_permissions`.
        self._user_block_rules: List[Tuple[str, str,
                                           Optional[FrozenSet[str]]]] = []
        # (path pattern, method) -> the permissions it requires, for the
        # declared rules that name any. Joined to the stored blocklist rows
        # when deciding whether a blocked request may pass. See
        # `_stored_route_permissions`.
        self._rule_permissions: Dict[Tuple[str, str], FrozenSet[str]] = {}
        # (path pattern, method) of the declared rules that name a permission
        # and mark their route workspace-independent
        # (`RBACRule.workspace_independent`). See
        # `is_workspace_independent_endpoint`.
        self._workspace_independent_rules: Set[Tuple[str, str]] = set()
        # user_id -> when this worker last reloaded on their behalf. See
        # `_probe_unknown_principal`.
        self._no_role_probe_cache: Dict[str, float] = {}
        # user_id -> when this worker last tried to seed a missing role. See
        self._seed_attempt_cache: Dict[str, float] = {}
        # user_id -> when this worker last logged a denial for them. See
        # `_log_denied_principal`.
        self._denied_log_cache: Dict[str, float] = {}
        # Principals this worker has already seen hold a role. Read on the
        # event loop by `probably_has_role`, which must not touch the enforcer.
        self._role_seen: Set[str] = set()
        # When this worker may next reload on an unrecognized principal's
        # behalf, and the lock guarding it. See `_probe_unknown_principal`.
        self._probe_cooldown_until: float = 0.0
        self._probe_lock = threading.Lock()
        # Queued repairs, the worker draining them, and the lock over both --
        # started on first use so importing this module (the CLI does) never
        # starts a thread. See `_schedule_role_repair`.
        self._repair_queue: 'queue.Queue[str]' = queue.Queue()
        self._repair_in_flight: Set[str] = set()
        # Principals whose repair also owes a workspace grant a bounded seed
        # skipped. Taken by the drain when it starts their repair.
        self._repair_resync: Set[str] = set()
        self._repair_worker: Optional[threading.Thread] = None
        self._repair_lock = threading.Lock()
        # Background policy refresh: the poller (one per server) and the
        # watcher (one per process that serves requests). See
        # `start_policy_version_poller` and `start_policy_watcher`.
        self._poller_started = False
        self._watcher_started = False
        self._refresh_start_lock = threading.Lock()
        self._poll_engine: Optional[sqlalchemy.engine.Engine] = None
        self._poller_failing = False
        self._poller_read_failing = False
        self._watcher_failing = False
        # When this watcher first saw the poller publish a read error.
        self._error_since: Optional[float] = None
        self._watcher_falling_back = False
        self._unversioned_reload_at = float('-inf')
        # When the in-flight cap warning was last emitted. A timestamp, not one
        # of the TTL caches: the condition is global, so there is nothing to key
        # by and no cache to bound. Read and written under `_repair_lock`.
        self._cap_warned_at: float = 0.0

    def initialize(self):
        self._lazy_initialize(full_initialize=True)

    def _lazy_initialize(self, full_initialize: bool = False):
        if self.enforcer is not None:
            return
        with self._lock:
            if self.enforcer is not None:
                return
            # The endpoint lists are in-process state (not stored in casbin)
            # and MUST be populated in every process that handles requests.
            # Built before `self.enforcer` is published: other threads skip
            # this lock once it is set, and must not see empty lists. A
            # failure (malformed operator config) leaves them empty, which
            # denies viewers and opens nothing, instead of failing every
            # request in this process.
            try:
                self._build_viewer_allowlist_no_lock()
            except Exception as e:  # pylint: disable=broad-except
                logger.error(f'Failed to build endpoint allowlists: {e}')
            global _enforcer_instance
            if _enforcer_instance is None:
                engine = global_user_state.initialize_and_get_db()
                if full_initialize:
                    db_utils.add_all_tables_to_db_sqlalchemy(
                        sqlalchemy_adapter.Base.metadata, engine)
                adapter = sqlalchemy_adapter.Adapter(
                    engine, db_class=sqlalchemy_adapter.CasbinRule)
                # Use SyncedEnforcer for thread safety. It uses a
                # read-write lock internally: concurrent reads (enforce,
                # get_roles_for_user) take a shared read lock, while
                # writes (load_policy, add_policy) take an exclusive
                # write lock. This prevents the RuntimeError from
                # concurrent iteration/mutation of RoleManager.all_roles.
                enforcer = casbin.SyncedEnforcer(_MODEL_PATH, adapter)
                self.enforcer = enforcer
                self._policy_version = _PolicyVersion(enforcer, adapter, engine)
                # Only set the enforcer instance once the enforcer
                # is successfully initialized, if we change it and then fail
                # we will set it to None and all subsequent calls will fail.
                _enforcer_instance = self
                if full_initialize:
                    startup_changes: List[plugin_hooks.AccessChange] = []
                    with plugin_hooks.access_change_context('startup'):
                        try:
                            with _policy_lock():
                                self._maybe_initialize_policies(startup_changes)
                                self._maybe_initialize_basic_auth_user(
                                    startup_changes)
                        except Exception as e:
                            plugin_hooks.fire_access_changes(startup_changes,
                                                             success=False,
                                                             error=str(e))
                            raise
                        plugin_hooks.fire_access_changes(startup_changes)
            else:
                assert _enforcer_instance is not None
                self.enforcer = _enforcer_instance.enforcer
                self._policy_version = _enforcer_instance._policy_version  # pylint: disable=protected-access

    def _ensure_enforcer(self) -> casbin.SyncedEnforcer:
        """Ensure enforcer is initialized and return it."""
        self._lazy_initialize()
        assert self.enforcer is not None, (
            'Enforcer should be initialized after _lazy_initialize()')
        return self.enforcer

    def _get_plugin_rbac_rules(self):
        """Get RBAC rules from loaded plugins.

        Returns:
            Dictionary of plugin RBAC rules, or empty dict if plugins module
            is not available or no rules are defined.
        """
        try:
            # pylint: disable=import-outside-toplevel
            from sky.server import plugins as server_plugins
            return server_plugins.get_plugin_rbac_rules()
        except ImportError:
            # Plugin module not available (e.g., not running as server)
            logger.debug(
                'Plugin module not available, skipping plugin RBAC rules')
            return {}
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Failed to get plugin RBAC rules: {e}')
            return {}

    def _plugin_rbac_rules_complete(self) -> bool:
        """Whether every configured plugin's RBAC rules were read."""
        try:
            # pylint: disable=import-outside-toplevel
            from sky.server import plugins as server_plugins
            return server_plugins.plugin_rbac_rules_complete()
        except ImportError:
            # No plugins outside the server, so none are missing.
            return True
        except Exception:  # pylint: disable=broad-except
            return False

    def _get_plugin_viewer_allowlist(self) -> List[dict]:
        """Get viewer-allowlist entries from loaded plugins.

        Lazily populates the module-level plugin allowlist cache if
        it's empty — this matters in uvicorn worker processes which
        re-import `sky.server.plugins` from scratch and would otherwise
        see an empty cache (only the main server process calls
        `load_plugin_viewer_allowlist()` at startup).

        Returns:
            List of `{path, method}` records, or empty list if plugins
            module is not available or no rules are defined.
        """
        try:
            # pylint: disable=import-outside-toplevel
            from sky.server import plugins as server_plugins
            cached = server_plugins.get_plugin_viewer_allowlist()
            if cached:
                return cached
            # Cache empty — could be either "no plugin entries" or
            # "loader hasn't run in this process". Try to populate it;
            # `load_plugin_viewer_allowlist` is side-effect-free
            # (instantiates each plugin but doesn't call install) and
            # idempotent.
            try:
                return server_plugins.load_plugin_viewer_allowlist()
            except AttributeError:
                return cached
        except ImportError:
            logger.debug('Plugin module not available, '
                         'skipping plugin viewer allowlist')
            return []
        except AttributeError:
            # Old plugin module that doesn't export this loader.
            logger.debug('Plugin module does not expose '
                         'get_plugin_viewer_allowlist; skipping')
            return []
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Failed to get plugin viewer allowlist: {e}')
            return []

    def _get_plugin_user_rules(self) -> List[Dict[str, Any]]:
        """User-role blocklist rules from plugins, with their permissions.

        Same lazy population as `_get_plugin_viewer_allowlist`: uvicorn
        workers re-import `sky.server.plugins` and start with an empty cache.
        """
        try:
            # Imported here, like the other plugin lookups in this class: the
            # plugins module exists only on the API server (ImportError
            # elsewhere).
            # pylint: disable=import-outside-toplevel
            from sky.server import plugins as server_plugins
            cached = server_plugins.get_plugin_user_rules()
            if cached:
                return cached
            server_plugins.load_plugin_rbac_rules()
            return server_plugins.get_plugin_user_rules()
        except (ImportError, AttributeError):
            # No plugins outside the server, or an older plugins module.
            return []
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Failed to get plugin user RBAC rules: {e}')
            return []

    def _build_user_block_rules(self) -> None:
        """Collect every user-role blocklist rule with the permissions it
        requires.

        Built-in and operator-configured rules name no permission. A
        (path, method) declared more than once keeps its permissions only if
        every declaration names the same ones, so one rule's permission can
        never open a route another rule blocks outright. Likewise it is
        workspace-independent only if every declaration says so.
        """
        builtin = rbac.get_role_permissions().get(rbac.RoleName.USER.value, {})
        declared: Dict[Tuple[str, str], Set[Optional[FrozenSet[str]]]] = {}
        independent: Dict[Tuple[str, str], bool] = {}
        for rule in (builtin.get('permissions', {}).get('blocklist') or []):
            key = (rule['path'], rule['method'])
            declared.setdefault(key, set()).add(None)
            independent[key] = False
        for rule in self._get_plugin_user_rules():
            key = (str(rule['path']), str(rule['method']))
            declared.setdefault(key, set()).add(
                _permission_set(rule.get('permission')))
            independent[key] = (independent.get(key, True) and
                                rule.get('workspace_independent') is True)
        rules: List[Tuple[str, str, Optional[FrozenSet[str]]]] = []
        for (path, method), names in declared.items():
            required = next(iter(names)) if len(names) == 1 else None
            if required is None and None not in names:
                listed = sorted(sorted(n) for n in names if n is not None)
                logger.warning(f'RBAC rule {method} {path} is declared with '
                               f'different permissions {listed}; it stays '
                               'blocked for the user role.')
            elif required is None and len(names) > 1:
                logger.warning(
                    f'RBAC rule {method} {path} names a permission, but '
                    'another rule (built-in, configured or from a plugin) '
                    'blocks it without one; it stays blocked for the user '
                    'role.')
            rules.append((path, method, required))
        self._user_block_rules = rules
        self._rule_permissions = {(path, method): required
                                  for path, method, required in rules
                                  if required is not None}
        self._workspace_independent_rules = {
            (path, method)
            for path, method, required in rules
            if required is not None and independent.get((path, method))
        }

    def _build_viewer_allowlist_no_lock(self) -> None:
        """Build the endpoint allowlists from defaults + plugin entries.

        Populates both `self._viewer_allowlist` (viewer role) and
        `self._read_only_endpoints` (workspace-access classification), which
        share the same plugin lookup.

        Read-only with respect to casbin/DB state — no policy lock
        required. Safe to call from any process (main server or uvicorn
        worker); the result is per-process in-memory state.
        """
        plugin_viewer_allow = self._get_plugin_viewer_allowlist()
        self._viewer_allowlist = [(rule['path'], rule['method'])
                                  for rule in rbac.get_viewer_allowlist(
                                      plugin_allowlist=plugin_viewer_allow)]
        self._read_only_endpoints = [(rule['path'], rule['method'])
                                     for rule in rbac.get_read_only_endpoints(
                                         plugin_allowlist=plugin_viewer_allow)]
        self._build_user_block_rules()
        self._read_only_endpoint_cache = {}
        self._workspace_independent_cache = {}
        logger.debug(f'Viewer allowlist has {len(self._viewer_allowlist)} '
                     f'entries, read-only endpoints '
                     f'{len(self._read_only_endpoints)}')

    def _maybe_initialize_basic_auth_user(
            self,
            changes: Optional[List[plugin_hooks.AccessChange]] = None) -> None:
        """Initialize basic auth user if it is enabled.

        Caller holds `_policy_lock()`. The access change is appended to
        `changes` for the caller to report after releasing the lock; when
        called directly (`changes` is None), the method reports it itself.
        """
        basic_auth = os.environ.get(constants.SKYPILOT_INITIAL_BASIC_AUTH)
        if not basic_auth:
            return
        username, password = basic_auth.split(':', 1)
        if username and password:
            # MD5 only derives a stable user id from the (non-secret)
            # username; the password is checked separately. Not a security use.
            user_hash = hashlib.md5(username.encode(), usedforsecurity=False
                                   ).hexdigest()[:common_utils.USER_HASH_LENGTH]
            user_info = global_user_state.get_user(user_hash)
            if user_info:
                logger.debug(f'Basic auth user {username} already exists')
                return
            global_user_state.add_or_update_user(
                models.User(id=user_hash,
                            name=username,
                            password=password,
                            user_type=models.UserType.BASIC.value))
            enforcer = self._ensure_enforcer()
            # The mutator below decides against this model, which predates the
            # lock unless refreshed.
            self._load_policy_no_lock()
            own_changes = changes is None
            collected = changes if changes is not None else []
            change = plugin_hooks.AccessChange(
                subject_id=user_hash,
                kind='role',
                before=[],
                after=[rbac.RoleName.ADMIN.value])
            collected.append(change)
            context_cm = (plugin_hooks.access_change_context('startup')
                          if own_changes else contextlib.nullcontext())
            with context_cm:
                try:
                    with self._local_write():
                        enforcer.add_grouping_policy(user_hash,
                                                     rbac.RoleName.ADMIN.value)
                except Exception as e:
                    if own_changes:
                        plugin_hooks.fire_access_changes(collected,
                                                         success=False,
                                                         error=str(e))
                    raise
                _clear_legacy_member_cache()
                if own_changes:
                    plugin_hooks.fire_access_changes(collected)
            logger.info(f'Basic auth user {username} initialized')

    def _maybe_initialize_policies(
            self,
            changes: Optional[List[plugin_hooks.AccessChange]] = None) -> None:
        """Initialize policies if they don't already exist.

        Caller holds `_policy_lock()`. The access changes are appended to
        `changes` for the caller to report after releasing the lock; when
        called directly (`changes` is None), the method reports them itself.
        """
        logger.debug(f'Initializing policies in process: {os.getpid()}')

        # Get plugin RBAC rules dynamically
        plugin_rules = self._get_plugin_rbac_rules()
        plugin_rules_complete = self._plugin_rbac_rules_complete()

        # Viewer allowlist is built in `_lazy_initialize` so worker
        # processes that never reach this method still get it.
        # Operator-config changes to
        # `rbac.roles.viewer.permissions.allowlist` still require a
        # server restart — same semantics as the existing blocklist
        # for the user role.

        # If we already have policies for the expected roles, skip
        # initialization
        role_permissions = rbac.get_role_permissions(plugin_rules=plugin_rules)
        expected_policies = []
        for role, permissions in role_permissions.items():
            if permissions.get('permissions'
                              ) and 'blocklist' in permissions['permissions']:
                blocklist = permissions['permissions']['blocklist']
                for item in blocklist:
                    expected_policies.append(
                        (role, item['path'], item['method']))

        # Add workspace policy
        workspace_policy_permissions = rbac.get_workspace_policy_permissions()
        logger.debug(f'Workspace policy permissions from config: '
                     f'{workspace_policy_permissions}')

        for workspace_name, users in workspace_policy_permissions.items():
            for user in users:
                expected_policies.append((user, workspace_name, '*'))

        system_roles = _system_user_roles()
        for system_user_id in system_roles:
            system_user = models.User(id=system_user_id,
                                      name=system_user_id,
                                      user_type=models.UserType.SYSTEM.value)
            # allow_rename: unauthenticated requests rename the SERVER_ID row
            # to the caller's name; the server owns these rows and resets it.
            global_user_state.add_or_update_user(system_user, allow_rename=True)
        all_users = global_user_state.get_all_users()

        # Read from storage under the policy lock, so nothing another process
        # wrote before it is mistaken for redundant.
        own_changes = changes is None
        collected = changes if changes is not None else []
        context_cm = (plugin_hooks.access_change_context('startup')
                      if own_changes else contextlib.nullcontext())
        with context_cm:
            try:
                with self._policy_transaction() as rows:
                    existing_policies = set(rows.select('p'))
                    missing_policies = [
                        p for p in dict.fromkeys(expected_policies)
                        if p not in existing_policies
                    ]
                    redundant_policies = existing_policies - set(
                        expected_policies)
                    if not plugin_rules_complete:
                        # A plugin whose rules were not read would lose its
                        # blocklist rows here, opening its endpoints to every
                        # role.
                        kept = {
                            p for p in redundant_policies
                            if p[0] in _SUPPORTED_ROLES
                        }
                        if kept:
                            logger.warning(
                                f'Keeping {len(kept)} role rules not in the '
                                'expected policy, because some plugin RBAC '
                                'rules failed to load.')
                        redundant_policies -= kept
                    logger.debug(
                        f'Adding {len(missing_policies)} missing policies, '
                        f'removing {len(redundant_policies)} redundant ones')
                    # Workspace membership rows are the `p` rows
                    # (user, workspace, '*'). Role blocklist rules are policy
                    # rules, not a user's access change; a rule may use the
                    # wildcard method '*', so exclude the supported role names
                    # the same way `sync_workspace_members` does.
                    collected.extend([
                        plugin_hooks.AccessChange(subject_id=user,
                                                  kind='workspace_member',
                                                  before=[],
                                                  after=['member'],
                                                  workspace=workspace_name)
                        for user, workspace_name, action in missing_policies
                        if action == '*' and user not in _SUPPORTED_ROLES
                    ])
                    collected.extend([
                        plugin_hooks.AccessChange(subject_id=user,
                                                  kind='workspace_member',
                                                  before=['member'],
                                                  after=[],
                                                  workspace=workspace_name)
                        for user, workspace_name, action in redundant_policies
                        if action == '*' and user not in _SUPPORTED_ROLES
                    ])
                    rows.delete('p', redundant_policies)
                    rows.insert('p', missing_policies)

                    # Always ensure users have default roles (this is
                    # idempotent)
                    users_with_roles = {user for user, _ in rows.select('g')}
                    # A system user's explicit role is seeded below. Letting the
                    # default land first would win, because the seed only fills
                    # a gap.
                    seeds = {
                        str(user.id): rbac.get_default_role(
                            authenticated=user.user_type is not None)
                        for user in all_users
                        if user.id not in system_roles and
                        str(user.id) not in users_with_roles
                    }
                    seeds.update({
                        user_id: role
                        for user_id, role in system_roles.items()
                        if user_id not in users_with_roles
                    })
                    collected.extend(
                        plugin_hooks.AccessChange(subject_id=str(user_id),
                                                  kind='role',
                                                  before=[],
                                                  after=[role])
                        for user_id, role in seeds.items())
                    logger.debug(f'Adding roles for {len(seeds)} users')
                    rows.insert('g', seeds.items())
            except Exception as e:
                if own_changes:
                    plugin_hooks.fire_access_changes(collected,
                                                     success=False,
                                                     error=str(e))
                raise
            if own_changes:
                plugin_hooks.fire_access_changes(collected)

    def add_user_if_not_exists(self,
                               user_id: str,
                               role: Optional[str] = None,
                               bootstrap_admin: bool = False,
                               lock_timeout: Optional[float] = None,
                               existing_user_only: bool = False) -> bool:
        """Add user role relationship. `role` overrides the default role.

        With `bootstrap_admin` and `rbac.default_role` unset, the user gets
        admin instead while no human holds admin, so a deployment with no
        initial admin does not lock everyone out. A configured default is
        never overridden.

        Returns False if `existing_user_only` and the user no longer exists,
        else True (whether or not a role was added).
        """
        self._lazy_initialize()
        change: Optional[plugin_hooks.AccessChange] = None
        try:
            with _policy_lock(lock_timeout):
                # Checked under the lock: the user may be deleted while the
                # caller waits for it.
                if (existing_user_only and
                        global_user_state.get_user(user_id) is None):
                    logger.info(f'Not seeding a role for {user_id}: the user '
                                'no longer exists.')
                    return False
                # Refresh before deciding: the callee reads this process's
                # in-memory model, which may predate another worker's write,
                # and would then add a *second* role for a user who already
                # has one, or a second bootstrap admin.
                self._load_policy_no_lock()
                change = self._add_user_role_no_lock(user_id, role,
                                                     bootstrap_admin)
        except Exception as e:
            # The write failed; report the intended role once, after the lock
            # is released. A success is only fired below, after the lock
            # releases, so a release failure cannot report both outcomes.
            if change is None:
                intended = role or rbac.get_default_role()
                if bootstrap_admin and rbac.configured_default_role() is None:
                    try:
                        if not self._human_admin_exists_no_lock():
                            intended = rbac.RoleName.ADMIN.value
                    except Exception:  # pylint: disable=broad-except
                        pass
                change = plugin_hooks.AccessChange(subject_id=user_id,
                                                   kind='role',
                                                   before=[],
                                                   after=[intended])
            plugin_hooks.fire_access_changes([change],
                                             success=False,
                                             error=str(e))
            raise
        if change is not None:
            plugin_hooks.fire_access_changes([change])
        return True

    def _add_user_role_no_lock(
            self,
            user_id: str,
            role: Optional[str] = None,
            bootstrap_admin: bool = False
    ) -> Optional[plugin_hooks.AccessChange]:
        """Add a user's first role without firing the change hook.

        Callers fire the returned change after releasing `_policy_lock()`.
        """
        enforcer = self._ensure_enforcer()
        user_roles = enforcer.get_roles_for_user(user_id)
        if user_roles:
            return None
        role = role or rbac.get_default_role()
        if (bootstrap_admin and rbac.configured_default_role() is None and
                not self._human_admin_exists_no_lock()):
            logger.warning(f'No authenticated admin exists: user '
                           f'{user_id} becomes the first admin.')
            role = rbac.RoleName.ADMIN.value
        with self._local_write():
            enforcer.add_grouping_policy(user_id, role)
        _clear_legacy_member_cache()
        return plugin_hooks.AccessChange(subject_id=user_id,
                                         kind='role',
                                         before=[],
                                         after=[role])

    def _add_user_if_not_exists_no_lock(self,
                                        user_id: str,
                                        role: Optional[str] = None,
                                        bootstrap_admin: bool = False) -> bool:
        """Add user role relationship without lock.

        Returns:
            True if the user was added, False otherwise.
        """
        return self._add_user_role_no_lock(user_id, role,
                                           bootstrap_admin) is not None

    def _human_admin_exists_no_lock(self) -> bool:
        """Whether a person or service account that can still log in is admin.

        System users (the server's own identities) hold admin by design, and
        untyped rows without a password were never authenticated, so neither
        counts. Nor does an admin that can no longer authenticate (basic auth
        turned off, every token expired), or no one could manage roles.
        """
        admin_ids = set(self._ensure_enforcer().get_users_for_role(
            rbac.RoleName.ADMIN.value))
        admins = global_user_state.get_users(admin_ids).values()
        if any(_can_log_in_without_token(user) for user in admins):
            return True
        sa_admins = {user.id for user in admins if _is_service_account(user)}
        return bool(sa_admins and
                    sa_admins & _service_accounts_with_live_tokens())

    @staticmethod
    def _user_name_in_rows(rows: _PolicyRows, user_id: str) -> Optional[str]:
        """The user row's display name, read inside the open transaction."""
        users = global_user_state.user_table
        row = rows.conn.execute(
            sqlalchemy.select(
                users.c.name).where(users.c.id == user_id)).first()
        return row[0] if row is not None else None

    @staticmethod
    def _user_policy_removals(rows: _PolicyRows,
                              user_id: str,
                              subject_name: Optional[str] = None
                             ) -> List[plugin_hooks.AccessChange]:
        """The access changes removing `user_id`'s policies will make."""
        changes: List[plugin_hooks.AccessChange] = []
        roles = [role for _, role in rows.select('g', rows.c.v0 == user_id)]
        if roles:
            changes.append(
                plugin_hooks.AccessChange(subject_id=user_id,
                                          kind='role',
                                          before=roles,
                                          after=[],
                                          subject_name=subject_name))
        memberships = [
            workspace_name for _, workspace_name, _ in rows.select(
                'p', rows.c.v0 == user_id, rows.c.v2 == '*')
        ]
        for workspace_name in memberships:
            changes.append(
                plugin_hooks.AccessChange(subject_id=user_id,
                                          kind='workspace_member',
                                          before=['member'],
                                          after=[],
                                          workspace=workspace_name,
                                          subject_name=subject_name))
        return changes

    @staticmethod
    def _fire_delete_failure(user_id: str,
                             changes: List[plugin_hooks.AccessChange],
                             error: str) -> None:
        plugin_hooks.fire_access_changes(changes or [
            plugin_hooks.AccessChange(
                subject_id=user_id, kind='role', before=[], after=[])
        ],
                                         success=False,
                                         error=error)

    def delete_user(self,
                    user_id: str,
                    subject_name: Optional[str] = None) -> None:
        """Remove every policy naming a user: their role and workspace grants.

        User ids are derived from the username, so a delete followed by a
        recreate reuses the id -- anything left behind is silently inherited by
        the next holder.

        ``subject_name`` is the user's display name when the caller has
        already deleted its users row and it can no longer be read here.
        """
        changes: List[plugin_hooks.AccessChange] = []
        try:
            with _policy_lock():
                with self._policy_transaction() as rows:
                    name = subject_name or self._user_name_in_rows(
                        rows, user_id)
                    changes = self._user_policy_removals(rows,
                                                         user_id,
                                                         subject_name=name)
                    self._delete_user_policy(rows, user_id)
        except Exception as e:
            self._fire_delete_failure(user_id, changes, str(e))
            raise
        plugin_hooks.fire_access_changes(changes)

    def delete_user_and_record(self, user_id: str) -> None:
        """Like `delete_user`, and deletes the user record in the same write.

        The record lives in the policy's database, so a failure leaves neither
        a user without a policy nor a policy without its user.
        """
        users = global_user_state.user_table
        changes: List[plugin_hooks.AccessChange] = []
        try:
            with _policy_lock():
                with self._policy_transaction() as rows:
                    subject_name = self._user_name_in_rows(rows, user_id)
                    changes = self._user_policy_removals(
                        rows, user_id, subject_name=subject_name)
                    rows.conn.execute(
                        sqlalchemy.delete(users).where(users.c.id == user_id))
                    # Policy last: each policy statement locks the version row
                    # until commit, so taking it after the user row keeps one
                    # lock order.
                    self._delete_user_policy(rows, user_id)
        except Exception as e:
            self._fire_delete_failure(user_id, changes, str(e))
            raise
        plugin_hooks.fire_access_changes(changes)

    @staticmethod
    def _delete_user_policy(rows: _PolicyRows, user_id: str) -> None:
        rows.delete_where('g', rows.c.v0 == user_id)
        # Private-workspace membership is a `p` row (user, workspace, '*').
        # Role names also sit at field 0 of `p` rows (the blocklist rules), so
        # match the '*' action as well: taking out a role's whole blocklist
        # would leave that role unrestricted.
        rows.delete_where('p', rows.c.v0 == user_id, rows.c.v2 == '*')

    def update_role(self,
                    user_id: str,
                    new_role: str,
                    existing_user_only: bool = False,
                    lock_timeout: Optional[float] = None) -> bool:
        """Replace every role held by a user with `new_role`. Returns False if
        skipped for `existing_user_only` (see `update_roles`)."""
        return not self.update_roles({user_id: new_role},
                                     existing_users_only=existing_user_only,
                                     lock_timeout=lock_timeout)

    def update_roles(self,
                     roles: Dict[str, str],
                     existing_users_only: bool = False,
                     lock_timeout: Optional[float] = None) -> List[str]:
        """Give each user exactly the role mapped to it, in one write.

        With `existing_users_only`, users without a record are skipped and
        returned. The check runs under the policy lock that
        `delete_user_and_record` also holds, so a user deleted after the
        caller's own check is not given a role a recreated user would inherit.

        `lock_timeout` bounds the policy lock wait (see `_policy_lock`).
        """
        if not roles:
            return []
        changes: List[plugin_hooks.AccessChange] = []
        changed: Optional[List[str]] = None
        held: Dict[str, List[str]] = {}
        missing: List[str] = []
        try:
            with _policy_lock(lock_timeout):
                with self._policy_transaction() as rows:
                    ids = sorted(roles)
                    if existing_users_only:
                        users = global_user_state.user_table
                        found = set()
                        for chunk in _chunks(ids):
                            found.update(
                                rows.conn.execute(
                                    sqlalchemy.select(users.c.id).where(
                                        users.c.id.in_(chunk))).scalars())
                        missing = [
                            user_id for user_id in ids if user_id not in found
                        ]
                        ids = [user_id for user_id in ids if user_id in found]
                    for chunk in _chunks(ids):
                        for user_id, role in rows.select(
                                'g', rows.c.v0.in_(chunk)):
                            held.setdefault(user_id, []).append(role)
                    changed = [
                        user_id for user_id in ids
                        if held.get(user_id) != [roles[user_id]]
                    ]
                    changes = [
                        plugin_hooks.AccessChange(subject_id=user_id,
                                                  kind='role',
                                                  before=list(
                                                      held.get(user_id, [])),
                                                  after=[roles[user_id]])
                        for user_id in changed
                    ]
                    # Replace, don't add: a user is only ever meant to hold one
                    # role, and a leftover `admin` would survive a demotion --
                    # silently restoring what the demotion took away, since the
                    # blocklist check lets admin win over the other role.
                    for chunk in _chunks(changed):
                        rows.delete_where('g', rows.c.v0.in_(chunk))
                        rows.insert(
                            'g',
                            [(user_id, roles[user_id]) for user_id in chunk])
        except Exception as e:
            if changed is not None:
                failed = [
                    plugin_hooks.AccessChange(subject_id=user_id,
                                              kind='role',
                                              before=list(held.get(user_id,
                                                                   [])),
                                              after=[roles[user_id]])
                    for user_id in (changed or [])
                ]
            else:
                failed = [
                    plugin_hooks.AccessChange(subject_id=user_id,
                                              kind='role',
                                              before=[],
                                              after=[roles[user_id]])
                    for user_id in sorted(roles)
                ]
            plugin_hooks.fire_access_changes(failed,
                                             success=False,
                                             error=str(e))
            raise
        plugin_hooks.fire_access_changes(changes)
        if missing:
            plugin_hooks.fire_access_changes([
                plugin_hooks.AccessChange(subject_id=user_id,
                                          kind='role',
                                          before=[],
                                          after=[roles[user_id]])
                for user_id in missing
            ],
                                             success=False,
                                             error='user not found')
        return missing

    def get_user_roles(self, user_id: str) -> List[str]:
        """Get the roles directly assigned to a user.

        Roles do not inherit from one another: the only grouping policies
        this module ever writes are `(user_id, role)`, never `(role, role)`,
        and `get_roles_for_user` does not expand transitively anyway (that
        would be `get_implicit_roles_for_user`). Every user therefore has
        exactly zero or one role in practice, since `update_role` replaces
        rather than adds. Callers deciding *authorization* should not treat a
        second role as additive — see `sky.users.server._caller_is_admin`.

        Args:
            user: The user ID to get roles for.

        Returns:
            A list of role names that the user has.
        """
        system_role = _system_role(user_id)
        if system_role is not None:
            # Skips the reload as well, which the server's own identities would
            # otherwise pay on every internal call.
            return [system_role]
        self._load_policy_no_lock()
        enforcer = self._ensure_enforcer()
        return enforcer.get_roles_for_user(user_id)

    def roles_in_memory(self, user_id: str) -> List[str]:
        """This process's current view of a principal's roles, no reload.

        For decisions on the request path, which cannot afford the database
        roundtrip `get_user_roles` makes. Resolves identities the same way, so
        a caller that reads this cannot reach a different conclusion about a
        principal than one that reads `get_user_roles`.
        """
        system_role = _system_role(user_id)
        if system_role is not None:
            return [system_role]
        return self._ensure_enforcer().get_roles_for_user(user_id)

    def get_users_for_role(self, role: str) -> List[str]:
        """Get all users for a role."""
        self._load_policy_no_lock()
        enforcer = self._ensure_enforcer()
        return enforcer.get_users_for_role(role)

    def get_accessible_workspace_names(
            self,
            user_id: str,
            workspace_names: Set[str],
            action: str = workspace_constants.WORKSPACE_ACTION_WRITE
    ) -> Set[str]:
        """Return workspace names the user can access (batch, O(1) enforcer).

        Use instead of check_workspace_permission in a loop when filtering
        many workspaces, to avoid N enforcer calls.

        Args:
            action: 'write' (default) returns only workspaces the user can
                mutate (the member '*' grants) -- the historical meaning of
                "accessible", and the right answer for any caller that offers
                the list as a place to act. 'read' additionally includes
                workspaces that are read-only-visible to non-members (evaluated
                live from config, not a materialized grant); pass it explicitly
                for visibility-only uses such as resource listings and
                ``GET /workspaces``.
        """
        writable = self._writable_workspace_names(user_id, workspace_names)
        if writable is None:
            # Server-off or admin: full access to everything requested.
            return workspace_names
        if action == workspace_constants.WORKSPACE_ACTION_READ:
            return writable | self._read_only_visible(workspace_names)
        return writable

    def get_workspace_access_sets(
            self, user_id: str,
            workspace_names: Set[str]) -> Tuple[Set[str], Set[str]]:
        """Return ``(readable, writable)`` workspace names in one policy scan.

        Equivalent to calling `get_accessible_workspace_names` with
        ``action='read'`` and ``action='write'``, but scans the casbin policy
        once instead of twice. Used by callers that need both sets: the hot
        ``GET /workspaces`` path (dashboard polling, what-to-show vs what-is-
        writable) and ``GET /users/me/workspace`` (accessible vs read-only).
        """
        writable = self._writable_workspace_names(user_id, workspace_names)
        if writable is None:
            # Server-off or admin: everything requested is both readable and
            # writable. Same object twice is fine -- callers only test
            # membership / iterate, never mutate.
            return workspace_names, workspace_names
        readable = writable | self._read_only_visible(workspace_names)
        return readable, writable

    def get_readable_workspace_names(
            self, user_id: str,
            workspace_names: Set[str]) -> Optional[Set[str]]:
        """Return workspace names the user can read, or None if unrestricted.

        Same as `get_accessible_workspace_names` with ``action='read'``, except
        that server-off and admin return None instead of ``workspace_names``.
        For filtering records that outlive their workspace, such as cluster
        history, which an admin must still see after the workspace is deleted.
        """
        writable = self._writable_workspace_names(user_id, workspace_names)
        if writable is None:
            return None
        return writable | self._read_only_visible(workspace_names)

    def _writable_workspace_names(
            self, user_id: str,
            workspace_names: Set[str]) -> Optional[Set[str]]:
        """Workspace names the user can mutate (member '*' grants), one scan.

        Returns None to mean "all of ``workspace_names``" (server-off or admin),
        so callers short-circuit without materializing the set.

        NOTE: this only matches direct (user_id, workspace, '*') and wildcard
        ('*', workspace, '*') policies. It does NOT traverse casbin role
        hierarchies (the g() function in the model matcher). If role-based
        workspace grants are ever added, this method must be updated to use
        enforcer.enforce() per workspace or expand roles via
        enforcer.get_implicit_permissions_for_user().
        """
        if os.getenv(constants.ENV_VAR_IS_SKYPILOT_SERVER) is None:
            return None
        roles = self.get_user_roles(user_id)
        if rbac.RoleName.ADMIN.value in roles:
            return None
        return self._writable(self._workspace_members(workspace_names), user_id)

    def readable_workspace_members_in_memory(
            self, user_id: str,
            workspace_names: Set[str]) -> Optional[Set[str]]:
        """Return the user plus the members of every workspace they can read.

        Returns None if a readable workspace is public, as everyone is its
        member. The readable set is the non-admin one from
        `get_readable_workspace_names`. A workspace that is readable only
        because of ``read_access: all`` adds its members, not everyone.

        Reads this process's policy without reloading it, so the caller must
        reload first, and must handle admins itself.
        """
        members = self._workspace_members(workspace_names)
        readable = (self._writable(members, user_id) |
                    self._read_only_visible(workspace_names))
        result = {user_id}
        for workspace_name in readable:
            workspace_members = members.get(workspace_name, set())
            if '*' in workspace_members:
                return None
            result |= workspace_members
        return result

    def _workspace_members(self,
                           workspace_names: Set[str]) -> Dict[str, Set[str]]:
        """Each requested workspace's members, from the policy in memory.

        A member is a direct (user_id, workspace, '*') grant, or '*' for the
        wildcard ('*', workspace, '*') grant of a public workspace.
        """
        members: Dict[str, Set[str]] = {}
        for rule in self._ensure_enforcer().get_policy():
            if (len(rule) >= 3 and rule[2] == '*' and
                    rule[1] in workspace_names):
                members.setdefault(rule[1], set()).add(rule[0])
        return members

    @staticmethod
    def _writable(members: Dict[str, Set[str]], user_id: str) -> Set[str]:
        """Workspaces in ``members`` that the user, or everyone, belongs to."""
        return {
            workspace_name
            for workspace_name, workspace_members in members.items()
            if user_id in workspace_members or '*' in workspace_members
        }

    @staticmethod
    def _read_only_visible(workspace_names: Set[str]) -> Set[str]:
        """Requested workspaces that are read-only-visible to non-members.

        Evaluated live from config (not a materialized casbin grant) so changes
        take effect immediately. Mirrors the read branch of
        check_workspace_permission.
        """
        return (workspaces_utils.get_read_only_workspace_names() &
                workspace_names)

    def _probe_unknown_principal(self, user_id: str) -> List[str]:
        """Reload once for a principal with no role here, and re-read it.

        Only the database distinguishes "assigned elsewhere" from "never
        seeded", so pay for one load -- bounded per principal by TTL and per
        worker by `_PROBE_DUTY_CYCLE`. A failed reload answers "no roles" (the
        caller denies): raising would leave the middleware with a bare 500.
        """
        roles = lambda: self._ensure_enforcer().get_roles_for_user(user_id)
        if not _take_ttl_permit(self._no_role_probe_cache, user_id,
                                _NO_ROLE_PROBE_TTL_SECONDS,
                                _NO_ROLE_PROBE_CACHE_MAX):
            return roles()
        with self._probe_lock:
            if time.time() < self._probe_cooldown_until:
                # Another principal's probe is paying for the whole worker
                # right now. Theirs refreshes the model this one reads.
                return roles()
            self._probe_cooldown_until = float('inf')
        started = time.time()
        try:
            self._load_policy_no_lock()
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Policy reload for unrecognized principal '
                           f'{user_id} failed; treating them as role-less: '
                           f'{common_utils.format_exception(e)}')
            return []
        finally:
            elapsed = time.time() - started
            with self._probe_lock:
                self._probe_cooldown_until = time.time() + elapsed * (
                    1.0 / _PROBE_DUTY_CYCLE - 1.0)
        return roles()

    def _schedule_role_repair(self,
                              user_id: str,
                              resync_grants: bool = False) -> None:
        """Queue a seed for a role-less principal, or a skipped grant.

        Off the request because the caller runs inside the auth executor's 5s
        deadline while the policy lock waits up to 20s: seeding inline would
        answer 503 under the very contention that strands principals. This
        request stays denied; the next one finds a role.
        """
        with self._repair_lock:
            # Replaced first, because whether the worker died is orthogonal to
            # whether this principal gets queued. Every return below leaves the
            # queue holding repairs nobody reads, and a full in-flight set --
            # which is what a dead worker produces -- sends every caller into
            # one of those returns. A restart placed after them never runs, and
            # the cap warning below stays the only symptom, forever. Only a
            # BaseException can get the drain loop into this state.
            if (self._repair_worker is not None and
                    not self._repair_worker.is_alive()):
                logger.warning('The role repair worker died; replacing it.')
                self._start_repair_worker()
            # Recorded even if not queued below: the next repair of this
            # principal takes it, whoever queues that. If none comes (they
            # have a role), the grant waits for the next workspace sync.
            if resync_grants:
                self._repair_resync.add(user_id)
            # Already queued before the cap: otherwise a principal that is
            # waiting its turn gets logged as one that was turned away.
            if user_id in self._repair_in_flight:
                return
            if len(self._repair_in_flight) >= _REPAIR_MAX_IN_FLIGHT:
                # Rate-limited like the denial log, and for the same reason:
                # this is the line that tells an operator repairs are being
                # dropped, so a burst must not repeat it per request.
                now = time.time()
                if now - self._cap_warned_at >= _DENIED_LOG_TTL_SECONDS:
                    self._cap_warned_at = now
                    logger.warning(
                        f'Not queueing a role repair for {user_id}: '
                        f'{_REPAIR_MAX_IN_FLIGHT} already pending. Something '
                        f'is stranding principals faster than they can be '
                        f'repaired.')
                return
            # Claimed last: a claim spent while the queue was full would make
            # this principal wait out a TTL for a repair that never ran. A
            # grant request comes once per seed, not per request, and must not
            # lose to a permit a plain repair of this principal just took.
            if not resync_grants and not self.claim_role_seed_attempt(user_id):
                return
            self._repair_in_flight.add(user_id)
            try:
                if self._repair_worker is None:
                    self._start_repair_worker()
            except Exception:
                # Rolled back, or a failed thread start strands this principal
                # for the life of the process: the entry below is what dedups
                # later attempts, and only the drain worker removes it -- and
                # there is no worker.
                self._repair_in_flight.discard(user_id)
                raise
        self._repair_queue.put(user_id)

    def _start_repair_worker(self) -> None:
        """Attach a drain thread. The caller holds `_repair_lock`."""
        self._repair_worker = threading.Thread(target=self._drain_role_repairs,
                                               name='role-repair',
                                               daemon=True)
        self._repair_worker.start()

    def _drain_role_repairs(self) -> None:
        """Run queued repairs one at a time, forever.

        One worker on purpose: each repair takes the distributed policy lock,
        and the contention that strands principals is what running them in
        parallel would feed. A daemon thread, so a repair waiting on that lock
        cannot delay interpreter exit -- the lock is released either way when
        the process dies.
        """
        while True:
            user_id = self._repair_queue.get()
            with self._repair_lock:
                resync_grants = user_id in self._repair_resync
                self._repair_resync.discard(user_id)
            try:
                self._run_role_repair(user_id, resync_grants)
            finally:
                # The queue owns the in-flight bookkeeping, not the repair
                # itself: a caller that stubs the repair body would otherwise
                # leave the principal marked as queued forever.
                with self._repair_lock:
                    if user_id in self._repair_resync:
                        # Asked for after this run took its flag.
                        self._repair_queue.put(user_id)
                    else:
                        self._repair_in_flight.discard(user_id)
                self._repair_queue.task_done()

    def _run_role_repair(self,
                         user_id: str,
                         resync_grants: bool = False) -> None:
        """Body of a queued repair. Never raises: nothing awaits it."""
        try:
            with plugin_hooks.access_change_context('role_repair'):
                if not self.role_seed_missing(user_id):
                    if resync_grants:
                        self.resync_workspace_policies_for_new_user(user_id)
                    return
                logger.warning(f'User {user_id} has no role; seeding one now. '
                               f'Their original seed did not complete.')
                seed_new_user_role(user_id, existing_user_only=True)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Queued repair for {user_id} failed; a later '
                           f'request may retry it: '
                           f'{common_utils.format_exception(e)}')

    def _log_denied_principal(self, user_id: str, path: str,
                              method: str) -> None:
        """Report a denial for a principal with no recognized role.

        Rate-limited per principal per worker: the state is persistent, so an
        unrated log would repeat for every request such a principal makes. The
        point of denying rather than confining is that this is loud, so it must
        actually reach the operator without drowning the log.
        """
        if not _take_ttl_permit(self._denied_log_cache, user_id,
                                _DENIED_LOG_TTL_SECONDS,
                                _NO_ROLE_PROBE_CACHE_MAX):
            return
        logger.warning(
            f'Denying {method} {path} for user {user_id}: the policy holds no '
            f'role for them, so nothing grants access. Their role seed did not '
            f'complete; assign a role to restore access.')

    def probably_has_role(self, user_id: str) -> bool:
        """Cheap, non-blocking: has this worker ever seen a role for them?

        A set lookup, deliberately not `enforcer.get_roles_for_user`: this runs
        on the event loop, and that takes a lock a concurrent `load_policy()`
        holds for the length of a full reload. False means "not known to have
        one", not "has none" -- confirm off the loop.
        """
        return user_id in self._role_seen

    def remember_role_seen(self, user_id: str) -> None:
        """Record that this principal holds a role, for `probably_has_role`."""
        if len(self._role_seen) >= _NO_ROLE_PROBE_CACHE_MAX:
            # Half, not all: clearing sends every principal back through a
            # confirmation off the loop at the same moment. No timestamps in a
            # set, so which half is arbitrary.
            for stale in list(self._role_seen)[:_NO_ROLE_PROBE_CACHE_MAX // 2]:
                self._role_seen.discard(stale)
        self._role_seen.add(user_id)

    def role_seed_missing(self, user_id: str) -> bool:
        """Whether the policy holds no role for this principal, so one is owed.

        A query, not a claim -- ask `claim_role_seed_attempt` for permission to
        act on the answer. False for a principal holding an *unrecognized*
        role: seeding only ever fills a gap, so acting there would take the
        distributed lock and repair nothing, and replacing a role nobody
        recognizes is an administrative act rather than something a login does
        behind the operator's back. `check_endpoint_permission` denies them.

        Also feeds `probably_has_role`'s memo, so the loop-side guard can stay a
        set lookup.

        Blocking (may reload the policy). Call from a worker thread.
        """
        if _system_role(user_id) is not None:
            return False
        enforcer = self._ensure_enforcer()
        if enforcer.get_roles_for_user(user_id):
            self.remember_role_seen(user_id)
            return False
        if self._probe_unknown_principal(user_id):
            # Only this worker was behind; the role exists.
            self.remember_role_seen(user_id)
            return False
        return True

    def claim_role_seed_attempt(self, user_id: str) -> bool:
        """Take this worker's per-principal permission to attempt a seed.

        True at most once per TTL per principal, and it *consumes* that
        permission -- so a caller that asks twice for one request gets False the
        second time and silently skips the repair. Rate-limiting the attempt
        rather than only the probe matters because a seed that keeps failing on
        a contended policy lock would otherwise retry on every request and feed
        the contention that caused it.

        Cheap and non-blocking: in-memory only.
        """
        return _take_ttl_permit(self._seed_attempt_cache, user_id,
                                _NO_ROLE_PROBE_TTL_SECONDS,
                                _NO_ROLE_PROBE_CACHE_MAX)

    def queue_role_repair(self,
                          user_id: str,
                          resync_grants: bool = False) -> None:
        """Hand a role-less principal, or a skipped grant, to the repair queue.

        Cheap and non-blocking -- an in-memory claim and a queue put -- so an
        async caller may do this inline. That is the point: the seed takes the
        distributed policy lock, which waits up to
        `POLICY_UPDATE_LOCK_TIMEOUT_SECONDS`, and the contention that strands
        principals is exactly when a login would be waiting for it. This
        request is unaffected either way; the next one finds a role.

        Never raises, so callers on the login and provisioning paths need no
        guard of their own: queueing cannot fail for lock reasons, but starting
        the drain thread can (`RuntimeError` when the process is out of
        threads), and a repair nobody is waiting for must not turn a login into
        a 500. The next caller retries.

        `resync_grants` asks the repair to grant private-workspace access even
        if the principal has a role, for a bounded seed that ran out of time
        after the role write.
        """
        try:
            self._schedule_role_repair(user_id, resync_grants=resync_grants)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Could not queue a role repair for {user_id}; a '
                           f'later request retries: '
                           f'{common_utils.format_exception(e)}')

    def check_endpoint_permission(self, user_id: str, path: str,
                                  method: str) -> bool:
        """Check permission.

        Return True to BLOCK the request (the RBAC middleware, through
        `authorize_endpoint`, answers 403). Return False to allow.

        Admin / user roles use the Casbin blocklist semantics:
        True iff a `(role, path, method)` policy matches.

        Viewer role uses an in-memory allowlist:
        True (block) unless the (path, method) matches an entry in
        `self._viewer_allowlist`.

        A principal holding no role this model recognizes is denied, the way
        every mainstream authorization system treats an unbound principal.
        Under blocklist semantics an unknown or absent role matches no policy
        at all, which `enforce` reads as permitted everywhere -- so the
        unconfigured case must not be the permissive one.
        """
        return self._check_endpoint_permission(user_id, path, method, {})[0]

    def authorize_endpoint(self, user_id: str, path: str,
                           method: str) -> EndpointAuthorization:
        """`check_endpoint_permission`, and for a request it lets through,
        `may_skip_workspace_check`, in one pass.

        The two share the caller's roles and the permission authorizer's
        answers, so the authorizer is asked about each permission at most
        once per request. The skip is None if it could not be decided (the
        authorizer failed); the request then keeps the workspace check.
        """
        answers: Dict[str, bool] = {}
        blocked, roles = self._check_endpoint_permission(
            user_id, path, method, answers)
        if blocked:
            return EndpointAuthorization(blocked=True,
                                         skip_workspace_check=False)
        skip: Optional[bool]
        try:
            skip = self._may_skip_workspace_check(user_id, roles, path, method,
                                                  answers)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Could not decide whether {method} {path} skips '
                           f'the workspace check: {e}')
            skip = None
        return EndpointAuthorization(blocked=False, skip_workspace_check=skip)

    def _check_endpoint_permission(
            self, user_id: str, path: str, method: str,
            answers: Dict[str, bool]) -> Tuple[bool, List[str]]:
        """`check_endpoint_permission`, also returning the roles it judged
        the caller by. `answers` memoizes the authorizer's answers."""
        # No reload here: this runs on every request. The policy watcher keeps
        # this process within a few seconds of the database
        # (`start_policy_watcher`).
        enforcer = self._ensure_enforcer()
        system_role = _system_role(user_id)
        if system_role is not None:
            # Judged by the role the identity carries, so the server can
            # authorize its own calls whatever the policy holds. Evaluated
            # against the *role* rather than the id: casbin's `g` is reflexive,
            # and this way an operator's blocklist for that role still applies.
            if system_role == rbac.RoleName.VIEWER.value:
                return not self._is_viewer_allowed(path, method), [system_role]
            return enforcer.enforce(system_role, path, method), [system_role]
        # Read roles from in-memory enforcer state. Do NOT use
        # self.get_user_roles(...) here — that does a DB roundtrip via
        # _load_policy_no_lock and would put a query on the request hot
        # path.
        roles = enforcer.get_roles_for_user(user_id)
        if not _recognized_roles(roles):
            # Reload before denying them: a role assigned moments ago on
            # another worker has not reached this model, and refusing a new
            # admin every admin endpoint until something else happens to
            # reload is its own outage.
            roles = self._probe_unknown_principal(user_id)
            if not _recognized_roles(roles):
                if not roles:
                    # Off-request, so the write never lands inside the auth
                    # deadline: this request stays denied, the next one is not.
                    # Only for an empty role: seeding fills a gap, and a name
                    # nobody recognizes is not one -- queueing it would spin,
                    # and spend a slot the genuinely role-less need.
                    #
                    # Through the guarded entry point: this runs inside the RBAC
                    # middleware, where an exception is a bare 500 rather than a
                    # denial.
                    self.queue_role_repair(user_id)
                self._log_denied_principal(user_id, path, method)
                return True, roles
        # Recognized, by either route: remember it for the loop-side guard.
        # Without this the memo was only ever written by a repair, so
        # `probably_has_role` answered False for every healthy principal until
        # one had run -- and the login paths that consult it queued a pointless
        # repair for each of them after every restart, which could fire the
        # in-flight cap warning on ordinary warm-up.
        self.remember_role_seen(user_id)
        # Admin wins over viewer when a user holds both — viewer's
        # default-deny semantics shouldn't restrict an admin.
        if (rbac.RoleName.VIEWER.value in roles and
                rbac.RoleName.ADMIN.value not in roles):
            return not self._is_viewer_allowed(path, method), roles
        # `enforce` resolves the id through casbin's `g`, so a system identity
        # whose row never landed matches nothing -- which under blocklist
        # semantics is "allowed", the same answer its admin role gives.
        blocked = enforcer.enforce(user_id, path, method)
        if (blocked and rbac.RoleName.USER.value in roles and
                rbac.RoleName.ADMIN.value not in roles):
            return not self._granted_by_permission(user_id, roles, path, method,
                                                   answers), roles
        return blocked, roles

    def _declared_route_permissions(self, path: str,
                                    method: str) -> Optional[Set[str]]:
        """Permissions that open a route, from the declared rules.

        Returns every permission named by the declared user-role blocklist
        rules that match (path, method), all required, or None if none match
        or any of them names no permission. For workspace classification
        only; whether a request may pass is decided from the stored rows
        (`_stored_route_permissions`).
        """
        names: Set[str] = set()
        for rule_path, rule_method, required in self._user_block_rules:
            if rule_method != method or not casbin_util.key_match2(
                    path, rule_path):
                continue
            if required is None:
                return None
            names |= required
        return names or None

    def _stored_route_permissions(self, user_id: str, roles: List[str],
                                  path: str, method: str) -> Optional[Set[str]]:
        """Permissions that open a blocked route, from the stored rows.

        Reads the rows the enforcer itself blocked with, not the rules this
        process declared: a row from a plugin whose rules this process could
        not load, or one another replica wrote, is untagged here, so it keeps
        the route blocked. Returns None if a matching row names no permission.
        """
        names: Set[str] = set()
        # The subjects `enforce` matched the request against.
        subjects = set(roles) | {user_id, '*'}
        enforcer = self._ensure_enforcer()
        for row in enforcer.get_policy():
            if len(row) < 3:
                continue
            sub, obj, act = row[0], row[1], row[2]
            if act != method or sub not in subjects:
                continue
            if not casbin_util.key_match2(path, obj):
                continue
            required = self._rule_permissions.get((obj, act))
            if required is None:
                return None
            names |= required
        return names or None

    def _granted_by_permission(self, user_id: str, roles: List[str], path: str,
                               method: str, answers: Dict[str, bool]) -> bool:
        """Whether a user holds every permission that opens this route.

        Asks the registered permission authorizer. Without one, or if it
        fails, the route stays blocked.
        """
        authorizer = _permission_authorizer
        if authorizer is None:
            return False
        # Cheap refusal first: most blocked requests hit routes no permission
        # opens, and the stored rows include one per workspace member.
        if self._declared_route_permissions(path, method) is None:
            return False
        # Some plugin's rules were not read in this process, so a stored row
        # may belong to a rule whose permission is unknown here.
        if not self._plugin_rbac_rules_complete():
            return False
        names = self._stored_route_permissions(user_id, roles, path, method)
        if not names:
            return False
        try:
            return _authorizer_grants(authorizer, user_id, names, answers)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Permission authorizer failed for {method} {path}; '
                           f'refusing: {e}')
            return False

    def _is_viewer_allowed(self, path: str, method: str) -> bool:
        """Test (path, method) against the viewer allowlist."""
        return self._matches_endpoint(self._viewer_allowlist, path, method)

    def is_read_only_endpoint(self, path: str, method: str) -> bool:
        """Whether this endpoint only reads, for workspace-access purposes.

        Consumed by `sky.server.requests.workspace_access` to decide whether a
        request needs read or write access to the caller's active workspace.
        Derived from `rbac.get_read_only_endpoints`, so plugin endpoints are
        classified by the declaration plugins already maintain for the viewer
        role.

        First checks `rbac.is_always_write_endpoint`: an always-write (create)
        endpoint returns False here regardless of the read-only declaration —
        this is what makes a wildcard viewer entry unable to relax a create
        endpoint to read.

        Returns False for anything not declared read-only — the caller treats
        that as "needs write", which is the fail-safe direction.
        """
        # Ensures the allowlists are materialised in this process; a no-op
        # after the first call.
        self._lazy_initialize()
        key = (path, method)
        cached = self._read_only_endpoint_cache.get(key)
        if cached is not None:
            return cached
        # Always-write (create) endpoints can never be read, regardless of the
        # viewer allowlist -- this also overrides a wildcard viewer entry that
        # happens to match one (see `rbac._ALWAYS_WRITE_ENDPOINTS`).
        if rbac.is_always_write_endpoint(path, method):
            result = False
        else:
            result = self._matches_endpoint(self._read_only_endpoints, path,
                                            method)
        # Bound the cache: the key includes dynamic path segments, so drop the
        # whole cache (rather than grow unbounded) once it gets too large. The
        # replacement is atomic under the GIL, so concurrent readers are safe.
        if len(self._read_only_endpoint_cache) >= _READ_ONLY_ENDPOINT_CACHE_MAX:
            self._read_only_endpoint_cache = {}
        self._read_only_endpoint_cache[key] = result
        return result

    def _declared_workspace_independent(self, path: str, method: str) -> bool:
        """Whether every declared user-role blocklist rule matching
        (path, method) names a permission and marks the route
        workspace-independent; False if none matches."""
        matched = False
        for rule_path, rule_method, _ in self._user_block_rules:
            if rule_method != method or not casbin_util.key_match2(
                    path, rule_path):
                continue
            if ((rule_path, rule_method)
                    not in self._workspace_independent_rules):
                return False
            matched = True
        return matched

    def is_workspace_independent_endpoint(self, path: str, method: str) -> bool:
        """Whether this endpoint is infrastructure work an admin delegated.

        True for an admin-only route whose matching user-role blocklist rules
        all name a permission and are marked workspace-independent
        (`RBACRule.workspace_independent`), while a permission authorizer is
        registered. A route that names a permission but acts inside a
        workspace keeps the workspace check. Always-write endpoints and
        viewer-allowlisted routes never qualify. Whether a given request
        skips the workspace check also depends on the caller
        (`may_skip_workspace_check`).
        """
        if _permission_authorizer is None:
            return False
        self._lazy_initialize()
        key = (path, method)
        cached = self._workspace_independent_cache.get(key)
        if cached is not None:
            return cached
        result = (not rbac.is_always_write_endpoint(path, method) and
                  not self._is_viewer_allowed(path, method) and
                  self._declared_workspace_independent(path, method))
        if (len(self._workspace_independent_cache) >=
                _READ_ONLY_ENDPOINT_CACHE_MAX):
            self._workspace_independent_cache = {}
        self._workspace_independent_cache[key] = result
        return result

    def may_skip_workspace_check(self, user_id: str, path: str,
                                 method: str) -> bool:
        """Whether this caller's request to this endpoint skips the workspace
        check: the endpoint is delegated admin work
        (`is_workspace_independent_endpoint`), and the caller is an admin or
        a user the authorizer confirms holds every permission naming it.

        Decided from the caller, not only from the endpoint, so a request that
        reached the route some other way keeps its workspace check. Reads
        in-memory roles and asks the authorizer; only for delegated routes.
        For a request the RBAC check let through, `authorize_endpoint` has
        already decided this. Raises if the authorizer fails; the caller then
        keeps the workspace check.
        """
        return self._may_skip_workspace_check(user_id,
                                              self.roles_in_memory(user_id),
                                              path, method, {})

    def _may_skip_workspace_check(self, user_id: str, roles: List[str],
                                  path: str, method: str,
                                  answers: Dict[str, bool]) -> bool:
        """`may_skip_workspace_check` for a caller holding `roles`, reusing
        the authorizer's `answers` for this request."""
        if not self.is_workspace_independent_endpoint(path, method):
            return False
        if rbac.RoleName.ADMIN.value in roles:
            return True
        if (rbac.RoleName.USER.value not in roles or
                rbac.RoleName.VIEWER.value in roles):
            return False
        authorizer = _permission_authorizer
        names = self._declared_route_permissions(path, method)
        if authorizer is None or not names:
            return False
        return _authorizer_grants(authorizer, user_id, names, answers)

    @staticmethod
    def _matches_endpoint(entries: List[tuple], path: str, method: str) -> bool:
        """Test (path, method) against a list of (path pattern, method)."""
        for allow_path, allow_method in entries:
            if allow_method != method:
                continue
            # casbin_util.key_match2: arg1 is the request key, arg2 is
            # the policy pattern. Pattern supports `:name` placeholders
            # and `*` wildcards.
            if casbin_util.key_match2(path, allow_path):
                return True
        return False

    def _load_policy_no_lock(self, known_version: Optional[int] = None):
        """Load policy from storage, unless its stored version is unchanged.

        `known_version` is a version read before this call, used if this
        process cannot read one, so the load is still labelled and converges.
        """
        enforcer = self._ensure_enforcer()
        state = self._policy_version
        if state is None or state.enforcer is not enforcer:
            enforcer.load_policy()
            return
        if state.is_loaded(state.read()):
            return
        with state.reload_lock:
            # Read before loading, so a write that lands during the load moves
            # the version past it and the next call loads again.
            version = state.read()
            if version is None:
                version = known_version
            if state.is_loaded(version):
                return
            # Built without the enforcer's lock, so readers keep the old model
            # for the whole load instead of waiting for it.
            _swap_enforcer(enforcer, casbin.Enforcer(_MODEL_PATH,
                                                     state.adapter), state,
                           version)

    def _local_write(self) -> ContextManager:
        """Hold while changing the in-memory model through the enforcer API.

        Such a write changes the model a build in progress is about to
        replace; excluding builds keeps the swap from discarding it.
        """
        state = self._policy_version
        if state is None:
            return contextlib.nullcontext()
        return state.reload_lock

    @contextlib.contextmanager
    def _policy_transaction(self) -> Generator[_PolicyRows, None, None]:
        """One transaction for a multi-row policy write, then a reload.

        Caller holds `_policy_lock()`. Every process sees all of the write or
        none of it.
        """
        # The enforcer's own database and table, so this process reads back
        # what it wrote whoever set the enforcer up. SyncedEnforcer's
        # get_adapter() returns None, so ask the enforcer it wraps.
        # pylint: disable=protected-access
        enforcer = self._ensure_enforcer()
        adapter = getattr(enforcer, '_e', enforcer).get_adapter()
        engine = adapter._engine
        table = adapter._db_class.__table__
        # pylint: enable=protected-access
        with engine.begin() as conn:
            yield _PolicyRows(conn, table)
        _clear_legacy_member_cache()
        try:
            self._load_policy_no_lock()
        except Exception as e:  # pylint: disable=broad-except
            # The write is committed and has moved the version, so the next
            # read reloads anyway.
            logger.warning('Failed to reload the policy after a write: '
                           f'{common_utils.format_exception(e)}')

    def load_policy(self):
        """Load policy from storage with lock."""
        with _policy_lock():
            self._load_policy_no_lock()

    def refresh_policy(self) -> None:
        """Bring this process's policy up to the stored version, no lock.

        For a batch of `roles_in_memory` reads: one version read instead of
        one per `get_user_roles` call.
        """
        self._load_policy_no_lock()

    def start_policy_version_poller(self) -> None:
        """Publish the stored policy version for this server's workers.

        Call once in the server's main process, before it spawns them: the
        file's path reaches them through the environment. Writes the first
        value before returning, so no worker starts without one.
        """
        with self._refresh_start_lock:
            if self._poller_started:
                return
            self._ensure_enforcer()
            state = self._policy_version
            if state is None:
                return
            self._poll_engine = _poller_engine(state.engine)
            try:
                # Private, unpredictable, and on the container's own disk:
                # ~/.sky can be a shared volume.
                directory = tempfile.mkdtemp(prefix='sky-rbac-')
                atexit.register(shutil.rmtree, directory, ignore_errors=True)
                path = os.path.join(directory, 'policy_version')
                _publish_policy_version(path, self._poll_policy_version_once())
            except OSError as e:
                logger.warning('Cannot publish the RBAC policy version; '
                               'workers will read it from the database: '
                               f'{common_utils.format_exception(e)}')
                return
            os.environ[_POLICY_VERSION_FILE_ENV] = path
            threading.Thread(target=self._poll_policy_version_forever,
                             args=(path,),
                             name='rbac-policy-poller',
                             daemon=True).start()
            self._poller_started = True
            logger.debug(f'RBAC policy version poller started: {path}')

    def _poll_policy_version_forever(self, path: str) -> None:
        while True:
            time.sleep(_POLICY_REFRESH_INTERVAL_SECONDS)
            try:
                _publish_policy_version(path, self._poll_policy_version_once())
            except Exception as e:  # pylint: disable=broad-except
                if not self._poller_failing:
                    logger.warning('Failed to publish the RBAC policy version; '
                                   'workers will read it from the database: '
                                   f'{common_utils.format_exception(e)}')
                self._poller_failing = True
                continue
            if self._poller_failing:
                logger.info('Publishing the RBAC policy version again.')
            self._poller_failing = False

    def _poll_policy_version_once(self) -> str:
        """The stored version as published: the number, or a state word."""
        state = self._policy_version
        assert state is not None and self._poll_engine is not None
        try:
            value = _read_policy_version_word(state, self._poll_engine)
        except Exception as e:  # pylint: disable=broad-except
            if not self._poller_read_failing:
                logger.warning('Failed to read the RBAC policy version; '
                               'workers keep their policy until it reads '
                               'again: '
                               f'{common_utils.format_exception(e)}')
            self._poller_read_failing = True
            return _READ_ERROR
        if self._poller_read_failing:
            logger.info('Reading the RBAC policy version again.')
        self._poller_read_failing = False
        return value

    def start_policy_watcher(self) -> None:
        """Keep this process's policy within a few seconds of the database.

        Call in each process that serves requests. The in-memory readers (the
        RBAC middleware, `roles_in_memory`) never reload on their own, so
        without this a role changed by another process would not reach them.
        """
        with self._refresh_start_lock:
            if self._watcher_started:
                return
            threading.Thread(target=self._watch_policy_forever,
                             name='rbac-policy-watcher',
                             daemon=True).start()
            self._watcher_started = True
            logger.debug('RBAC policy watcher started.')

    def _watch_policy_forever(self) -> None:
        while True:
            time.sleep(_POLICY_REFRESH_INTERVAL_SECONDS)
            self._watch_policy_once()

    def _watch_policy_once(self) -> None:
        """Reload if the published version moved. Never raises."""
        try:
            # Not before the first request initializes this process: nothing
            # has read the model yet, and that first load is current.
            enforcer = self.enforcer
            state = self._policy_version
            if (enforcer is None or state is None or
                    state.enforcer is not enforcer):
                return
            published = _read_published_policy_version()
            if published != _READ_ERROR:
                self._error_since = None
            elif self._error_since is None:
                self._error_since = time.monotonic()
            elif time.monotonic() - self._error_since > _POLLER_STALE_SECONDS:
                # Only the poller's connections may be failing.
                published = None
            if published is None:
                if not self._watcher_falling_back:
                    logger.warning('No current RBAC policy version from the '
                                   'server\'s poller; reading it from the '
                                   'database instead.')
                self._watcher_falling_back = True
                published = _read_policy_version_word(state, state.engine)
            elif self._watcher_falling_back and published != _READ_ERROR:
                logger.info('The server\'s RBAC policy version poller is '
                            'back.')
                self._watcher_falling_back = False
            if published == _READ_ERROR:
                # Keep the model: rebuilding now would only add load to a
                # database that is already failing.
                pass
            elif published == _UNVERSIONED:
                now = time.monotonic()
                if now - self._unversioned_reload_at >= (
                        _UNVERSIONED_RELOAD_INTERVAL_SECONDS):
                    self._unversioned_reload_at = now
                    self._load_policy_no_lock()
            elif not state.is_loaded(int(published)):
                self._load_policy_no_lock(known_version=int(published))
        except Exception as e:  # pylint: disable=broad-except
            if not self._watcher_failing:
                logger.warning('Failed to refresh the RBAC policy; roles '
                               'changed elsewhere may not apply here: '
                               f'{common_utils.format_exception(e)}')
            self._watcher_failing = True
            return
        if self._watcher_failing:
            logger.info('Refreshing the RBAC policy again.')
        self._watcher_failing = False

    def check_workspace_permission(
            self,
            user_id: str,
            workspace_name: str,
            action: str = workspace_constants.WORKSPACE_ACTION_WRITE) -> bool:
        """Check workspace permission.

        This method checks if a user has permission to access a specific
        workspace. Membership (write) is granted by the member '*' policy
        (a direct grant for private workspaces, the ('*', ws, '*') wildcard for
        public ones). Read-only visibility is evaluated from config -- see the
        'read' branch below.

        Args:
            action: 'write' (default) checks membership -- write and read are
                both granted by the member '*' policy. 'read' additionally
                passes if the workspace is read-only-visible to non-members
                (evaluated live from config), so a non-member can read (but not
                mutate) a read-only workspace. Write implies read.
        """
        if os.getenv(constants.ENV_VAR_IS_SKYPILOT_SERVER) is None:
            # When it is not on API server, we allow all users to access all
            # workspaces, as the workspace check has been done on API server.
            return True

        # Member/write access (admin or the member '*' grant). This is the
        # casbin-backed part; it is action-agnostic (the '*' grant covers both
        # read and write).
        if self._check_member_permission(user_id, workspace_name):
            return True

        # Read-only visibility is evaluated live from the current config
        # (per-workspace read_access, falling back to the org-wide
        # workspace_config.read_access) rather than a materialized casbin
        # grant, so a change takes effect on the next request without a policy
        # re-sync.
        if (action == workspace_constants.WORKSPACE_ACTION_READ and
                workspaces_utils.is_read_only_workspace(workspace_name)):
            return True

        return False

    def _check_member_permission(self, user_id: str,
                                 workspace_name: str) -> bool:
        """Whether the user is a member of (can write) the workspace.

        Admin, or the casbin member '*' grant (which also covers public
        workspaces via the ('*', ws, '*') policy). Not cached:
        `get_user_roles` reloads the policy when another process changed it,
        except for the server's own identities, which skip the reload.
        """
        role = self.get_user_roles(user_id)
        if rbac.RoleName.ADMIN.value in role:
            result = True
        else:
            # Actions are matched exactly by the casbin model (r.act == p.act,
            # no wildcard). The member policies use the '*' action, which grants
            # write (and, implicitly, read).
            enforcer = self._ensure_enforcer()
            result = enforcer.enforce(user_id, workspace_name, '*')

        logger.debug(f'Workspace member check: user={user_id}, '
                     f'workspace={workspace_name}, result={result}')
        return result

    def check_service_account_token_permission(
            self, user_id: str, token_owner_id: str, action: str,
            service_account_user_id: str) -> bool:
        """Check service account token permission.

        This method checks if a user has permission to perform an action on
        a service account token owned by another user.

        Args:
            user_id: The ID of the user requesting the action
            token_owner_id: The ID of the user who owns the token
            action: The action being performed (e.g., 'delete', 'view')
            service_account_user_id: The ID the token acts as

        Returns:
            True if the user has permission, False otherwise
        """
        user_roles = self.get_user_roles(user_id)
        # Admin can manage any token — check this first so a user
        # holding both admin and viewer isn't blocked by the viewer rule.
        if rbac.RoleName.ADMIN.value in user_roles:
            return True

        # Viewers cannot manage ANY service-account tokens.
        if rbac.RoleName.VIEWER.value in user_roles:
            return False

        # Regular users cannot manage tokens owned by others
        if user_id != token_owner_id:
            return False

        # Nor their own once the account outranks them (e.g. after their role
        # was lowered): rotating it would hand them its role back.
        if action == 'view':
            return True
        account_roles = self.get_user_roles(service_account_user_id)
        account_role = (rbac.RoleName.ADMIN.value
                        if rbac.RoleName.ADMIN.value in account_roles else
                        rbac.least_privileged_role(account_roles))
        return not rbac.outranks(account_role,
                                 rbac.least_privileged_role(user_roles))

    def add_workspace_policy(self, workspace_name: str,
                             users: List[str]) -> None:
        """Add workspace policy.

        Args:
            workspace_name: Name of the workspace
            users: List of user IDs that should have access.
                   For public workspaces, this should be ['*'].
                   For private workspaces, this should be specific user IDs.
        """
        changes: List[plugin_hooks.AccessChange] = []
        try:
            with _policy_lock():
                with self._policy_transaction() as rows:
                    members = {
                        user for user, _, _ in rows.select(
                            'p', rows.c.v1 == workspace_name, rows.c.v2 == '*')
                    }
                    added = [
                        user for user in dict.fromkeys(users)
                        if user not in members
                    ]
                    changes = [
                        plugin_hooks.AccessChange(subject_id=user,
                                                  kind='workspace_member',
                                                  before=[],
                                                  after=['member'],
                                                  workspace=workspace_name)
                        for user in added
                    ]
                    rows.insert('p',
                                [(user, workspace_name, '*') for user in added])
        except Exception as e:
            plugin_hooks.fire_access_changes(changes,
                                             success=False,
                                             error=str(e))
            raise
        plugin_hooks.fire_access_changes(changes)

    def update_workspace_policy(self, workspace_name: str,
                                users: List[str]) -> None:
        """Update workspace policy.

        Args:
            workspace_name: Name of the workspace
            users: List of user IDs that should have access.
                   For public workspaces, this should be ['*'].
                   For private workspaces, this should be specific user IDs.
        """
        self.sync_workspace_members({workspace_name: users})

    def sync_workspace_members(
            self,
            members: Dict[str, List[str]],
            all_workspaces: Optional[Iterable[str]] = None) -> None:
        """Make each workspace's members exactly `members[ws]`, in one write.

        With `all_workspaces`, every configured workspace, the members of any
        workspace outside it are removed as well; a configured workspace
        missing from `members` keeps its members, and a role's blocklist rules
        are never touched. A member who stays is never removed, even for a
        moment, and nothing is written when every set already matches.
        """
        known = set(all_workspaces or ())
        if not members and all_workspaces is None:
            return
        changes: List[plugin_hooks.AccessChange] = []
        try:
            with _policy_lock():
                with self._policy_transaction() as rows:
                    where = [rows.c.v2 == '*']
                    if all_workspaces is None:
                        where.append(rows.c.v1.in_(sorted(members)))
                    current: Dict[str, Set[str]] = {}
                    for user, workspace_name, _ in rows.select('p', *where):
                        if workspace_name not in members and (
                                workspace_name in known or
                                user in _SUPPORTED_ROLES):
                            # Left as is: a configured workspace whose members
                            # were not resolved, or a role's blocklist rule.
                            continue
                        current.setdefault(workspace_name, set()).add(user)
                    stale = [
                        (user, workspace_name, '*')
                        for workspace_name, users in current.items()
                        for user in users - set(members.get(workspace_name, ()))
                    ]
                    missing = [(user, workspace_name, '*')
                               for workspace_name, users in members.items()
                               for user in dict.fromkeys(users)
                               if user not in current.get(workspace_name, ())]
                    changes = [
                        plugin_hooks.AccessChange(subject_id=user,
                                                  kind='workspace_member',
                                                  before=['member'],
                                                  after=[],
                                                  workspace=workspace_name)
                        for user, workspace_name, _ in stale
                    ] + [
                        plugin_hooks.AccessChange(subject_id=user,
                                                  kind='workspace_member',
                                                  before=[],
                                                  after=['member'],
                                                  workspace=workspace_name)
                        for user, workspace_name, _ in missing
                    ]
                    rows.delete('p', stale)
                    rows.insert('p', missing)
        except Exception as e:
            plugin_hooks.fire_access_changes(changes,
                                             success=False,
                                             error=str(e))
            raise
        plugin_hooks.fire_access_changes(changes)

    def resync_workspace_policies_for_new_user(
            self, user_id: str, lock_timeout: Optional[float] = None) -> None:
        """Grant a newly-created user any workspace access owed by config.

        See `resync_workspace_policies_for_new_users`.
        """
        self.resync_workspace_policies_for_new_users([user_id], lock_timeout)

    def resync_workspace_policies_for_new_users(
            self,
            user_ids: List[str],
            lock_timeout: Optional[float] = None) -> None:
        """Grant newly-created users any workspace access owed by config.

        Private workspaces list their members in ``allowed_users`` (a mix
        of user_ids and usernames). Those entries are resolved to casbin
        policies at server startup and on workspace-config updates, but an
        entry can only resolve once a matching user record exists, and a
        user record is first created on login. An admin who adds a user to
        ``allowed_users`` before that user has ever logged in therefore
        produces an entry that resolves to nothing at sync time.

        This method re-resolves the config from the perspective of the given
        newly-created users: for each private workspace whose
        ``allowed_users`` names one of them (by id or unique username), it
        adds the missing ``(user_id, workspace_name, '*')`` policy. It is
        scoped to these users and does not rebuild all policies. A batch
        takes each lock once, so a bulk import does not pay one lock and
        policy write per user.

        Idempotent and concurrency-safe: policy writes are guarded by the
        distributed policy lock and only missing grants are added, so
        concurrent server processes converge on the same result.

        Lock ordering matters: a workspace update (`update_workspace_fn`)
        takes the config lock exclusively, then the policy lock nested
        inside it. This method takes the same two locks in the same order
        — config lock (shared, we only read) first, then the policy lock —
        so the two paths cannot deadlock, and holding the config lock
        across the policy write means the matches can never be computed
        from a config snapshot that predates an admin's removal of a
        user: whichever side takes the config lock second sees the other's
        result. On a config-lock timeout an unbounded call SKIPS the grant
        (never computed from a stale config); the zero-accessible retry in
        `workspaces.core.resolve_workspace_for_user` picks it up later.
        The pre-lock computation is only a cheap early exit so user
        creation skips the distributed locks entirely when no private
        workspace names the users.

        `lock_timeout`, when set, bounds both lock waits together, and a
        config-lock timeout raises `locks.LockTimeout` instead of skipping.
        """
        if os.getenv(constants.ENV_VAR_IS_SKYPILOT_SERVER) is None:
            return

        # Lazy imports to avoid a circular import: `sky.users.resolver`
        # imports this module.
        # pylint: disable=import-outside-toplevel
        from sky.users import resolver as user_resolver

        def _matching_grants() -> List[Tuple[str, str]]:
            """(user_id, workspace_name) pairs the config owes these users."""
            workspaces = skypilot_config.get_nested(('workspaces',),
                                                    default_value={})
            private_workspaces = {
                workspace_name: workspace_config
                for workspace_name, workspace_config in workspaces.items()
                if workspace_config.get('private', False) and
                workspace_config.get('allowed_users')
            }
            if not private_workspaces:
                # Skip building the UserResolver (a full users-table read)
                # when there is nothing to match against.
                return []
            resolver = user_resolver.UserResolver()
            grants: List[Tuple[str, str]] = []
            for user_id in dict.fromkeys(user_ids):
                # Every form of this user that could appear in an
                # allowed_users list: the user_id itself plus the username,
                # if an entry of it means this user.
                user_entries = set(resolver.entries_for(user_id))
                grants.extend((user_id, workspace_name)
                              for workspace_name, workspace_config in
                              private_workspaces.items()
                              if user_entries.intersection(
                                  workspace_config.get('allowed_users', [])))
            return grants

        if not _matching_grants():
            return

        deadline = _deadline(lock_timeout)
        config_lock_wait = _time_left(deadline)
        try:
            with skypilot_config.get_skypilot_config_lock(
                    POLICY_UPDATE_LOCK_TIMEOUT_SECONDS
                    if config_lock_wait is None else config_lock_wait,
                    shared_lock=True):
                # Fresh read inside the config lock (see docstring). Call
                # reload_config directly: safe_reload_config would try to
                # re-acquire the (non-reentrant) config lock we now hold.
                skypilot_config.reload_config()
                matching_grants = _matching_grants()
                if not matching_grants:
                    return
                changes: List[plugin_hooks.AccessChange] = []
                try:
                    with _policy_lock(_time_left(deadline)):
                        with self._policy_transaction() as rows:
                            # Filter on workspace, not user: a batch can hold
                            # more users than a database allows bind parameters.
                            granted = set(
                                rows.select(
                                    'p', rows.c.v2 == '*',
                                    rows.c.v1.in_({
                                        workspace_name
                                        for _, workspace_name in matching_grants
                                    })))
                            added = [
                                (user_id, workspace_name, '*')
                                for user_id, workspace_name in matching_grants
                                if (user_id, workspace_name, '*') not in granted
                            ]
                            changes = [
                                plugin_hooks.AccessChange(
                                    subject_id=user_id,
                                    kind='workspace_member',
                                    before=[],
                                    after=['member'],
                                    workspace=workspace_name)
                                for user_id, workspace_name, _ in added
                            ]
                            rows.insert('p', added)
                except locks.LockTimeout:
                    raise
                except Exception as e:
                    plugin_hooks.fire_access_changes(changes,
                                                     success=False,
                                                     error=str(e))
                    raise
                plugin_hooks.fire_access_changes(changes)
                for user_id, workspace_name, _ in added:
                    label = skypilot_config.workspace_label(workspace_name)
                    logger.info(f'Granting user {user_id} access to private '
                                f'workspace {label} on user creation '
                                '(matched allowed_users after the user record '
                                'was created).')
        except locks.LockTimeout:
            if lock_timeout is not None:
                # A bounded caller queues the grant itself.
                raise
            logger.warning(
                f'Timed out acquiring the config lock; skipping the '
                f'workspace policy re-sync for {len(user_ids)} user(s) '
                f'(first: {user_ids[0]}). It will be retried on their next '
                'workspace resolution.')

    def remove_workspace_policy(self, workspace_name: str) -> None:
        """Remove workspace policy."""
        changes: List[plugin_hooks.AccessChange] = []
        try:
            with _policy_lock():
                # Reload from the DB inside the lock before mutating: a stale
                # model makes `remove_filtered_policy` find nothing to remove,
                # and casbin then skips the adapter entirely -- so the rows
                # survive in the DB and the caller is told the workspace was
                # cleared.
                self._load_policy_no_lock()
                enforcer = self._ensure_enforcer()
                policy_rows = enforcer.get_policy()
                # Workspace membership rows are (user, workspace, '*').
                members = ([
                    row[0] for row in policy_rows if len(row) == 3 and
                    row[1] == workspace_name and row[2] == '*'
                ] if isinstance(policy_rows, list) else [])
                changes = [
                    plugin_hooks.AccessChange(subject_id=user,
                                              kind='workspace_member',
                                              before=['member'],
                                              after=[],
                                              workspace=workspace_name)
                    for user in members
                ]
                with self._local_write():
                    enforcer.remove_filtered_policy(1, workspace_name)
                _clear_legacy_member_cache()
        except Exception as e:
            plugin_hooks.fire_access_changes(changes,
                                             success=False,
                                             error=str(e))
            raise
        plugin_hooks.fire_access_changes(changes)


def _poller_engine(
        engine: sqlalchemy.engine.Engine) -> sqlalchemy.engine.Engine:
    """A connection-per-read engine for the poller, off the request pool."""
    if engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value:
        return sqlalchemy.create_engine(
            engine.url,
            poolclass=sqlalchemy.NullPool,
            connect_args={'connect_timeout': _POLLER_DB_TIMEOUT_SECONDS})
    return sqlalchemy.create_engine(engine.url, poolclass=sqlalchemy.NullPool)


def _read_policy_version_word(state: _PolicyVersion,
                              engine: sqlalchemy.engine.Engine) -> str:
    """The stored version as published: the number, or `_UNVERSIONED`.

    Raises if the read fails.
    """
    with engine.begin() as conn:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value:
            # Scoped to the transaction, so it also works through a
            # transaction-mode pooler.
            conn.execute(
                sqlalchemy.text('SET LOCAL statement_timeout = '
                                f'{_POLLER_DB_TIMEOUT_SECONDS * 1000}'))
        version = state.read_on(conn)
    return _UNVERSIONED if version is None else str(version)


def _publish_policy_version(path: str, value: str) -> None:
    """Atomically write `value` and a heartbeat for the watchers."""
    tmp = f'{path}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        # Monotonic is system-wide, so it compares across processes and a
        # wall-clock step cannot make a dead poller look alive.
        f.write(f'{value} {time.monotonic()}\n')
    os.replace(tmp, path)


def _read_published_policy_version() -> Optional[str]:
    """What the poller published, or None if it is missing or stale."""
    path = os.environ.get(_POLICY_VERSION_FILE_ENV)
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as f:
            value, beat = f.read().split()
        if time.monotonic() - float(beat) > _POLLER_STALE_SECONDS:
            return None
    except (OSError, ValueError):
        return None
    return value


def _deadline(timeout: Optional[float]) -> Optional[float]:
    """Capped at the default lock wait, so a long budget cannot extend it."""
    if timeout is None:
        return None
    return time.monotonic() + min(timeout, POLICY_UPDATE_LOCK_TIMEOUT_SECONDS)


def _time_left(deadline: Optional[float]) -> Optional[float]:
    """Seconds left until `deadline`, floored at 0; None without a deadline.

    At 0 both lock backends still try once. None means "use the callee's
    default"; never hand it to `locks.get_lock`, which waits forever on None.
    """
    return None if deadline is None else max(0.0, deadline - time.monotonic())


@contextlib.contextmanager
def _policy_lock(
        timeout: Optional[float] = None) -> Generator[None, None, None]:
    """Context manager for policy update lock.

    Waits `timeout` seconds, at most (and by default)
    `POLICY_UPDATE_LOCK_TIMEOUT_SECONDS`.
    """
    if timeout is None or timeout > POLICY_UPDATE_LOCK_TIMEOUT_SECONDS:
        timeout = POLICY_UPDATE_LOCK_TIMEOUT_SECONDS
    try:
        with locks.get_lock(
                POLICY_UPDATE_LOCK_ID,
                timeout,
                poll_interval=POLICY_UPDATE_LOCK_POLL_INTERVAL_SECONDS):
            yield
    except locks.LockTimeout as e:
        raise exceptions.PolicyLockTimeoutError(
            'Failed to update policy due to a timeout when '
            'trying to acquire the casbin policy lock. This '
            'may indicate another SkyPilot process is currently '
            'updating the policy. Please try again.') from e


# Decides whether a user holds a named permission; see
# `register_permission_authorizer`.
PermissionAuthorizer = Callable[[str, str], bool]
_permission_authorizer: Optional[PermissionAuthorizer] = None


def _authorizer_grants(authorizer: PermissionAuthorizer, user_id: str,
                       names: Iterable[str], answers: Dict[str, bool]) -> bool:
    """Whether `authorizer` grants `user_id` every permission in `names`.

    Asks about each name once per `answers` (one request's memo), stopping at
    the first refusal. Lets an exception from the authorizer propagate.
    """
    for name in sorted(names):
        if name not in answers:
            answers[name] = authorizer(user_id, name) is True
        if not answers[name]:
            return False
    return True


def _permission_set(permission: Any) -> Optional[FrozenSet[str]]:
    """The permissions a plugin user rule requires, or None if it names none.

    Takes a rule record's `permission`: one name, or a list of names that are
    all required (`sky.server.plugins.get_plugin_user_rules`).
    """
    if isinstance(permission, str):
        return frozenset({permission}) if permission else None
    if (isinstance(permission, (list, tuple)) and permission and
            all(isinstance(n, str) and n for n in permission)):
        return frozenset(permission)
    # Anything else names no usable permission, so the route stays blocked.
    return None


def register_permission_authorizer(
        authorizer: Optional[PermissionAuthorizer]) -> None:
    """Register the function that decides whether a user holds a permission.

    Used for user-role blocklist rules that name a permission
    (`sky.server.plugins.RBACRule.permission`): such a route is let through
    for a user only if `authorizer(user_id, permission)` returns True for
    every permission named by every blocklist rule matching the request (a
    rule may name several, all required). Without an authorizer those routes
    stay blocked, as before.

    The check sees only the route, not the resource a request acts on, so
    the authorizer answers whether the user holds the permission at all. An
    endpoint that needs a per-resource answer checks that resource itself.

    The authorizer runs on the request path inside the RBAC check (on the
    auth thread executor, under its deadline), so it must be thread-safe and
    fast. It should answer from memory, or bound its own latency well below
    that deadline: a call that overruns it fails the request with a
    retryable 503 and keeps an auth executor thread busy until it returns.
    The RBAC check and the scheduling of the request share its answers.
    Anything but True, including an exception, refuses the route; an
    exception while deciding whether a workspace-independent request skips
    the workspace check keeps that check. Pass None to unregister.
    """
    global _permission_authorizer
    _permission_authorizer = authorizer
    # Which routes are workspace-independent depends on it.
    permission_service._workspace_independent_cache = {}  # pylint: disable=protected-access


# Singleton instance of PermissionService for other modules to use.
permission_service = PermissionService()


def is_admin(user_id: str) -> bool:
    """Whether `user_id` holds exactly the admin role.

    An unknown role or a failed lookup is not admin.
    """
    try:
        roles = permission_service.get_user_roles(user_id)
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(f'Failed to look up roles of {user_id}; '
                       f'treating as non-admin: {e}')
        return False
    return roles == [rbac.RoleName.ADMIN.value]


def caller_is_admin() -> bool:
    """Whether the user behind the current request is an admin.

    Off the API server the request was authorized on the server already. So
    was a request to a jobs or serve controller's own API server: the job was
    checked when it was submitted, and that server only knows default roles.
    That server copies its env from the controller process that started it,
    which has one of the controller variables below; the main API server never
    does, and a client cannot send them. Consolidated controller processes
    have them too, so they must keep reaching these checks via the main
    server, never in-process.
    """
    if os.getenv(constants.ENV_VAR_IS_SKYPILOT_SERVER) is None:
        return True
    # Presence, not value: a jobs controller sets the serve one to 'false'.
    if (os.getenv(constants.OVERRIDE_CONSOLIDATION_MODE) is not None or
            os.getenv(constants.IS_SKYPILOT_SERVE_CONTROLLER) is not None):
        return True
    return is_admin(common_utils.get_current_user().id)


def seed_new_user_role(user_id: str,
                       role: Optional[str] = None,
                       bootstrap_admin: bool = False,
                       lock_timeout: Optional[float] = None,
                       existing_user_only: bool = False) -> None:
    """Reload config, then set up policies for a newly-created user.

    Assigns `role` (when omitted, the default role for the user's type; see
    `rbac.get_default_role`) and grants any private-workspace access that the
    config's `allowed_users` lists owe this user (see
    `resync_workspace_policies_for_new_user` for why this can only happen once
    the user record exists).

    Refreshes the in-memory config first so a runtime change to
    `rbac.default_role` or `workspaces` is honored without a server restart:
    the main API-server process (auth middlewares, sync handlers) bypasses the
    executor's per-request config reload. `add_user_if_not_exists` is a no-op if
    the user already has a role.

    `bootstrap_admin` (only with the default role, and only while
    `rbac.default_role` is unset) makes the user admin when no human admin
    exists yet; see `add_user_if_not_exists`.

    `lock_timeout` bounds every lock wait in here together, at most
    `POLICY_UPDATE_LOCK_TIMEOUT_SECONDS`. Only the role write fails on it, with
    `exceptions.PolicyLockTimeoutError`; the config reload degrades as it does
    on its own timeout, and a workspace grant that does not finish in time is
    queued to finish off the request.

    `existing_user_only` skips the seed if the users row is gone once the
    policy lock is held. For the off-request repair, whose user may be deleted
    while it waits for the lock.

    Blocking (config file/DB read + policy lock). Async callers MUST offload it
    via `asyncio.to_thread` so it does not block the event loop.
    """
    deadline = _deadline(lock_timeout)
    skypilot_config.safe_reload_config(timeout=_time_left(deadline))
    if role is None:
        # Only the executor's unauthenticated path writes a user without a
        # type; a missing row takes the stricter, authenticated default.
        user = global_user_state.get_user(user_id)
        role = rbac.get_default_role(
            authenticated=user is None or user.user_type is not None)
    else:
        bootstrap_admin = False
    if not permission_service.add_user_if_not_exists(
            user_id,
            role,
            bootstrap_admin,
            lock_timeout=_time_left(deadline),
            existing_user_only=existing_user_only):
        return
    # This worker just gave them a role; the loop-side guard should not have to
    # learn that from a repair.
    permission_service.remember_role_seen(user_id)
    try:
        permission_service.resync_workspace_policies_for_new_user(
            user_id, lock_timeout=_time_left(deadline))
    except Exception as e:  # pylint: disable=broad-except
        # Don't fail the user's first request over a transient grant
        # failure (lock timeout, DB error).
        if deadline is not None:
            # The grant had only what the role write left of the budget. The
            # zero-accessible-workspaces retry in
            # `workspaces.core.resolve_workspace_for_user` misses anyone who
            # can reach another workspace, so finish it with default waits.
            logger.warning('Granting private-workspace access for new user '
                           f'{user_id} did not finish in time; queueing it: '
                           f'{common_utils.format_exception(e)}')
            permission_service.queue_role_repair(user_id, resync_grants=True)
        else:
            logger.error('Failed to grant private-workspace access for new '
                         f'user {user_id}; will retry on their next workspace '
                         f'resolution: {common_utils.format_exception(e)}')
