"""Global user state, backed by a sqlite database.

Concepts:
- Cluster name: a user-supplied or auto-generated unique name to identify a
  cluster.
- Cluster handle: (non-user facing) an opaque backend handle for us to
  interact with a cluster.
"""
from __future__ import annotations

import asyncio
import contextlib
import enum
import functools
import json
import os
import pickle
import re
import time
import typing
from typing import (Any, Dict, Iterator, List, Literal, Optional, Set, Tuple,
                    Union)
import uuid

from sky import exceptions
from sky import models
from sky import sky_logging
from sky import skypilot_config
from sky.metrics import launch_phases
from sky.metrics import utils as metrics_lib
from sky.skylet import constants
# Alias: ``from __future__ import annotations`` binds the name ``annotations``.
from sky.utils import annotations as annotation_utils
from sky.utils import asyncio_utils
from sky.utils import common_utils
from sky.utils import context_utils
from sky.utils import log_utils
from sky.utils import registry
from sky.utils import status_lib
from sky.utils import yaml_utils
from sky.utils.db import db_utils
from sky.utils.db import retries as db_retries
from sky.utils.db import sqlalchemy_deps

if typing.TYPE_CHECKING:
    import sqlalchemy
    from sqlalchemy import orm
    from sqlalchemy.ext import asyncio as sql_async

    from sky import backends
    from sky import clouds
    from sky.clouds import cloud
    from sky.data import Storage
else:
    # Non-TYPE_CHECKING path must bind these before use sites below so pylint
    # does not treat the TYPE_CHECKING imports as the only assignment.
    sqlalchemy = None  # type: ignore
    sqlalchemy_exc = None  # type: ignore
    orm = None  # type: ignore
    postgresql = None  # type: ignore
    sqlite = None  # type: ignore
    sql_async = None  # type: ignore
    declarative = None  # type: ignore

logger = sky_logging.init_logger(__name__)

_ENABLED_CLOUDS_KEY_PREFIX = 'enabled_clouds_'
_ALLOWED_CLOUDS_KEY_PREFIX = 'allowed_clouds_'

DEFAULT_CLUSTER_EVENT_RETENTION_HOURS = 30 * 24.0
# Matches the event retentions above so the launch timeline and the events it
# sits alongside expire together by default.
DEFAULT_LAUNCH_ATTEMPT_RETENTION_HOURS = 30 * 24.0
# How long an attempt may stay open before it is treated as abandoned. Well
# past any provision timeout, because a launch can legitimately stay open for
# hours and must not be swept out from under itself.
ABANDONED_LAUNCH_ATTEMPT_HOURS = 24.0
DEBUG_CLUSTER_EVENT_RETENTION_HOURS = 30 * 24.0
TERMINAL_CLUSTER_EVENT_RETENTION_HOURS = 30 * 24.0
# How often the cluster-event retention daemon wakes up. Fixed, and
# deliberately independent of the retention windows above: events become
# eligible for deletion continuously, so the interval decides how much
# work accumulates between passes, not how long events are kept.
CLUSTER_EVENT_DAEMON_INTERVAL_SECONDS = 3600

_UNIQUE_CONSTRAINT_FAILED_ERROR_MSGS = [
    # sqlite
    'UNIQUE constraint failed',
    # postgres
    'duplicate key value violates unique constraint',
]


class ClusterEventType(enum.Enum):
    """Type of cluster event."""
    DEBUG = 'DEBUG'
    """Detailed debugging information from the cloud"""

    STATUS_CHANGE = 'STATUS_CHANGE'
    """Used to denote events that modify cluster status."""

    TERMINAL = 'TERMINAL'
    """Used to denote events that are directly related to
    a cluster's termination."""

    # Progress milestones emitted during a cluster launch
    # (e.g. 'Launching (Kubernetes cluster is autoscaling)',
    # 'Launching (1 pod(s) pending due to Pulling)'). Read for the
    # LAUNCHING-state badge tooltip on the dashboard.
    LAUNCH_PROGRESS = 'LAUNCH_PROGRESS'

    # A boundary of a launch that has been passed, carrying how long the phase
    # it closes took. Kept apart from LAUNCH_PROGRESS above, which is consumed
    # latest-wins as a managed job's `details` column -- "what is this launch
    # waiting on *now*". A row saying a wait has ended is by construction not
    # that, and would sit in that column as a stale answer for the rest of the
    # launch.
    LAUNCH_MILESTONE = 'LAUNCH_MILESTONE'


# Which retention window each event type is swept under.
#
# The sweep is per type -- `cleanup_cluster_events_with_retention` takes one --
# so a type with no entry here is never swept and its rows are retained
# forever. That failure is silent: no error, no red test, just a table that
# grows. Listing the types here rather than as calls in the daemon lets
# `test_every_event_type_has_a_retention_window` assert the mapping covers the
# enum, so the next type added cannot be missed the way LAUNCH_MILESTONE nearly
# was.
#
# Keys are the config option each window is read from; see
# `cluster_event_retention_daemon`.
CLUSTER_EVENT_RETENTION_GROUPS: Dict[str, Tuple['ClusterEventType', ...]] = {
    'cluster_event_retention_hours': (ClusterEventType.STATUS_CHANGE,),
    # Short-lived observability, of no business-record value once the launch is
    # over. LAUNCH_MILESTONE shares the window rather than the meaning: it is a
    # record of a boundary, but only useful for as long as anyone is looking at
    # that launch.
    'cluster_debug_event_retention_hours': (
        ClusterEventType.DEBUG,
        ClusterEventType.LAUNCH_PROGRESS,
        ClusterEventType.LAUNCH_MILESTONE,
    ),
    'cluster_terminal_event_retention_hours': (ClusterEventType.TERMINAL,),
}

# Prefix of the STATUS_CHANGE event reason recorded when a cluster is flipped
# to INIT because a status refresh found it in an abnormal state -- e.g. a node
# terminated/preempted, the ray cluster is unhealthy, or a pod is OOMKilled
# (see backend_utils._refresh_cluster_status). INIT is overloaded: a cluster is
# INIT both while it is actively launching and while it is stuck/broken. The
# dashboard uses this prefix to tell the two apart (actively 'launching' vs
# 'unhealthy') so it can show the underlying problem instead of a misleading
# "LAUNCHING". Keep in sync with the event reason written in backend_utils.
ABNORMAL_STATUS_REASON_PREFIX = 'Cluster is abnormal because'

# What a status refresh records when it removes a cluster whose nodes are gone
# (the suffix of every such event), and the start of the event a user's
# `sky down` / `sky stop` records. A cluster's last event prefers these over a
# later refresh's status events: they say what ended it.
CLUSTER_REMOVED_BY_REFRESH = 'Cluster removed by SkyPilot status refresh.'
# Other removals: a cluster without a YAML file, a failed provision, and the
# line servers wrote for a removal before CLUSTER_REMOVED_BY_REFRESH.
CLUSTER_REMOVED_NO_YAML = (
    'Cluster has no YAML file. Removing the cluster from cache.')
PROVISION_FAILED_PREFIX = 'Provision failed: '
_LEGACY_REMOVAL_PREFIX = 'All nodes terminated'


def user_action_event_prefix(action: str) -> str:
    """'Cluster was terminated by user' / 'Cluster was stopped by user'."""
    return f'Cluster was {action} by user'


def is_unhealthy_init_reason(reason: Optional[str]) -> bool:
    """Whether an INIT cluster's latest event marks it unhealthy.

    Takes the latest STATUS_CHANGE / LAUNCH_PROGRESS reason; anything else
    means the cluster is launching.
    """
    return reason is not None and reason.startswith(
        ABNORMAL_STATUS_REASON_PREFIX)


# Separate from TYPE_CHECKING so mypy keeps the sqlalchemy module imports for
# annotations; runtime overwrites the placeholders from the else branch above.
if sqlalchemy_deps.sqlalchemy_available():
    # Schema lives in global_user_state_db (column 0) to avoid indenting tables.
    # Explicit binds (not globals().update) so mypy/pylint see the names.
    # Keep in sync with global_user_state_db.__all__ (unit-tested).
    # pylint: disable=protected-access
    from sky import global_user_state_db as _gus_db
    sqlalchemy = _gus_db.sqlalchemy
    sqlalchemy_exc = _gus_db.sqlalchemy_exc
    orm = _gus_db.orm
    postgresql = _gus_db.postgresql
    sqlite = _gus_db.sqlite
    sql_async = _gus_db.sql_async
    declarative = _gus_db.declarative
    Base = _gus_db.Base
    config_table = _gus_db.config_table
    user_table = _gus_db.user_table
    cluster_table = _gus_db.cluster_table
    storage_table = _gus_db.storage_table
    volume_table = _gus_db.volume_table
    cluster_history_table = _gus_db.cluster_history_table
    cluster_event_table = _gus_db.cluster_event_table
    UNOBSERVED_ATTEMPT_PREDICATE = _gus_db.UNOBSERVED_ATTEMPT_PREDICATE
    launch_attempt_table = _gus_db.launch_attempt_table
    ssh_key_table = _gus_db.ssh_key_table
    service_account_token_table = _gus_db.service_account_token_table
    cluster_yaml_table = _gus_db.cluster_yaml_table
    system_config_table = _gus_db.system_config_table
    cluster_job_spec_table = _gus_db.cluster_job_spec_table
    MAX_JOB_SPECS_PER_CLUSTER = _gus_db.MAX_JOB_SPECS_PER_CLUSTER
    leader_leases_table = _gus_db.leader_leases_table
    _glob_to_similar = _gus_db._glob_to_similar
    create_table = _gus_db.create_table
    _sqlite_supports_returning = _gus_db._sqlite_supports_returning
    _supports_returning = _gus_db._supports_returning
    _db_manager = _gus_db._db_manager
    initialize_and_get_db = _gus_db.initialize_and_get_db
else:
    # Client-only install: enums/helpers below still import. DB APIs
    # fail with a clear install hint when first used.
    Base = None  # type: ignore  # pylint: disable=invalid-name
    _db_manager = sqlalchemy_deps.UnavailableDatabaseManager()  # type: ignore

    def initialize_and_get_db():  # type: ignore
        sqlalchemy_deps.require_sqlalchemy()


# Server-side bounds on the `users` upsert transaction (on SQLite, see
# `_user_upsert_session`).
#
# The upsert runs on the request authentication path for every request, on
# the API server's bounded auth thread pool, under a client-side deadline
# (`AUTH_DB_TIMEOUT_SECONDS` in `sky.server.auth.db_lookup`; not imported
# here because this module is not server-only). That deadline frees the
# caller but not the thread: a thread that waits on the users row lock, or a
# session that stops talking inside its open transaction, keeps its thread
# and its connection for as long as the database allows. One orphaned
# session holding a single users row then pins every later upsert of that
# row until the pool is exhausted.
#
# The three timeouts are therefore derived from that same deadline, read
# through `db_utils.get_auth_db_timeout_seconds()` (the one place the
# configured value is parsed), as these percentages of it. They MUST stay at
# or below the deadline so the database gives up before (or as) the caller
# does and the thread is released:
# - lock_timeout (78 %) < statement_timeout (80 %), so a row-lock wait
#   reports the distinct "lock not available" error (SQLSTATE 55P03) instead
#   of a generic statement cancel (57014);
# - statement_timeout (80 %) bounds each statement itself, with a little
#   headroom under the deadline for the round trip;
# - idle_in_transaction_session_timeout (100 %) terminates a session that
#   goes quiet inside the transaction (the orphan case), which releases the
#   row lock it holds. The terminated session's own next statement fails:
#   with SQLSTATE 25P03 if the client reads the FATAL, otherwise as a closed
#   connection (the FATAL was sent while nobody was reading).
# At the default 5 s deadline these are 3900 / 4000 / 5000 ms.
#
# `SET LOCAL` is transaction-scoped: it applies to this transaction only and
# resets at COMMIT/ROLLBACK, so it is safe through a transaction-mode
# connection pooler and leaks nothing into later transactions on the same
# server connection.
_USER_UPSERT_LOCK_TIMEOUT_PERCENT = 78
_USER_UPSERT_STATEMENT_TIMEOUT_PERCENT = 80
_USER_UPSERT_IDLE_IN_TRANSACTION_TIMEOUT_PERCENT = 100


def _user_upsert_timeouts_ms() -> Tuple[int, int, int]:
    """The users upsert's server-side timeouts, in whole milliseconds.

    Returns ``(lock_timeout, statement_timeout,
    idle_in_transaction_session_timeout)``, each the corresponding
    percentage of the configured auth deadline (see the note above).
    Computed per call: the deadline lookup is one environment read, which is
    nothing next to the statements it bounds, and it lets tests vary the
    deadline. The read sees the server's own setting only: the variable is
    stripped from client request payloads and from the per-request
    environment overlay (`executor.override_request_env_and_config`) before
    the request worker calls this.

    Raises:
        ValueError: if the configured deadline is not a positive number (see
            `db_utils.get_auth_db_timeout_seconds`), or is so small that the
            three values would not be distinct, ordered, positive integers.
            Postgres treats a timeout of ``0`` as *disabled*, so a rounding
            to zero must never reach the database.
    """
    deadline_ms = db_utils.get_auth_db_timeout_seconds() * 1000
    lock_ms = round(deadline_ms * _USER_UPSERT_LOCK_TIMEOUT_PERCENT / 100)
    statement_ms = round(deadline_ms * _USER_UPSERT_STATEMENT_TIMEOUT_PERCENT /
                         100)
    idle_ms = round(deadline_ms *
                    _USER_UPSERT_IDLE_IN_TRANSACTION_TIMEOUT_PERCENT / 100)
    if not 0 < lock_ms < statement_ms < idle_ms:
        raise ValueError(
            f'{constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS} is too small '
            f'({deadline_ms} ms) to derive distinct server-side timeouts for '
            f'the users upsert (got lock_timeout={lock_ms}ms, '
            f'statement_timeout={statement_ms}ms, '
            f'idle_in_transaction_session_timeout={idle_ms}ms).')
    return lock_ms, statement_ms, idle_ms


def _bound_user_upsert_transaction(session: orm.Session) -> None:
    """Issue the `SET LOCAL` timeouts for the users upsert transaction.

    Must run before any other statement in the session: the Session
    auto-begins its transaction on the first statement, and `SET LOCAL`
    only takes effect inside that transaction. Issued explicitly through
    the Session (not from an engine event hook) so a failure here goes
    through SQLAlchemy's normal error handling and reaches the caller as a
    regular DB error.
    """
    lock_ms, statement_ms, idle_ms = _user_upsert_timeouts_ms()
    for parameter, value_ms in (
        ('lock_timeout', lock_ms),
        ('statement_timeout', statement_ms),
        ('idle_in_transaction_session_timeout', idle_ms),
    ):
        # SET does not accept bind parameters; the values are integers
        # derived from a validated setting, never user input.
        session.execute(
            sqlalchemy.text(f'SET LOCAL {parameter} = \'{value_ms}ms\''))


@contextlib.contextmanager
def _user_upsert_session(
        engine: sqlalchemy.engine.Engine) -> Iterator[orm.Session]:
    """A session for the users upsert, bounded as described above.

    SQLite has no `SET LOCAL`. There the lock_timeout value bounds the
    connection's `PRAGMA busy_timeout` instead. That setting belongs to the
    pooled connection, so the session runs on a connection checked out here,
    which gets its previous value back before it returns to the pool.
    """
    if engine.dialect.name != db_utils.SQLAlchemyDialect.SQLITE.value:
        with orm.Session(engine) as session:
            if (engine.dialect.name ==
                    db_utils.SQLAlchemyDialect.POSTGRESQL.value):
                # First statements of the transaction; see the constants above.
                _bound_user_upsert_transaction(session)
            yield session
        return
    lock_ms, _, _ = _user_upsert_timeouts_ms()
    with engine.connect() as conn:
        # The raw connection, so the PRAGMA neither begins a transaction nor
        # depends on the state of a failed one.
        dbapi_conn = conn.connection.dbapi_connection
        assert dbapi_conn is not None
        previous_ms = dbapi_conn.execute('PRAGMA busy_timeout').fetchone()[0]
        dbapi_conn.execute(f'PRAGMA busy_timeout = {lock_ms}')
        try:
            with orm.Session(bind=conn) as session:
                yield session
        finally:
            dbapi_conn.execute(f'PRAGMA busy_timeout = {previous_ms}')


def set_user_password(user_id: str, password: str) -> bool:
    """Sets an existing user's password hash. Returns False, and creates no
    user, if the user does not exist."""
    engine = _db_manager.get_engine()
    with _user_upsert_session(engine) as session:
        result = session.execute(
            sqlalchemy.update(user_table).where(
                user_table.c.id == user_id).values(password=password))
        session.commit()
        return result.rowcount > 0


def _raise_user_id_conflict(session: orm.Session,
                            user: models.User) -> typing.NoReturn:
    existing_name = session.execute(
        sqlalchemy.select(
            user_table.c.name).where(user_table.c.id == user.id)).scalar()
    session.rollback()
    assert user.name is not None
    raise exceptions.UserIdConflictError(user.id, existing_name, user.name)


def _overwrite_guard(user: models.User, allow_rename: bool,
                     incoming_name: typing.Any) -> typing.Any:
    """WHERE limiting which existing row of the id the upsert may overwrite.

    `kept` in add_or_update_user mirrors this rule; change both together.
    """
    if allow_rename and user.user_type == models.UserType.SYSTEM.value:
        # The server's own rows: always restorable.
        return None
    same_name = user_table.c.name == incoming_name
    if not allow_rename:
        return same_name
    # An unauthenticated client's id may be one a login assigned (`sky api
    # login` saves it), so it may rename only rows no login created.
    return sqlalchemy.or_(same_name, user_table.c.type.is_(None),
                          user_table.c.type == models.UserType.SYSTEM.value)


@metrics_lib.time_me
def add_or_update_user(
    user: models.User,
    allow_duplicate_name: bool = True,
    return_user: bool = False,
    allow_rename: bool = False,
) -> typing.Union[bool, typing.Tuple[bool, models.User]]:
    """Store the mapping from user hash to user name for display purposes.

    Ids of authenticated users are derived from their names, so an existing
    row with a different name is a hash collision, not the same user: it is
    refused unless allow_rename. Rows written by unauthenticated requests may
    carry another name (see allow_rename).
    With allow_rename, a SYSTEM user (the server's own rows) renames any
    row; any other user (the client-supplied identity of an unauthenticated
    request) renames only untyped and SYSTEM rows, and otherwise leaves the
    row as is and gets it back.

    Raises:
        exceptions.UserIdConflictError: the id exists under another name and
            allow_rename is False.

    Returns:
        If return_user=False: bool (whether the user is newly added)
        If return_user=True: Tuple[bool, models.User]
    """
    if user.name is None:
        return (False, user) if return_user else False
    engine = _db_manager.get_engine()
    # Set created_at if not already set
    created_at = user.created_at
    if created_at is None:
        created_at = int(time.time())
    with _user_upsert_session(engine) as session:
        # Check for duplicate names if not allowed (within the same transaction)
        if not allow_duplicate_name:
            existing_user = session.query(user_table).filter(
                user_table.c.name == user.name).first()
            if existing_user is not None:
                return (False, user) if return_user else False

        # Read first: the upsert below locks the row until COMMIT even when
        # nothing changes, which serializes concurrent requests of one user.
        row = session.execute(
            sqlalchemy.select(user_table).where(
                user_table.c.id == user.id)).fetchone()
        system = models.UserType.SYSTEM.value
        # A rename `_overwrite_guard` would refuse also leaves the row as is;
        # mirrors that rule, so change both together.
        kept = (row is not None and allow_rename and
                user.user_type != system and row.name != user.name and
                row.type not in (None, system))
        if row is not None and (
                kept or
            (row.name == user.name and
             (not user.password or row.password == user.password) and
             (not user.user_type or row.type == user.user_type))):
            if return_user:
                return False, models.User(
                    id=row.id,
                    name=row.name,
                    password=row.password,
                    created_at=row.created_at,
                    user_type=row.type,
                    preferred_workspace=row.preferred_workspace,
                )
            return False

        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            # For SQLite, use INSERT OR IGNORE followed by UPDATE to detect new
            # vs existing
            insert_func = sqlite.insert

            # First try INSERT OR IGNORE - this won't fail if user exists
            insert_stmnt = insert_func(user_table).prefix_with(
                'OR IGNORE').values(
                    id=user.id,
                    name=user.name,
                    password=user.password,
                    created_at=created_at,
                    type=user.user_type,
                )
            use_returning = return_user and _sqlite_supports_returning()
            if use_returning:
                insert_stmnt = insert_stmnt.returning(
                    user_table.c.id,
                    user_table.c.name,
                    user_table.c.password,
                    user_table.c.created_at,
                    user_table.c.type,
                    user_table.c.preferred_workspace,
                )
            result = session.execute(insert_stmnt)

            row = None
            if use_returning:
                # With RETURNING, check if we got a row back.
                row = result.fetchone()
                was_inserted = row is not None
            else:
                # Without RETURNING, use rowcount.
                was_inserted = result.rowcount > 0

            if not was_inserted:
                # User existed, so update it (but don't update created_at)
                update_values = {user_table.c.name: user.name}
                if user.password:
                    update_values[user_table.c.password] = user.password
                # Never clear a type: NULL marks a user who was never
                # authenticated (see `permission.seed_new_user_role`).
                if user.user_type:
                    update_values[user_table.c.type] = user.user_type

                update_stmnt = sqlalchemy.update(user_table).where(
                    user_table.c.id == user.id)
                guard = _overwrite_guard(user, allow_rename, user.name)
                if guard is not None:
                    update_stmnt = update_stmnt.where(guard)
                update_stmnt = update_stmnt.values(update_values)
                if use_returning:
                    update_stmnt = update_stmnt.returning(
                        user_table.c.id,
                        user_table.c.name,
                        user_table.c.password,
                        user_table.c.created_at,
                        user_table.c.type,
                        user_table.c.preferred_workspace,
                    )

                result = session.execute(update_stmnt)
                if use_returning:
                    row = result.fetchone()
                    updated = row is not None
                else:
                    updated = result.rowcount > 0
                if not updated and not allow_rename:
                    # Also reached if the row was deleted after the insert.
                    _raise_user_id_conflict(session, user)

            session.commit()

            if return_user:
                if row is None:
                    # row=None means the sqlite used has no RETURNING support,
                    # so we need to do a separate query
                    row = session.query(user_table).filter_by(
                        id=user.id).first()
                updated_user = models.User(
                    id=row.id,
                    name=row.name,
                    password=row.password,
                    created_at=row.created_at,
                    user_type=row.type,
                    preferred_workspace=row.preferred_workspace,
                )
                return was_inserted, updated_user
            else:
                return was_inserted

        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            # For PostgreSQL, use INSERT ... ON CONFLICT with RETURNING to
            # detect insert vs update
            insert_func = postgresql.insert

            insert_stmnt = insert_func(user_table).values(
                id=user.id,
                name=user.name,
                password=user.password,
                created_at=created_at,
                type=user.user_type,
            )

            # Use a sentinel in the RETURNING clause to detect insert vs update
            if user.password:
                set_ = {
                    user_table.c.name: user.name,
                    user_table.c.password: user.password
                }
            else:
                set_ = {user_table.c.name: user.name}
            # Never clear a type; see the SQLite branch.
            if user.user_type:
                set_[user_table.c.type] = user.user_type
            # The WHERE leaves a row it refuses untouched and out of
            # RETURNING.
            upsert_stmnt = insert_stmnt.on_conflict_do_update(
                index_elements=[user_table.c.id],
                set_=set_,
                where=_overwrite_guard(user, allow_rename,
                                       insert_stmnt.excluded.name))
            upsert_stmnt = upsert_stmnt.returning(
                user_table.c.id,
                user_table.c.name,
                user_table.c.password,
                user_table.c.created_at,
                user_table.c.type,
                user_table.c.preferred_workspace,
                # This will be True for INSERT, False for UPDATE
                sqlalchemy.literal_column('(xmax = 0)').label('was_inserted'))

            result = session.execute(upsert_stmnt)
            row = result.fetchone()
            if row is None:
                if not allow_rename:
                    _raise_user_id_conflict(session, user)
                # Left as is: return the stored row.
                row = session.execute(
                    sqlalchemy.select(user_table).where(
                        user_table.c.id == user.id)).fetchone()
                was_inserted = False
            else:
                was_inserted = bool(row.was_inserted)
            session.commit()

            if return_user:
                updated_user = models.User(
                    id=row.id,
                    name=row.name,
                    password=row.password,
                    created_at=row.created_at,
                    user_type=row.type,
                    preferred_workspace=row.preferred_workspace,
                )
                return was_inserted, updated_user
            else:
                return was_inserted
        else:
            raise ValueError('Unsupported database dialect')


@metrics_lib.time_me
def get_user(user_id: str) -> Optional[models.User]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(user_table).filter_by(id=user_id).first()
    if row is None:
        return None
    return models.User(
        id=row.id,
        name=row.name,
        password=row.password,
        created_at=row.created_at,
        user_type=row.type,
        preferred_workspace=row.preferred_workspace,
    )


@metrics_lib.time_me
def get_users(user_ids: Set[str]) -> Dict[str, models.User]:
    engine = _db_manager.get_engine()
    ids = sorted(user_ids)
    rows = []
    with orm.Session(engine) as session:
        # Chunked IN; see _CLUSTER_IN_QUERY_CHUNK_SIZE.
        for offset in range(0, len(ids), _CLUSTER_IN_QUERY_CHUNK_SIZE):
            batch = ids[offset:offset + _CLUSTER_IN_QUERY_CHUNK_SIZE]
            rows.extend(
                session.query(user_table).filter(
                    user_table.c.id.in_(batch)).all())
    return {
        row.id: models.User(
            id=row.id,
            name=row.name,
            password=row.password,
            created_at=row.created_at,
            user_type=row.type,
            preferred_workspace=row.preferred_workspace,
        ) for row in rows
    }


@metrics_lib.time_me
def get_user_by_name(username: str) -> List[models.User]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        rows = session.query(user_table).filter_by(name=username).all()
    if len(rows) == 0:
        return []
    return [
        models.User(
            id=row.id,
            name=row.name,
            password=row.password,
            created_at=row.created_at,
            user_type=row.type,
            preferred_workspace=row.preferred_workspace,
        ) for row in rows
    ]


@metrics_lib.time_me
def get_user_by_name_match(username_match: str) -> List[models.User]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        rows = session.query(user_table).filter(
            user_table.c.name.like(f'%{username_match}%')).all()
    return [
        models.User(
            id=row.id,
            name=row.name,
            created_at=row.created_at,
            user_type=row.type,
            preferred_workspace=row.preferred_workspace,
        ) for row in rows
    ]


@metrics_lib.time_me
def delete_user(user_id: str) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.query(user_table).filter_by(id=user_id).delete()
        session.commit()


@metrics_lib.time_me
def get_all_users() -> List[models.User]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        rows = session.query(user_table).all()
    return [
        models.User(
            id=row.id,
            name=row.name,
            password=row.password,
            created_at=row.created_at,
            user_type=row.type,
            preferred_workspace=row.preferred_workspace,
        ) for row in rows
    ]


@db_retries.retry
@metrics_lib.time_me
def set_user_preferred_workspace(user_id: str,
                                 workspace: Optional[str]) -> bool:
    """Sets (or clears with None) the user's preferred workspace.

    This is the raw DB write; RBAC validation that the user has access to the
    target workspace MUST be done by the caller in sky/workspaces/ before
    invoking this. Returns True if a row was updated, False if the user_id
    does not exist.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        result = session.execute(
            sqlalchemy.update(user_table).where(
                user_table.c.id == user_id).values(
                    preferred_workspace=workspace))
        session.commit()
        return result.rowcount > 0


class ClusterSnapshot(typing.NamedTuple):
    """The part of a cluster record that a conditional write relies on.

    Every launch, stop and teardown of a cluster changes one of the fields.
    """
    cluster_hash: Optional[str]
    status: status_lib.ClusterStatus
    launched_at: Optional[int]

    @classmethod
    def from_record(cls, record: Dict[str, Any]) -> 'ClusterSnapshot':
        return cls(cluster_hash=record['cluster_hash'],
                   status=record['status'],
                   launched_at=record['launched_at'])


def _cluster_filter(cluster_name: str,
                    expected: Optional[ClusterSnapshot]) -> Dict[str, Any]:
    """filter_by() arguments for the row, if it still matches `expected`."""
    if expected is None:
        return {'name': cluster_name}
    return {
        'name': cluster_name,
        'cluster_hash': expected.cluster_hash,
        'status': expected.status.value,
        'launched_at': expected.launched_at,
    }


def _cluster_changed_error(
        cluster_name: str,
        expected: ClusterSnapshot) -> exceptions.ClusterRecordChangedError:
    return exceptions.ClusterRecordChangedError(
        f'Cluster {cluster_name!r} is no longer in the expected state: '
        f'{expected}.')


def _lock_unchanged_cluster(session: 'orm.Session', cluster_name: str,
                            expected: Optional[ClusterSnapshot]) -> None:
    """Raises ClusterRecordChangedError if the row differs from `expected`.

    On Postgres the row stays locked until the transaction ends. SQLite has no
    row locks, so a write to the row must also use _cluster_filter().
    """
    if expected is None:
        return
    row = session.query(cluster_table.c.name).filter_by(
        **_cluster_filter(cluster_name, expected)).with_for_update().first()
    if row is None:
        raise _cluster_changed_error(cluster_name, expected)


@metrics_lib.time_me
def check_cluster_unchanged(cluster_name: str,
                            expected: ClusterSnapshot) -> None:
    """Raises ClusterRecordChangedError if the record is not `expected`."""
    with orm.Session(_db_manager.get_engine()) as session:
        _lock_unchanged_cluster(session, cluster_name, expected)


@metrics_lib.time_me
def add_or_update_cluster(cluster_name: str,
                          cluster_handle: 'backends.ResourceHandle',
                          requested_resources: Optional[Set[Any]],
                          ready: bool,
                          is_launch: bool = True,
                          config_hash: Optional[str] = None,
                          task_config: Optional[Dict[str, Any]] = None,
                          is_managed: bool = False,
                          provision_log_path: Optional[str] = None,
                          existing_cluster_hash: Optional[str] = None,
                          expected: Optional[ClusterSnapshot] = None):
    """Adds or updates cluster_name -> cluster_handle mapping.

    Args:
        cluster_name: Name of the cluster.
        cluster_handle: backends.ResourceHandle of the cluster.
        requested_resources: Resources requested for cluster.
        ready: Whether the cluster is ready to use. If False, the cluster will
            be marked as INIT, otherwise it will be marked as UP.
        is_launch: if the cluster is firstly launched. If True, the launched_at
            and last_use will be updated. Otherwise, use the old value.
        config_hash: Configuration hash for the cluster.
        task_config: The config of the task being launched.
        is_managed: Whether the cluster is launched by the
            controller.
        provision_log_path: Absolute path to provision.log, if available.
        existing_cluster_hash: If specified, the cluster will be updated
            only if the cluster_hash matches. If a cluster does not exist,
            it will not be inserted and an error will be raised.
        expected: If specified, the cluster will be updated only if its record
            still matches. Otherwise ClusterRecordChangedError is raised.
    """
    engine = _db_manager.get_engine()

    # FIXME: launched_at will be changed when `sky launch -c` is called.
    handle = pickle.dumps(cluster_handle)
    cluster_launched_at = int(time.time()) if is_launch else None
    last_use = common_utils.get_current_command() if is_launch else None
    status = status_lib.ClusterStatus.INIT
    if ready:
        status = status_lib.ClusterStatus.UP
    status_updated_at = int(time.time())

    # Extract cloud/region/zone from launched_resources for efficient filtering
    cloud = None
    region = None
    zone = None
    if hasattr(cluster_handle, 'launched_resources'):
        lr = cluster_handle.launched_resources
        if lr is not None:
            cloud = str(lr.cloud) if getattr(lr, 'cloud', None) else None
            region = str(lr.region) if getattr(lr, 'region', None) else None
            zone = str(lr.zone) if getattr(lr, 'zone', None) else None

    # Extract node_names from cached_cluster_info and merge with lineage.
    # Also opportunistically compute cloud-provider instance console URLs for
    # the dashboard's External Links section (mirrors the managed-job flow in
    # sky/jobs/recovery_strategy.py).
    current_names = None
    instance_links: Optional[Dict[str, str]] = None
    if hasattr(cluster_handle, 'cached_cluster_info'):
        ci = cluster_handle.cached_cluster_info
        if ci is not None:
            current_names = ci.get_node_names()
            if ready:
                # Lazy import: sky.utils.instance_links pulls in
                # sky.provision.common which transitively imports
                # sky.global_user_state during cold start, so a top-level
                # import here would deadlock.
                # pylint: disable-next=import-outside-toplevel
                from sky.utils import instance_links as instance_links_utils
                try:
                    # Instances are tagged with the name on the cloud, which
                    # differs from the display name when it is truncated.
                    generated = instance_links_utils.generate_instance_links(
                        ci,
                        getattr(cluster_handle, 'cluster_name_on_cloud',
                                cluster_name))
                    if generated:
                        instance_links = generated
                except Exception as e:  # pylint: disable=broad-except
                    # Never fail a launch because instance-link generation
                    # tripped over a missing field on the cluster info.
                    logger.debug(f'Failed to generate instance links for '
                                 f'cluster {cluster_name}: {e}')

    # TODO (sumanth): Cluster history table will have multiple entries
    # when the cluster failover through multiple regions (one entry per region).
    # It can be more inaccurate for the multi-node cluster
    # as the failover can have the nodes partially UP.
    cluster_hash = _get_hash_for_existing_cluster(cluster_name) or str(
        uuid.uuid4())
    usage_intervals = _get_cluster_usage_intervals(cluster_hash)

    # first time a cluster is being launched
    if not usage_intervals:
        usage_intervals = []

    # if this is the cluster init or we are starting after a stop
    if not usage_intervals or usage_intervals[-1][-1] is not None:
        if cluster_launched_at is None:
            # This could happen when the cluster is restarted manually on the
            # cloud console. In this case, we will use the current time as the
            # cluster launched time.
            # TODO(zhwu): We should use the time when the cluster is restarted
            # to be more accurate.
            cluster_launched_at = int(time.time())
        usage_intervals.append((cluster_launched_at, None))

    user_hash = common_utils.get_current_user().id
    active_workspace = skypilot_config.get_active_workspace()
    history_workspace = active_workspace
    history_hash = user_hash

    conditional_values: Dict[str, Any] = {}
    if is_launch:
        conditional_values.update({
            'launched_at': cluster_launched_at,
            'last_use': last_use
        })

    if int(ready) == 1:
        conditional_values.update({
            'cluster_ever_up': 1,
        })

    if config_hash is not None:
        conditional_values.update({
            'config_hash': config_hash,
        })

    with orm.Session(engine) as session:
        # with_for_update() locks the row until commit() or rollback()
        # is called, or until the code escapes the with block.
        cluster_row = session.query(cluster_table).filter_by(
            name=cluster_name).with_for_update().first()

        # Merge current node names into existing lineage
        existing_node_names = (cluster_row.node_names if cluster_row else None)
        node_names = common_utils.merge_node_names_lineage(
            existing_node_names, current_names)

        if (not cluster_row or
                cluster_row.status == status_lib.ClusterStatus.STOPPED.value):
            conditional_values.update({
                'autostop': -1,
                'to_down': 0,
            })
        if not cluster_row or not cluster_row.user_hash:
            conditional_values.update({
                'user_hash': user_hash,
            })
        if not cluster_row or not cluster_row.workspace:
            conditional_values.update({
                'workspace': active_workspace,
            })
        if is_launch and (cluster_row is None or cluster_row.status !=
                          status_lib.ClusterStatus.UP.value):
            conditional_values.update({
                'last_creation_yaml': yaml_utils.dump_yaml_str(task_config)
                                      if task_config else None,
                'last_creation_command': last_use,
            })
        if provision_log_path is not None:
            conditional_values.update({
                'provision_log_path': provision_log_path,
            })

        # Merge newly generated instance links with any existing links so
        # repeated launches (e.g., post-stop start) don't clobber prior entries.
        if instance_links:
            existing_links = (cluster_row.links
                              if cluster_row is not None else None) or {}
            merged_links: Dict[str, str] = {}
            if isinstance(existing_links, dict):
                merged_links.update(existing_links)
            merged_links.update(instance_links)
            conditional_values.update({
                'links': merged_links,
            })

        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            session.rollback()
            raise ValueError('Unsupported database dialect')

        if existing_cluster_hash is not None or expected is not None:
            row_filter = _cluster_filter(cluster_name, expected)
            if expected is not None and expected.cluster_hash is None:
                # Rows from before the column existed have no hash; the history
                # written below is keyed by it.
                conditional_values['cluster_hash'] = cluster_hash
            if existing_cluster_hash is not None:
                row_filter['cluster_hash'] = existing_cluster_hash
            count = session.query(cluster_table).filter_by(**row_filter).update(
                {
                    **conditional_values,
                    cluster_table.c.handle: handle,
                    cluster_table.c.status: status.value,
                    cluster_table.c.status_updated_at: status_updated_at,
                    cluster_table.c.cloud: cloud,
                    cluster_table.c.region: region,
                    cluster_table.c.zone: zone,
                    cluster_table.c.node_names: node_names,
                })
            assert count <= 1
            if count == 0:
                if expected is not None:
                    raise _cluster_changed_error(cluster_name, expected)
                raise ValueError(f'Cluster {cluster_name} with hash '
                                 f'{existing_cluster_hash} not found.')
        else:
            insert_stmnt = insert_func(cluster_table).values(
                name=cluster_name,
                **conditional_values,
                handle=handle,
                status=status.value,
                # set metadata to server default ('{}')
                # set owner to server default (null)
                cluster_hash=cluster_hash,
                # set storage_mounts_metadata to server default (null)
                status_updated_at=status_updated_at,
                is_managed=int(is_managed),
                cloud=cloud,
                region=region,
                zone=zone,
                node_names=node_names,
            )
            insert_or_update_stmt = insert_stmnt.on_conflict_do_update(
                index_elements=[cluster_table.c.name],
                set_={
                    **conditional_values,
                    cluster_table.c.handle: handle,
                    cluster_table.c.status: status.value,
                    # do not update metadata value
                    # do not update owner value
                    cluster_table.c.cluster_hash: cluster_hash,
                    # do not update storage_mounts_metadata
                    cluster_table.c.status_updated_at: status_updated_at,
                    # do not update user_hash
                    cluster_table.c.cloud: cloud,
                    cluster_table.c.region: region,
                    cluster_table.c.zone: zone,
                    cluster_table.c.node_names: node_names,
                })
            session.execute(insert_or_update_stmt)

        # Modify cluster history table
        launched_nodes = getattr(cluster_handle, 'launched_nodes', None)
        launched_resources = getattr(cluster_handle, 'launched_resources', None)
        if cluster_row and cluster_row.workspace:
            history_workspace = cluster_row.workspace
        if cluster_row and cluster_row.user_hash:
            history_hash = cluster_row.user_hash
        creation_info = {}
        if conditional_values.get('last_creation_yaml') is not None:
            creation_info = {
                'last_creation_yaml':
                    conditional_values.get('last_creation_yaml'),
                'last_creation_command':
                    conditional_values.get('last_creation_command'),
            }

        # Calculate last_activity_time and launched_at from usage_intervals
        last_activity_time = _get_cluster_last_activity_time(usage_intervals)
        launched_at = _get_cluster_launch_time(usage_intervals)

        insert_stmnt = insert_func(cluster_history_table).values(
            cluster_hash=cluster_hash,
            name=cluster_name,
            num_nodes=launched_nodes,
            requested_resources=pickle.dumps(requested_resources),
            launched_resources=pickle.dumps(launched_resources),
            usage_intervals=pickle.dumps(usage_intervals),
            user_hash=user_hash,
            workspace=history_workspace,
            provision_log_path=provision_log_path,
            last_activity_time=last_activity_time,
            launched_at=launched_at,
            cloud=cloud,
            region=region,
            zone=zone,
            node_names=node_names,
            is_managed=int(is_managed),
            **creation_info,
        )
        do_update_stmt = insert_stmnt.on_conflict_do_update(
            index_elements=[cluster_history_table.c.cluster_hash],
            set_={
                cluster_history_table.c.name: cluster_name,
                cluster_history_table.c.num_nodes: launched_nodes,
                cluster_history_table.c.requested_resources:
                    pickle.dumps(requested_resources),
                cluster_history_table.c.launched_resources:
                    pickle.dumps(launched_resources),
                cluster_history_table.c.usage_intervals:
                    pickle.dumps(usage_intervals),
                cluster_history_table.c.user_hash: history_hash,
                cluster_history_table.c.workspace: history_workspace,
                cluster_history_table.c.provision_log_path: provision_log_path,
                cluster_history_table.c.last_activity_time: last_activity_time,
                cluster_history_table.c.launched_at: launched_at,
                cluster_history_table.c.cloud: cloud,
                cluster_history_table.c.region: region,
                cluster_history_table.c.zone: zone,
                cluster_history_table.c.node_names: node_names,
                # Intentionally do not update is_managed here (mirrors the
                # clusters table above, which only sets it on insert).
                # add_or_update_cluster is called multiple times during a
                # managed-job launch and is_managed defaults to False on
                # subsequent calls; overwriting it would reset the flag to 0
                # and leak managed-job clusters into the history view.
                **creation_info,
            })
        session.execute(do_update_stmt)

        session.commit()


@db_retries.retry
@metrics_lib.time_me
def add_cluster_event(cluster_name: str,
                      new_status: Optional[status_lib.ClusterStatus],
                      reason: str,
                      event_type: ClusterEventType,
                      nop_if_duplicate: bool = False,
                      duplicate_regex: Optional[str] = None,
                      expose_duplicate_error: bool = False,
                      transitioned_at: Optional[int] = None,
                      expected: Optional[ClusterSnapshot] = None) -> None:
    """Add a cluster event.

    Args:
        cluster_name: Name of the cluster.
        new_status: New status of the cluster.
        reason: Reason for the event.
        event_type: Type of the event.
        nop_if_duplicate: If True, do not add the event if it is a duplicate.
        duplicate_regex: If provided, do not add the event if it matches the
            regex. Only used if nop_if_duplicate is True.
        expose_duplicate_error: If True, raise an error if the event is a
            duplicate. Only used if nop_if_duplicate is True.
        transitioned_at: If provided, use this timestamp for the event.
        expected: If provided, raise ClusterRecordChangedError instead of
            adding the event if the cluster record no longer matches.
    """
    engine = _db_manager.get_engine()
    cluster_hash = _get_hash_for_existing_cluster(cluster_name)
    if cluster_hash is None:
        logger.debug(f'Hash for cluster {cluster_name} not found. '
                     'Skipping event.')
        return
    if transitioned_at is None:
        transitioned_at = int(time.time())
    if nop_if_duplicate:
        last_event = get_last_cluster_event(cluster_hash, event_type=event_type)
        if duplicate_regex is not None and last_event is not None:
            if re.search(duplicate_regex, last_event):
                return
        elif last_event == reason:
            return
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            session.rollback()
            raise ValueError('Unsupported database dialect')

        _lock_unchanged_cluster(session, cluster_name, expected)
        last_status = session.query(
            cluster_table.c.status).filter_by(name=cluster_name).scalar()
        try:
            request_id = common_utils.get_current_request_id()
            session.execute(
                insert_func(cluster_event_table).values(
                    cluster_hash=cluster_hash,
                    name=cluster_name,
                    starting_status=last_status,
                    ending_status=new_status.value if new_status else None,
                    reason=reason,
                    transitioned_at=transitioned_at,
                    type=event_type.value,
                    request_id=request_id,
                ))
            session.commit()
        except sqlalchemy.exc.IntegrityError as e:
            for msg in _UNIQUE_CONSTRAINT_FAILED_ERROR_MSGS:
                if msg in str(e):
                    # This can happen if the cluster event is added twice.
                    # We can ignore this error unless the caller requests
                    # to expose the error.
                    if expose_duplicate_error:
                        raise db_utils.UniqueConstraintViolationError(
                            value=reason, message=str(e))
                    else:
                        return
            raise e


def get_last_cluster_event(cluster_hash: str,
                           event_type: ClusterEventType) -> Optional[str]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(cluster_event_table).filter_by(
            cluster_hash=cluster_hash, type=event_type.value).order_by(
                cluster_event_table.c.transitioned_at.desc()).first()
    if row is None:
        return None
    return row.reason


def _last_event_priority(exists: Any, status: Any, launched_at: Any) -> Any:
    """Rank of an event as a cluster's last event; lowest wins, then newest.

    0: TERMINAL. 1: what ended the cluster -- for a cluster no longer in the
    cluster table, the user's `sky down` or a removal (status refresh, failed
    provision); for a STOPPED one, the user's `sky stop` since its last launch.
    A status refresh can run during or after these (teardown refreshes first)
    and write a later status event; that must not replace what ended it.
    2: any other event.

    `exists`, `status` and `launched_at` describe the cluster's row: columns
    of `cluster_table` outer-joined on cluster_hash, or bound values.
    """
    event = cluster_event_table.c
    removed = sqlalchemy.and_(
        sqlalchemy.not_(exists),
        sqlalchemy.or_(
            event.reason.like(f'{user_action_event_prefix("terminated")}%'),
            event.reason.like(f'%{CLUSTER_REMOVED_BY_REFRESH}'),
            event.reason.like(f'{_LEGACY_REMOVAL_PREFIX}%'),
            event.reason.like(f'{PROVISION_FAILED_PREFIX}%'),
            event.reason == CLUSTER_REMOVED_NO_YAML))
    stopped = sqlalchemy.and_(
        status == status_lib.ClusterStatus.STOPPED.value,
        event.reason.like(f'{user_action_event_prefix("stopped")}%'),
        event.transitioned_at >= launched_at)
    return sqlalchemy.case(
        (event.type == ClusterEventType.TERMINAL.value, 0),
        (sqlalchemy.and_(event.type == ClusterEventType.STATUS_CHANGE.value,
                         sqlalchemy.or_(removed, stopped)), 1),
        else_=2)


def get_terminal_or_last_status_change_event(
        cluster_hash: str, status: Optional[str],
        launched_at: Optional[int]) -> Optional[str]:
    """The last event of a cluster in the cluster table.

    `status` and `launched_at` are from the cluster's row; passed in, rather
    than joined, as clusters.cluster_hash has no index.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(cluster_event_table.c.reason).filter(
            cluster_event_table.c.cluster_hash == cluster_hash,
            cluster_event_table.c.type.in_([
                ClusterEventType.TERMINAL.value,
                ClusterEventType.STATUS_CHANGE.value
            ])).order_by(
                _last_event_priority(
                    sqlalchemy.true(),
                    sqlalchemy.literal(status, sqlalchemy.Text),
                    sqlalchemy.literal(launched_at, sqlalchemy.Integer)),
                cluster_event_table.c.transitioned_at.desc()).first()
    if row is None:
        return None
    return row.reason


def _get_last_or_terminal_cluster_event_multiple(
        cluster_hashes: Set[str]) -> Dict[str, str]:
    """Returns the last or terminal cluster event for each cluster."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        # Use ROW_NUMBER to rank events within each cluster_hash, by
        # _last_event_priority() and then by transitioned_at (latest first).
        row_number = sqlalchemy.func.row_number().over(
            partition_by=cluster_event_table.c.cluster_hash,
            order_by=[
                _last_event_priority(cluster_table.c.name.isnot(None),
                                     cluster_table.c.status,
                                     cluster_table.c.launched_at),
                cluster_event_table.c.transitioned_at.desc()
            ]).label('rn')

        # Subquery to get all events with their rank
        ranked_events = session.query(
            cluster_event_table.c.cluster_hash, cluster_event_table.c.reason,
            row_number).outerjoin(
                cluster_table, cluster_table.c.cluster_hash ==
                cluster_event_table.c.cluster_hash).filter(
                    cluster_event_table.c.cluster_hash.in_(cluster_hashes),
                    cluster_event_table.c.type.in_([
                        ClusterEventType.TERMINAL.value,
                        ClusterEventType.STATUS_CHANGE.value,
                    ])).subquery()

        # Select only the top-ranked event for each cluster
        rows = session.query(
            ranked_events.c.cluster_hash,
            ranked_events.c.reason).filter(ranked_events.c.rn == 1).all()

    return {row.cluster_hash: row.reason for row in rows}


def get_last_cluster_event_of_type_multiple(
    cluster_hashes: Set[str],
    event_type: Union[ClusterEventType, List[ClusterEventType]],
) -> Dict[str, str]:
    """Returns the newest event of the given type(s) per cluster_hash.

    ``event_type`` may be a single ClusterEventType or a list; when a list is
    given, the single most-recent event across all listed types is returned per
    cluster (ordered by transitioned_at). Mirrors
    _get_last_or_terminal_cluster_event_multiple but without its TERMINAL-first
    priority ordering. Clusters with no matching event are omitted.
    """
    if not cluster_hashes:
        return {}
    event_types = ([event_type]
                   if isinstance(event_type, ClusterEventType) else event_type)
    type_values = [t.value for t in event_types]
    hashes_list = list(cluster_hashes)
    result: Dict[str, str] = {}
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        # Chunk the IN clause to stay under SQLite's bind-parameter limit;
        # see _CLUSTER_IN_QUERY_CHUNK_SIZE. Each chunk is partitioned by
        # cluster_hash, so ranking per chunk is exact.
        for offset in range(0, len(hashes_list), _CLUSTER_IN_QUERY_CHUNK_SIZE):
            batch = hashes_list[offset:offset + _CLUSTER_IN_QUERY_CHUNK_SIZE]
            row_number = sqlalchemy.func.row_number().over(
                partition_by=cluster_event_table.c.cluster_hash,
                order_by=cluster_event_table.c.transitioned_at.desc()).label(
                    'rn')

            ranked = session.query(
                cluster_event_table.c.cluster_hash,
                cluster_event_table.c.reason,
                row_number,
            ).filter(
                cluster_event_table.c.cluster_hash.in_(batch),
                cluster_event_table.c.type.in_(type_values),
            ).subquery()

            rows = session.query(
                ranked.c.cluster_hash,
                ranked.c.reason,
            ).filter(ranked.c.rn == 1).all()
            result.update({row.cluster_hash: row.reason for row in rows})

    return result


def get_last_status_change_times(
        cluster_hashes: Set[str],
        ending_status: status_lib.ClusterStatus) -> Dict[str, int]:
    """Latest STATUS_CHANGE.transitioned_at per cluster for an ending_status.

    Returns a mapping from cluster_hash to the epoch-seconds at which that
    cluster most recently transitioned into ``ending_status``. Clusters
    with no matching STATUS_CHANGE row are omitted.

    Chunks the ``cluster_hash IN (...)`` predicate by
    ``_CLUSTER_IN_QUERY_CHUNK_SIZE`` to stay under SQLite's 999-parameter
    cap (PostgreSQL has no such cap but the chunking is harmless there).
    """
    if not cluster_hashes:
        return {}
    engine = _db_manager.get_engine()
    hashes_list = list(cluster_hashes)
    result: Dict[str, int] = {}
    with orm.Session(engine) as session:
        for offset in range(0, len(hashes_list), _CLUSTER_IN_QUERY_CHUNK_SIZE):
            batch = hashes_list[offset:offset + _CLUSTER_IN_QUERY_CHUNK_SIZE]
            row_number = sqlalchemy.func.row_number().over(
                partition_by=cluster_event_table.c.cluster_hash,
                order_by=cluster_event_table.c.transitioned_at.desc()).label(
                    'rn')

            ranked = session.query(
                cluster_event_table.c.cluster_hash,
                cluster_event_table.c.transitioned_at,
                row_number,
            ).filter(
                cluster_event_table.c.cluster_hash.in_(batch),
                cluster_event_table.c.type ==
                ClusterEventType.STATUS_CHANGE.value,
                cluster_event_table.c.ending_status == ending_status.value,
            ).subquery()

            rows = session.query(
                ranked.c.cluster_hash,
                ranked.c.transitioned_at,
            ).filter(ranked.c.rn == 1).all()

            for row in rows:
                result[row.cluster_hash] = int(row.transitioned_at)
    return result


def cleanup_cluster_events_with_retention(retention_hours: float,
                                          event_type: ClusterEventType) -> None:
    engine = _db_manager.get_engine()
    # Once for events with type STATUS_CHANGE.
    with orm.Session(engine) as session:
        query = session.query(cluster_event_table).filter(
            cluster_event_table.c.transitioned_at <
            time.time() - retention_hours * 3600,
            cluster_event_table.c.type == event_type.value)
        logger.debug(f'Deleting {query.count()} cluster events.')
        query.delete()
        session.commit()


@db_retries.retry
def cleanup_launch_attempts_with_retention(retention_hours: float) -> int:
    """Drop finished launch attempts older than the window.

    Only finished ones: an attempt still in flight has a launch waiting on it,
    and a queue wait can legitimately outlast any sane retention window. Age is
    measured from when the attempt started, which is also what the index is on.

    Returns the number of rows removed.
    """
    cutoff = time.time() - retention_hours * 3600
    hard_cutoff = time.time() - retention_hours * 2 * 3600
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        # Observed attempts go at the window. Unobserved ones are held back:
        # the daemon deliberately leaves them unclaimed while metrics are off
        # or their output would be invisible, and deleting them anyway makes
        # that hold pointless. They are still dropped eventually -- at twice
        # the window -- so a deployment that never turns metrics on does not
        # accumulate them forever.
        #
        # Written as one range plus a test rather than the OR it reads as. The
        # hard cutoff is older than the window, so everything past it is
        # already past the window and the two are equivalent -- but the OR
        # plans as a multi-index union that walks the older range twice, which
        # measured 175ms against 120ms over 200k rows. This runs on the API
        # server's background loop, alongside every other retention sweep, and
        # a blocking statement there delays all of them.
        result = session.execute(launch_attempt_table.delete().where(
            sqlalchemy.and_(
                launch_attempt_table.c.outcome.is_not(None),
                launch_attempt_table.c.provision_start < cutoff,
                sqlalchemy.or_(
                    launch_attempt_table.c.metrics_observed_at.is_not(None),
                    launch_attempt_table.c.provision_start < hard_cutoff,
                ),
            )))
        session.commit()
        return result.rowcount


async def cluster_event_retention_daemon():
    """Garbage collect cluster events periodically."""
    await asyncio_utils.sleep_startup_jitter('cluster event retention daemon')
    while True:
        logger.info('Running cluster event retention daemon...')
        # Use the latest config.
        skypilot_config.reload_config()
        retention_hours = skypilot_config.get_nested(
            ('api_server', 'cluster_event_retention_hours'),
            DEFAULT_CLUSTER_EVENT_RETENTION_HOURS)
        debug_retention_hours = skypilot_config.get_nested(
            ('api_server', 'cluster_debug_event_retention_hours'),
            DEBUG_CLUSTER_EVENT_RETENTION_HOURS)
        terminal_retention_hours = skypilot_config.get_nested(
            ('api_server', 'cluster_terminal_event_retention_hours'),
            TERMINAL_CLUSTER_EVENT_RETENTION_HOURS)
        windows = {
            'cluster_event_retention_hours': retention_hours,
            'cluster_debug_event_retention_hours': debug_retention_hours,
            'cluster_terminal_event_retention_hours': terminal_retention_hours,
        }
        try:
            for option, types in CLUSTER_EVENT_RETENTION_GROUPS.items():
                hours = windows[option]
                if hours < 0:
                    continue
                logger.debug(f'Cleaning up {option} cluster events with '
                             f'retention {hours} hours.')
                for event_type in types:
                    cleanup_cluster_events_with_retention(hours, event_type)
            launch_retention_hours = skypilot_config.get_nested(
                ('api_server', 'launch_attempt_retention_hours'),
                DEFAULT_LAUNCH_ATTEMPT_RETENTION_HOURS)
            if launch_retention_hours >= 0:
                removed = cleanup_launch_attempts_with_retention(
                    launch_retention_hours)
                if removed:
                    logger.debug(
                        f'Removed {removed} expired launch attempt(s).')
        except asyncio.CancelledError:
            logger.info('Cluster event retention daemon cancelled')
            break
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f'Error running cluster event retention daemon: {e}')

        await asyncio.sleep(CLUSTER_EVENT_DAEMON_INTERVAL_SECONDS)


@typing.overload
def get_cluster_events(
    cluster_name: Optional[str],
    cluster_hash: Optional[str],
    event_type: Union[ClusterEventType, List[ClusterEventType]],
    include_timestamps: Literal[False] = False,
    limit: Optional[int] = ...,
) -> List[str]:
    ...


@typing.overload
def get_cluster_events(
    cluster_name: Optional[str],
    cluster_hash: Optional[str],
    event_type: Union[ClusterEventType, List[ClusterEventType]],
    include_timestamps: Literal[True],
    limit: Optional[int] = ...,
) -> List[Dict[str, Union[str, int]]]:
    ...


@typing.overload
def get_cluster_events(
    cluster_name: Optional[str],
    cluster_hash: Optional[str],
    event_type: Union[ClusterEventType, List[ClusterEventType]],
    include_timestamps: bool = ...,
    limit: Optional[int] = ...,
) -> Union[List[str], List[Dict[str, Union[str, int]]]]:
    ...


@db_retries.retry
def get_cluster_events(
    cluster_name: Optional[str],
    cluster_hash: Optional[str],
    event_type: Union[ClusterEventType, List[ClusterEventType]],
    include_timestamps: bool = False,
    limit: Optional[int] = None
) -> Union[List[str], List[Dict[str, Union[str, int]]]]:
    """Returns the cluster events for the cluster.

    Args:
        cluster_name: Name of the cluster. Cannot be specified if cluster_hash
            is specified.
        cluster_hash: Hash of the cluster. Cannot be specified if cluster_name
            is specified.
        event_type: Event type, or a list of event types to include.
        include_timestamps: If True, returns list of dicts with 'reason' and
            'transitioned_at' fields. If False, returns list of reason strings.
        limit: If specified, returns at most this many events (most recent),
            across all the requested event types. If None, returns all events.

    Returns:
        If include_timestamps is False: List of reason strings.
        If include_timestamps is True: List of dicts with 'reason' and
            'transitioned_at' (unix timestamp) fields.
        Events are ordered from oldest to newest.
    """
    engine = _db_manager.get_engine()

    cluster_hash = _resolve_cluster_hash(cluster_hash, cluster_name)
    if cluster_hash is None:
        raise ValueError(f'Hash for cluster {cluster_name} not found.')

    event_types = ([event_type]
                   if isinstance(event_type, ClusterEventType) else event_type)
    type_filter = cluster_event_table.c.type.in_(
        [et.value for et in event_types])

    with orm.Session(engine) as session:
        if limit is not None:
            # To get the most recent N events in ASC order, we use a subquery:
            # 1. Get most recent N events (ORDER BY DESC LIMIT N)
            # 2. Re-order them by ASC
            subquery = session.query(cluster_event_table).filter(
                cluster_event_table.c.cluster_hash == cluster_hash,
                type_filter).order_by(
                    cluster_event_table.c.transitioned_at.desc()).limit(
                        limit).subquery()
            rows = session.query(subquery).order_by(
                subquery.c.transitioned_at.asc()).all()
        else:
            rows = session.query(cluster_event_table).filter(
                cluster_event_table.c.cluster_hash == cluster_hash,
                type_filter).order_by(
                    cluster_event_table.c.transitioned_at.asc()).all()

    if include_timestamps:
        return [{
            'reason': row.reason,
            'transitioned_at': row.transitioned_at
        } for row in rows]
    return [row.reason for row in rows]


@db_retries.retry
def get_latest_cluster_events(
    cluster_names: List[str],
    event_types: List[ClusterEventType],
) -> Dict[str, Tuple[str, int]]:
    """{cluster_name: (reason, transitioned_at)} of the newest matching event.

    Looks up by the persisted ``name`` column (like get_cluster_events_by_name)
    in a single query, so callers can annotate many clusters without a
    per-cluster round trip. Clusters with no matching event are omitted; the
    timestamp lets a caller ignore events left by an earlier attempt on a
    reused cluster name.
    """
    if not cluster_names or not event_types:
        return {}
    engine = _db_manager.get_engine()
    type_values = [event_type.value for event_type in event_types]
    events: Dict[str, Tuple[str, int]] = {}
    names_list = list(cluster_names)
    with orm.Session(engine) as session:
        # Chunked for the same reason as every other name/hash IN query in
        # this module: SQLite caps a statement at 999 bound parameters, and a
        # deployment with that many clusters provisioning at once would
        # otherwise raise -- which the caller swallows, so *every* cluster
        # would lose its launch reason rather than the excess.
        for offset in range(0, len(names_list), _CLUSTER_IN_QUERY_CHUNK_SIZE):
            batch = names_list[offset:offset + _CLUSTER_IN_QUERY_CHUNK_SIZE]
            # Latest transitioned_at per cluster in SQL, so the read does not
            # grow with a cluster's event history.
            latest = session.query(
                cluster_event_table.c.name.label('name'),
                sqlalchemy.func.max(
                    cluster_event_table.c.transitioned_at).label('latest_at'),
            ).filter(
                cluster_event_table.c.name.in_(batch),
                cluster_event_table.c.type.in_(type_values),
            ).group_by(cluster_event_table.c.name).subquery()
            rows = session.query(
                cluster_event_table.c.name,
                cluster_event_table.c.reason,
                cluster_event_table.c.transitioned_at,
            ).join(
                latest,
                sqlalchemy.and_(
                    cluster_event_table.c.name == latest.c.name,
                    cluster_event_table.c.transitioned_at == latest.c.latest_at,
                ),
            ).filter(cluster_event_table.c.type.in_(type_values)).order_by(
                cluster_event_table.c.transitioned_at.desc(),
                # transitioned_at is whole seconds and the table has no
                # insertion order to fall back on, so a second key is what
                # makes the answer stable instead of whatever the database
                # happened to return. Which row of a tied pair it prefers is
                # arbitrary: text ordering is the database's collation, and
                # the same two rows sort the other way round under a locale
                # collation than under SQLite's binary one. No caller may
                # rely on the direction -- writers whose rows must not be
                # confused for each other must not share a second.
                cluster_event_table.c.reason.desc(),
            ).all()
            for name, reason, transitioned_at in rows:
                if name not in events and reason:
                    events[name] = (reason, transitioned_at)
    return events


@db_retries.retry
def get_cluster_events_by_name(
    cluster_name: str,
    event_types: List[ClusterEventType],
    limit: Optional[int] = None,
) -> List[Dict[str, Union[str, int]]]:
    """Returns cluster events looked up by the persisted cluster name.

    Unlike get_cluster_events, this filters on the cluster_events ``name``
    column directly instead of resolving the name to a hash via the clusters
    table. This means events remain queryable after the cluster row (and its
    name->hash mapping) has been removed on teardown, which matters for
    finished managed jobs whose clusters have already been torn down.

    Args:
        cluster_name: Name of the cluster.
        event_types: Event types to include.
        limit: If specified, returns at most this many events (most recent),
            across all the requested event types.

    Returns:
        List of dicts with 'reason' and 'transitioned_at' (unix timestamp)
        fields, ordered from newest to oldest.
    """
    if not event_types:
        return []
    engine = _db_manager.get_engine()
    type_values = [event_type.value for event_type in event_types]
    with orm.Session(engine) as session:
        query = session.query(
            cluster_event_table.c.reason,
            cluster_event_table.c.transitioned_at,
        ).filter(cluster_event_table.c.name == cluster_name,
                 cluster_event_table.c.type.in_(type_values)).order_by(
                     cluster_event_table.c.transitioned_at.desc())
        if limit is not None:
            query = query.limit(limit)
        rows = query.all()
    return [{
        'reason': row.reason,
        'transitioned_at': row.transitioned_at,
    } for row in rows]


def _get_user_hash_or_current_user(user_hash: Optional[str]) -> str:
    """Returns the user hash or the current user hash, if user_hash is None.

    This is to ensure that the clusters created before the client-server
    architecture (no user hash info previously) are associated with the current
    user.
    """
    if user_hash is not None:
        return user_hash
    return common_utils.get_user_hash()


@metrics_lib.time_me
def update_cluster_handle(cluster_name: str,
                          cluster_handle: 'backends.ResourceHandle',
                          expected: Optional[ClusterSnapshot] = None):
    engine = _db_manager.get_engine()
    handle = pickle.dumps(cluster_handle)

    # Extract current node names and merge with existing lineage
    current_names = None
    if hasattr(cluster_handle, 'cached_cluster_info'):
        ci = cluster_handle.cached_cluster_info
        if ci is not None:
            current_names = ci.get_node_names()

    update_dict: Dict[Any, Any] = {cluster_table.c.handle: handle}

    with orm.Session(engine) as session:
        if current_names is not None:
            row = session.query(cluster_table.c.node_names).filter_by(
                name=cluster_name).with_for_update().first()
            existing_json = row.node_names if row else None
            node_names = common_utils.merge_node_names_lineage(
                existing_json, current_names)
            update_dict[cluster_table.c.node_names] = node_names

        count = session.query(cluster_table).filter_by(
            **_cluster_filter(cluster_name, expected)).update(update_dict)
        if expected is not None and count == 0:
            raise _cluster_changed_error(cluster_name, expected)
        session.commit()


@metrics_lib.time_me
def update_last_use(cluster_name: str):
    """Updates the last used command for the cluster."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.query(cluster_table).filter_by(name=cluster_name).update(
            {cluster_table.c.last_use: common_utils.get_current_command()})
        session.commit()


@db_retries.retry
@metrics_lib.time_me
def remove_cluster(cluster_name: str,
                   terminate: bool,
                   expected: Optional[ClusterSnapshot] = None) -> None:
    """Removes cluster_name mapping.

    If `expected` is specified and the cluster record no longer matches it,
    raises ClusterRecordChangedError and leaves the record as it is.
    """
    engine = _db_manager.get_engine()
    cluster_hash = _get_hash_for_existing_cluster(cluster_name)
    usage_intervals = _get_cluster_usage_intervals(cluster_hash)
    provision_log_path = get_cluster_provision_log_path(cluster_name)

    row_filter = _cluster_filter(cluster_name, expected)
    with orm.Session(engine) as session:
        # Lock the cluster before its history, as add_or_update_cluster() does:
        # the opposite order can deadlock on Postgres.
        cluster_row = session.query(cluster_table.c.handle).filter_by(
            **row_filter).with_for_update().first()
        if cluster_row is None and expected is not None:
            raise _cluster_changed_error(cluster_name, expected)
        # Close the running interval. A closed one ended when the cluster
        # stopped; a stopped cluster does not accrue usage until it starts.
        if usage_intervals and usage_intervals[-1][1] is None:
            assert cluster_hash is not None, cluster_name
            start_time = usage_intervals.pop()[0]
            end_time = int(time.time())
            usage_intervals.append((start_time, end_time))
            _set_cluster_usage_intervals(session, cluster_hash, usage_intervals)
        elif terminate and cluster_hash is not None:
            # Keeps a stopped cluster that was just torn down in history views
            # filtered by recent activity.
            _set_cluster_last_activity_time(session, cluster_hash,
                                            int(time.time()))

        if provision_log_path:
            assert cluster_hash is not None, cluster_name
            session.query(cluster_history_table).filter_by(
                cluster_hash=cluster_hash
            ).filter(
                cluster_history_table.c.provision_log_path.is_(None)
            ).update({
                cluster_history_table.c.provision_log_path: provision_log_path
            })

        if terminate:
            count = session.query(cluster_table).filter_by(
                **row_filter).delete()
            if expected is not None and count == 0:
                raise _cluster_changed_error(cluster_name, expected)
            if cluster_hash is not None:
                session.query(cluster_job_spec_table).filter_by(
                    cluster_hash=cluster_hash).delete()
        else:
            if cluster_row is None:
                return
            handle = pickle.loads(cluster_row.handle)
            # Must invalidate IP list to avoid directly trying to ssh into a
            # stopped VM, which leads to timeout.
            if hasattr(handle, 'stable_internal_external_ips'):
                handle = typing.cast('backends.CloudVmRayResourceHandle',
                                     handle)
                handle.stable_internal_external_ips = None
            current_time = int(time.time())
            count = session.query(cluster_table).filter_by(**row_filter).update(
                {
                    cluster_table.c.handle: pickle.dumps(handle),
                    cluster_table.c.status:
                        status_lib.ClusterStatus.STOPPED.value,
                    cluster_table.c.status_updated_at: current_time
                })
            if expected is not None and count == 0:
                raise _cluster_changed_error(cluster_name, expected)
        session.commit()


@db_retries.retry
@metrics_lib.time_me
def get_handle_from_cluster_name(
        cluster_name: str) -> Optional['backends.ResourceHandle']:
    engine = _db_manager.get_engine()
    assert cluster_name is not None, 'cluster_name cannot be None'
    with orm.Session(engine) as session:
        row = (session.query(
            cluster_table.c.handle).filter_by(name=cluster_name).first())
    if row is None:
        return None
    return pickle.loads(row.handle)


@db_retries.retry
@metrics_lib.time_me
def get_cluster_workspace(cluster_name: str) -> Optional[str]:
    """Returns the workspace a cluster belongs to, or None if no such cluster.

    Selects only the ``workspace`` column so callers doing a permission check
    don't pay the cost of unpickling the handle. A stored NULL (clusters that
    predate the column) is normalized to the default workspace, so a non-None
    return always means "the cluster exists and lives in this workspace".
    """
    engine = _db_manager.get_engine()
    assert cluster_name is not None, 'cluster_name cannot be None'
    with orm.Session(engine) as session:
        row = (session.query(
            cluster_table.c.workspace).filter_by(name=cluster_name).first())
    if row is None:
        return None
    return row.workspace or constants.SKYPILOT_DEFAULT_WORKSPACE


@metrics_lib.time_me
def get_handles_from_cluster_names(
        cluster_names: Set[str]
) -> Dict[str, Optional['backends.ResourceHandle']]:
    # Chunk the IN list to stay under SQLite's SQLITE_MAX_VARIABLE_NUMBER
    # (default 999 on sqlite < 3.32) and avoid huge IN-clause planning on
    # PostgreSQL. See _CLUSTER_IN_QUERY_CHUNK_SIZE for the rationale.
    result: Dict[str, Optional['backends.ResourceHandle']] = {}
    if not cluster_names:
        return result
    engine = _db_manager.get_engine()
    names_list = list(cluster_names)
    with orm.Session(engine) as session:
        for offset in range(0, len(names_list), _CLUSTER_IN_QUERY_CHUNK_SIZE):
            batch = names_list[offset:offset + _CLUSTER_IN_QUERY_CHUNK_SIZE]
            rows = session.query(cluster_table.c.name,
                                 cluster_table.c.handle).filter(
                                     cluster_table.c.name.in_(batch)).all()
            for row in rows:
                result[row.name] = (pickle.loads(row.handle)
                                    if row is not None else None)
    return result


@metrics_lib.time_me
def get_cluster_name_to_handle_map(
    is_managed: Optional[bool] = None,
) -> Dict[str, Optional['backends.ResourceHandle']]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        query = session.query(cluster_table.c.name, cluster_table.c.handle)
        if is_managed is not None:
            query = query.filter(cluster_table.c.is_managed == int(is_managed))
        rows = query.all()
    name_to_handle = {}
    for row in rows:
        if row.handle and len(row.handle) > 0:
            name_to_handle[row.name] = pickle.loads(row.handle)
        else:
            name_to_handle[row.name] = None
    return name_to_handle


@metrics_lib.time_me_async
async def get_status_from_cluster_name_async(
        cluster_name: str) -> Optional[status_lib.ClusterStatus]:
    """Get the status of a cluster."""
    engine = await _db_manager.get_async_engine()
    assert cluster_name is not None, 'cluster_name cannot be None'
    async with sql_async.AsyncSession(engine) as session:
        result = await session.execute(
            sqlalchemy.select(cluster_table.c.status).where(
                cluster_table.c.name == cluster_name))
        row = result.first()

        if row is None:
            return None
        return status_lib.ClusterStatus(row[0])


@metrics_lib.time_me
def get_status_from_cluster_name(
        cluster_name: str) -> Optional[status_lib.ClusterStatus]:
    engine = _db_manager.get_engine()
    assert cluster_name is not None, 'cluster_name cannot be None'
    with orm.Session(engine) as session:
        row = session.query(
            cluster_table.c.status).filter_by(name=cluster_name).first()
    if row is None:
        return None
    return status_lib.ClusterStatus[row.status]


@metrics_lib.time_me
def get_glob_cluster_names(cluster_name: str,
                           workspaces_filter: Optional[Set[str]] = None,
                           exclude_managed_clusters: bool = False) -> List[str]:
    engine = _db_manager.get_engine()
    assert cluster_name is not None, 'cluster_name cannot be None'
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            query = session.query(cluster_table.c.name).filter(
                cluster_table.c.name.op('GLOB')(cluster_name))
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            query = session.query(cluster_table.c.name).filter(
                cluster_table.c.name.op('SIMILAR TO')(
                    _glob_to_similar(cluster_name)))
        else:
            raise ValueError('Unsupported database dialect')
        if workspaces_filter is not None:
            query = query.filter(
                cluster_table.c.workspace.in_(workspaces_filter))
        if exclude_managed_clusters:
            query = query.filter(cluster_table.c.is_managed == int(False))
        rows = query.all()
    return [row.name for row in rows]


@db_retries.retry
@metrics_lib.time_me
def set_cluster_status(cluster_name: str,
                       status: status_lib.ClusterStatus,
                       expected: Optional[ClusterSnapshot] = None) -> None:
    engine = _db_manager.get_engine()
    current_time = int(time.time())
    with orm.Session(engine) as session:
        count = session.query(cluster_table).filter_by(
            **_cluster_filter(cluster_name, expected)).update({
                cluster_table.c.status: status.value,
                cluster_table.c.status_updated_at: current_time
            })
        session.commit()
    assert count <= 1, count
    if count == 0:
        if expected is not None:
            raise _cluster_changed_error(cluster_name, expected)
        raise ValueError(f'Cluster {cluster_name} not found.')


@metrics_lib.time_me
def set_cluster_autostop_value(cluster_name: str, idle_minutes: int,
                               to_down: bool) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        count = session.query(cluster_table).filter_by(
            name=cluster_name).update({
                cluster_table.c.autostop: idle_minutes,
                cluster_table.c.to_down: int(to_down)
            })
        session.commit()
    assert count <= 1, count
    if count == 0:
        raise ValueError(f'Cluster {cluster_name} not found.')


@metrics_lib.time_me
def get_cluster_launch_time(cluster_name: str) -> Optional[int]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(
            cluster_table.c.launched_at).filter_by(name=cluster_name).first()
    if row is None or row.launched_at is None:
        return None
    return int(row.launched_at)


@metrics_lib.time_me
def get_cluster_info(cluster_name: str) -> Optional[Dict[str, Any]]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(
            cluster_table.c.metadata).filter_by(name=cluster_name).first()
    if row is None or row.metadata is None:
        return None
    return json.loads(row.metadata)


@metrics_lib.time_me
def get_cluster_provision_log_path(cluster_name: str) -> Optional[str]:
    """Returns provision_log_path from clusters table, if recorded."""
    return get_cluster_provision_log_info(cluster_name)[0]


@metrics_lib.time_me
def get_cluster_provision_log_info(
        cluster_name: str) -> Tuple[Optional[str], Optional[str]]:
    """Returns (provision_log_path, workspace) from the clusters table.

    The workspace is None if there is no such cluster; a stored NULL is the
    default workspace.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(cluster_table).filter_by(name=cluster_name).first()
    if row is None:
        return None, None
    return (getattr(row, 'provision_log_path', None), row.workspace or
            constants.SKYPILOT_DEFAULT_WORKSPACE)


@metrics_lib.time_me
def get_all_cluster_provision_log_paths() -> List[str]:
    """Returns the recorded provision_log_path of every existing cluster."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        rows = session.query(cluster_table.c.provision_log_path).all()
    return [row.provision_log_path for row in rows if row.provision_log_path]


@metrics_lib.time_me
def get_cluster_history_provision_log_path(cluster_name: str) -> Optional[str]:
    """Returns provision_log_path from cluster_history for this name.

    If the cluster currently exists, we use its hash. Otherwise, we look up
    historical rows by name and choose the most recent one based on
    usage_intervals.
    """
    return get_cluster_history_provision_log_info(cluster_name)[0]


@metrics_lib.time_me
def get_cluster_history_provision_log_info(
        cluster_name: str) -> Tuple[Optional[str], Optional[str]]:
    """Returns (provision_log_path, workspace) of the same history row.

    The row is the one ``get_cluster_history_provision_log_path`` reads. The
    workspace is None if there is no row; a stored NULL (rows that predate the
    column) is the default workspace.
    """
    row = _get_cluster_history_row(cluster_name)
    if row is None:
        return None, None
    return (getattr(row, 'provision_log_path', None), row.workspace or
            constants.SKYPILOT_DEFAULT_WORKSPACE)


def _get_cluster_history_row(cluster_name: str) -> Optional[Any]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        # Try current cluster first (fast path)
        cluster_hash = _get_hash_for_existing_cluster(cluster_name)
        if cluster_hash is not None:
            row = session.query(cluster_history_table).filter_by(
                cluster_hash=cluster_hash).first()
            if row is not None:
                return row

        # Fallback: search history by name and pick the latest by
        # usage_intervals
        rows = session.query(cluster_history_table).filter_by(
            name=cluster_name).all()
        if not rows:
            return None

        def latest_timestamp(usages_bin) -> int:
            try:
                intervals = pickle.loads(usages_bin)
                # intervals: List[Tuple[int, Optional[int]]]
                if not intervals:
                    return -1
                _, end = intervals[-1]
                return end if end is not None else int(time.time())
            except Exception:  # pylint: disable=broad-except
                return -1

        return max(rows, key=lambda r: latest_timestamp(r.usage_intervals))


@metrics_lib.time_me
def set_cluster_info(cluster_name: str, metadata: Dict[str, Any]) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        count = session.query(cluster_table).filter_by(
            name=cluster_name).update(
                {cluster_table.c.metadata: json.dumps(metadata)})
        session.commit()
    assert count <= 1, count
    if count == 0:
        raise ValueError(f'Cluster {cluster_name} not found.')


@metrics_lib.time_me
def get_cluster_storage_mounts_metadata(
        cluster_name: str) -> Optional[Dict[str, Any]]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = (session.query(cluster_table.c.storage_mounts_metadata).filter_by(
            name=cluster_name).first())
    if row is None or row.storage_mounts_metadata is None:
        return None
    return pickle.loads(row.storage_mounts_metadata)


@metrics_lib.time_me
def set_cluster_storage_mounts_metadata(
        cluster_name: str, storage_mounts_metadata: Dict[str, Any]) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        count = session.query(cluster_table).filter_by(
            name=cluster_name).update({
                cluster_table.c.storage_mounts_metadata:
                    pickle.dumps(storage_mounts_metadata)
            })
        session.commit()
    assert count <= 1, count
    if count == 0:
        raise ValueError(f'Cluster {cluster_name} not found.')


@metrics_lib.time_me
def get_cluster_skylet_ssh_tunnel(cluster_name: str,
                                  owner_id: str) -> Optional[Tuple[int, int]]:
    """Returns owner_id's (port, pid) skylet tunnel entry for the cluster."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(cluster_table.c.skylet_ssh_tunnels).filter_by(
            name=cluster_name).first()
    if row is None:
        return None
    entry = (row.skylet_ssh_tunnels or {}).get(owner_id)
    if entry is None:
        return None
    return tuple(entry)


@metrics_lib.time_me
def set_cluster_skylet_ssh_tunnel(cluster_name: str, owner_id: str,
                                  tunnel: Optional[Tuple[int, int]]) -> None:
    """Sets owner_id's (port, pid) skylet tunnel entry for the cluster, or
    removes it when tunnel is None. Other owners' entries are kept.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(cluster_table.c.skylet_ssh_tunnels).filter_by(
            name=cluster_name).with_for_update().first()
        if row is None:
            raise ValueError(f'Cluster {cluster_name} not found.')
        tunnels = dict(row.skylet_ssh_tunnels or {})
        if tunnel is None:
            tunnels.pop(owner_id, None)
        else:
            tunnels[owner_id] = tunnel
        session.query(cluster_table).filter_by(name=cluster_name).update(
            {cluster_table.c.skylet_ssh_tunnels: tunnels or None})
        session.commit()


@metrics_lib.time_me
def _get_cluster_usage_intervals(
        cluster_hash: Optional[str]
) -> Optional[List[Tuple[int, Optional[int]]]]:
    engine = _db_manager.get_engine()
    if cluster_hash is None:
        return None
    with orm.Session(engine) as session:
        row = session.query(cluster_history_table.c.usage_intervals).filter_by(
            cluster_hash=cluster_hash).first()
    if row is None or row.usage_intervals is None:
        return None
    return pickle.loads(row.usage_intervals)


def _get_cluster_launch_time(
    usage_intervals: Optional[List[Tuple[int,
                                         Optional[int]]]]) -> Optional[int]:
    if usage_intervals is None:
        return None
    return usage_intervals[0][0]


def _get_cluster_duration(
        usage_intervals: Optional[List[Tuple[int, Optional[int]]]]) -> int:
    total_duration = 0

    if usage_intervals is None:
        return total_duration

    for i, (start_time, end_time) in enumerate(usage_intervals):
        # duration from latest start time to time of query
        if start_time is None:
            continue
        if end_time is None:
            assert i == len(usage_intervals) - 1, i
            end_time = int(time.time())
        start_time, end_time = int(start_time), int(end_time)
        total_duration += end_time - start_time
    return total_duration


def _get_cluster_last_activity_time(
    usage_intervals: Optional[List[Tuple[int,
                                         Optional[int]]]]) -> Optional[int]:
    last_activity_time = None
    if usage_intervals:
        last_interval = usage_intervals[-1]
        last_activity_time = (last_interval[1] if last_interval[1] is not None
                              else last_interval[0])
    return last_activity_time


@metrics_lib.time_me
def _set_cluster_usage_intervals(
        session: 'orm.Session', cluster_hash: str,
        usage_intervals: List[Tuple[int, Optional[int]]]) -> None:
    """Updates the cluster's history; the caller commits."""
    # Calculate last_activity_time from usage_intervals
    last_activity_time = _get_cluster_last_activity_time(usage_intervals)

    count = session.query(cluster_history_table).filter_by(
        cluster_hash=cluster_hash).update({
            cluster_history_table.c.usage_intervals:
                pickle.dumps(usage_intervals),
            cluster_history_table.c.last_activity_time: last_activity_time,
        })
    assert count <= 1, count
    if count == 0:
        raise ValueError(f'Cluster hash {cluster_hash} not found.')


def _set_cluster_last_activity_time(session: 'orm.Session', cluster_hash: str,
                                    last_activity_time: int) -> None:
    """Updates the cluster's history; the caller commits."""
    session.query(cluster_history_table).filter_by(
        cluster_hash=cluster_hash).update({
            cluster_history_table.c.last_activity_time: last_activity_time,
        })


@metrics_lib.time_me
def set_owner_identity_for_cluster(cluster_name: str,
                                   owner_identity: Optional[List[str]]) -> None:
    engine = _db_manager.get_engine()
    if owner_identity is None:
        return
    owner_identity_str = json.dumps(owner_identity)
    with orm.Session(engine) as session:
        count = session.query(cluster_table).filter_by(
            name=cluster_name).update(
                {cluster_table.c.owner: owner_identity_str})
        session.commit()
    assert count <= 1, count
    if count == 0:
        raise ValueError(f'Cluster {cluster_name} not found.')


@metrics_lib.time_me
def _get_hash_for_existing_cluster(cluster_name: str) -> Optional[str]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = (session.query(
            cluster_table.c.cluster_hash).filter_by(name=cluster_name).first())
    if row is None or row.cluster_hash is None:
        return None
    return row.cluster_hash


def _resolve_cluster_hash(cluster_hash: Optional[str] = None,
                          cluster_name: Optional[str] = None) -> Optional[str]:
    """Resolve cluster_hash from either cluster_hash or cluster_name.

    Validates that exactly one of cluster_hash or cluster_name is provided,
    then resolves cluster_name to cluster_hash if needed.

    Args:
        cluster_hash: Direct cluster hash, if known.
        cluster_name: Cluster name to resolve to hash.

    Returns:
        The cluster_hash string, or None if cluster_name was provided but
        the cluster doesn't exist.

    Raises:
        ValueError: If both or neither of cluster_hash/cluster_name are
        provided.
    """
    if cluster_hash is not None and cluster_name is not None:
        raise ValueError(f'Cannot specify both cluster_hash ({cluster_hash}) '
                         f'and cluster_name ({cluster_name})')

    if cluster_hash is None and cluster_name is None:
        raise ValueError('Must specify either cluster_hash or cluster_name')

    if cluster_name is not None:
        return _get_hash_for_existing_cluster(cluster_name)

    return cluster_hash


def _history_workspace_expr():
    """Workspace for a history record: history row's, else live cluster's."""
    sqlalchemy_deps.require_sqlalchemy()
    assert cluster_history_table is not None and cluster_table is not None
    return sqlalchemy.func.coalesce(
        sqlalchemy.func.nullif(cluster_history_table.c.workspace, ''),
        cluster_table.c.workspace)


@db_retries.retry
@metrics_lib.time_me
def get_cluster_history_workspace(
        cluster_hash: Optional[str] = None,
        cluster_name: Optional[str] = None
) -> Tuple[Optional[str], Optional[str]]:
    """Returns the cluster's hash and the workspace of its history row.

    Takes exactly one of cluster_hash or cluster_name, as
    `_resolve_cluster_hash` does. The workspace is the one
    `iter_clusters_from_history` reports, or None if the cluster or its
    workspace is not found.
    """
    cluster_hash = _resolve_cluster_hash(cluster_hash, cluster_name)
    if cluster_hash is None:
        return None, None
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        workspace = session.query(_history_workspace_expr()).select_from(
            cluster_history_table.join(
                cluster_table,
                cluster_history_table.c.cluster_hash ==
                cluster_table.c.cluster_hash,
                isouter=True)).filter(cluster_history_table.c.cluster_hash ==
                                      cluster_hash).scalar()
    return cluster_hash, workspace


@metrics_lib.time_me
def get_launched_resources_from_cluster_hash(
        cluster_hash: str) -> Optional[Tuple[int, Any]]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(
            cluster_history_table.c.num_nodes,
            cluster_history_table.c.launched_resources).filter_by(
                cluster_hash=cluster_hash).first()
    if row is None:
        return None
    num_nodes = row.num_nodes
    launched_resources = row.launched_resources

    if num_nodes is None or launched_resources is None:
        return None
    launched_resources = pickle.loads(launched_resources)
    return num_nodes, launched_resources


def _load_owner(record_owner: Optional[str]) -> Optional[List[str]]:
    if record_owner is None:
        return None
    try:
        result = json.loads(record_owner)
        if result is not None and not isinstance(result, list):
            # Backwards compatibility for old records, which were stored as
            # a string instead of a list. It is possible that json.loads
            # will parse the string with all numbers as an int or escape
            # some characters, such as \n, so we need to use the original
            # record_owner.
            return [record_owner]
        return result
    except json.JSONDecodeError:
        # Backwards compatibility for old records, which were stored as
        # a string instead of a list. This will happen when the previous
        # UserId is a string instead of an int.
        return [record_owner]


def _load_storage_mounts_metadata(
    record_storage_mounts_metadata: Optional[bytes]
) -> Optional[Dict[str, 'Storage.StorageMetadata']]:
    if not record_storage_mounts_metadata:
        return None
    return pickle.loads(record_storage_mounts_metadata)


def _latest_init_reasons(rows: List[Any]) -> Dict[str, str]:
    """Newest launch/status-change reason per INIT row, keyed by hash."""
    init_cluster_hashes = {
        row.cluster_hash
        for row in rows
        if status_lib.ClusterStatus[row.status] is status_lib.ClusterStatus.INIT
    }
    return get_last_cluster_event_of_type_multiple(
        init_cluster_hashes,
        [ClusterEventType.STATUS_CHANGE, ClusterEventType.LAUNCH_PROGRESS])


def _shared_record_fields(handle: Any, status: status_lib.ClusterStatus,
                          node_names_json: Optional[str],
                          init_reason: Optional[str]) -> Dict[str, Any]:
    """Record fields every cluster record shape carries.

    Shared by get_clusters, get_cluster_from_name and get_clusters_from_names
    so that a refreshed record (built by get_cluster_from_name) keeps the
    fields a list call returns.
    """
    launched = getattr(handle, 'launched_resources', None)
    priority = launched.priority if launched is not None else None
    # init_kind disambiguates the overloaded INIT state: 'launching'
    # (actively provisioning) vs 'unhealthy' (flipped to INIT by an
    # abnormal-state refresh). See ABNORMAL_STATUS_REASON_PREFIX.
    is_init = status is status_lib.ClusterStatus.INIT
    init_kind = None
    if is_init:
        init_kind = (status_lib.INIT_KIND_UNHEALTHY
                     if is_unhealthy_init_reason(init_reason) else
                     status_lib.INIT_KIND_LAUNCHING)
    return {
        'priority':
            (priority if priority is not None else constants.DEFAULT_PRIORITY),
        'priority_class':
            (launched.priority_class if launched is not None else None),
        'node_names': common_utils.get_display_node_names(node_names_json),
        'init_kind': init_kind,
        'init_status_reason': init_reason if is_init else None,
    }


@db_retries.retry
@metrics_lib.time_me
@context_utils.cancellation_guard
def get_cluster_from_name(
        cluster_name: Optional[str],
        *,
        include_user_info: bool = True,
        summary_response: bool = False) -> Optional[Dict[str, Any]]:
    engine = _db_manager.get_engine()
    query_fields = [
        cluster_table.c.name,
        cluster_table.c.launched_at,
        cluster_table.c.handle,
        cluster_table.c.last_use,
        cluster_table.c.status,
        cluster_table.c.autostop,
        cluster_table.c.to_down,
        cluster_table.c.owner,
        cluster_table.c.metadata,
        cluster_table.c.cluster_hash,
        cluster_table.c.cluster_ever_up,
        cluster_table.c.status_updated_at,
        cluster_table.c.user_hash,
        cluster_table.c.config_hash,
        cluster_table.c.workspace,
        cluster_table.c.is_managed,
        cluster_table.c.node_names,
    ]
    if not summary_response:
        query_fields.extend([
            cluster_table.c.last_creation_yaml,
            cluster_table.c.last_creation_command,
            cluster_table.c.links,
        ])
    with orm.Session(engine) as session:
        query = session.query(*query_fields)
        row = query.filter_by(name=cluster_name).first()
    if row is None:
        return None
    if include_user_info:
        user_hash = _get_user_hash_or_current_user(row.user_hash)
        user = get_user(user_hash)
        user_name = user.name if user is not None else None
    if not summary_response:
        last_event = get_terminal_or_last_status_change_event(
            row.cluster_hash, row.status, row.launched_at)
    handle = pickle.loads(row.handle)
    status = status_lib.ClusterStatus[row.status]
    # TODO: use namedtuple instead of dict
    record = {
        'name': row.name,
        'launched_at': row.launched_at,
        'handle': handle,
        'last_use': row.last_use,
        'status': status,
        'autostop': row.autostop,
        'to_down': bool(row.to_down),
        'owner': _load_owner(row.owner),
        'metadata': json.loads(row.metadata),
        'cluster_hash': row.cluster_hash,
        'cluster_ever_up': bool(row.cluster_ever_up),
        'status_updated_at': row.status_updated_at,
        'workspace': row.workspace,
        'is_managed': bool(row.is_managed),
        'config_hash': row.config_hash,
        **_shared_record_fields(
            handle, status, row.node_names,
            _latest_init_reasons([row]).get(row.cluster_hash)),
    }
    if not summary_response:
        record['last_creation_yaml'] = row.last_creation_yaml
        record['last_creation_command'] = row.last_creation_command
        record['last_event'] = last_event
        record['links'] = row.links if isinstance(row.links, dict) else {}
    if include_user_info:
        record['user_hash'] = user_hash
        record['user_name'] = user_name

    return record


# Bound the IN list per query so we stay under SQLite's
# SQLITE_MAX_VARIABLE_NUMBER (default 999 on sqlite < 3.32, 32766+ on newer
# builds) and avoid pathological IN-clause planning on PostgreSQL. 500 is
# comfortably under both ceilings.
# Module-level so tests can monkeypatch.
_CLUSTER_IN_QUERY_CHUNK_SIZE = 500


@metrics_lib.time_me
def get_clusters_from_names(
    cluster_names: List[str],
    *,
    include_user_info: bool = False,
) -> Dict[str, Optional[Dict[str, Any]]]:
    """Batched ``get_cluster_from_name`` for many cluster names at once.

    Returns records in the same shape as
    ``get_cluster_from_name(summary_response=True)``. The verbose
    ``summary_response=False`` mode is intentionally not exposed here: it
    would also require batching ``get_terminal_or_last_status_change_event``
    (another per-row DB call), which is out of scope for the callers that
    motivated this helper. Use ``get_cluster_from_name`` for those fields.

    Args:
        cluster_names: List of cluster names to look up.
        include_user_info: If True, per-row resolve user_hash → user. This
            re-introduces a per-row DB lookup, so it's off by default.

    Returns:
        Dict mapping ``cluster_name`` to its record, or to ``None`` for
        names that don't exist in the cluster table.
    """
    result: Dict[str,
                 Optional[Dict[str,
                               Any]]] = {name: None for name in cluster_names}
    if not cluster_names:
        return result
    engine = _db_manager.get_engine()
    query_fields = [
        cluster_table.c.name,
        cluster_table.c.launched_at,
        cluster_table.c.handle,
        cluster_table.c.last_use,
        cluster_table.c.status,
        cluster_table.c.autostop,
        cluster_table.c.to_down,
        cluster_table.c.owner,
        cluster_table.c.metadata,
        cluster_table.c.cluster_hash,
        cluster_table.c.cluster_ever_up,
        cluster_table.c.status_updated_at,
        cluster_table.c.user_hash,
        cluster_table.c.config_hash,
        cluster_table.c.workspace,
        cluster_table.c.is_managed,
        cluster_table.c.node_names,
    ]
    rows = []
    with orm.Session(engine) as session:
        for offset in range(0, len(cluster_names),
                            _CLUSTER_IN_QUERY_CHUNK_SIZE):
            batch = cluster_names[offset:offset + _CLUSTER_IN_QUERY_CHUNK_SIZE]
            rows.extend(
                session.query(*query_fields).filter(
                    cluster_table.c.name.in_(batch)).all())
    # Outside the session: this opens its own, and holding two pool
    # connections per call would be wasteful.
    init_reasons = _latest_init_reasons(rows)
    for row in rows:
        handle = pickle.loads(row.handle)
        status = status_lib.ClusterStatus[row.status]
        record: Dict[str, Any] = {
            'name': row.name,
            'launched_at': row.launched_at,
            'handle': handle,
            'last_use': row.last_use,
            'status': status,
            'autostop': row.autostop,
            'to_down': bool(row.to_down),
            'owner': _load_owner(row.owner),
            'metadata': json.loads(row.metadata),
            'cluster_hash': row.cluster_hash,
            'cluster_ever_up': bool(row.cluster_ever_up),
            'status_updated_at': row.status_updated_at,
            'workspace': row.workspace,
            'is_managed': bool(row.is_managed),
            'config_hash': row.config_hash,
            **_shared_record_fields(handle, status, row.node_names,
                                    init_reasons.get(row.cluster_hash)),
        }
        if include_user_info:
            user_hash = _get_user_hash_or_current_user(row.user_hash)
            user = get_user(user_hash)
            record['user_hash'] = user_hash
            record['user_name'] = (user.name if user is not None else None)
        result[row.name] = record
    return result


@metrics_lib.time_me
@context_utils.cancellation_guard
def cluster_with_name_exists(cluster_name: str) -> bool:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(
            cluster_table.c.name).filter_by(name=cluster_name).first()
    if row is None:
        return False
    return True


@metrics_lib.time_me
def get_clusters(
    *,  # keyword only separator
    exclude_managed_clusters: bool = False,
    workspaces_filter: Optional[Set[str]] = None,
    user_hashes_filter: Optional[Set[str]] = None,
    cluster_names: Optional[List[str]] = None,
    summary_response: bool = False,
    limit: Optional[int] = None,
    after: Optional[Tuple[int, str]] = None,
) -> List[Dict[str, Any]]:
    """Get clusters from the database, newest launch first.

    Args:
        exclude_managed_clusters: If True, exclude clusters that have
            is_managed field set to True.
        workspaces_filter: If specified, only include clusters whose
            workspace is in this set. Use workspace names.
        user_hashes_filter: If specified, only include clusters
            that has user_hash field set to one of the values.
        cluster_names: If specified, only include clusters
            that has name field set to one of the values.
        limit: If specified, return at most this many clusters.
        after: If specified, only clusters after this (launched_at, name) in
            the order returned.
    """
    # is a cluster has a null user_hash,
    # we treat it as belonging to the current user.
    current_user_hash = common_utils.get_user_hash()
    engine = _db_manager.get_engine()
    query_fields = [
        cluster_table.c.name,
        cluster_table.c.launched_at,
        cluster_table.c.handle,
        cluster_table.c.status,
        cluster_table.c.autostop,
        cluster_table.c.to_down,
        cluster_table.c.cluster_hash,
        cluster_table.c.cluster_ever_up,
        cluster_table.c.user_hash,
        cluster_table.c.workspace,
        cluster_table.c.node_names,
        user_table.c.name.label('user_name'),
    ]
    if not summary_response:
        query_fields.extend([
            cluster_table.c.last_creation_yaml,
            cluster_table.c.last_creation_command,
            cluster_table.c.config_hash,
            cluster_table.c.owner,
            cluster_table.c.metadata,
            cluster_table.c.last_use,
            cluster_table.c.status_updated_at,
            cluster_table.c.links,
        ])
    if not exclude_managed_clusters:
        query_fields.append(cluster_table.c.is_managed)
    with orm.Session(engine) as session:
        query = session.query(*query_fields).outerjoin(
            user_table, cluster_table.c.user_hash == user_table.c.id)
        if exclude_managed_clusters:
            query = query.filter(cluster_table.c.is_managed == int(False))
        if workspaces_filter is not None:
            query = query.filter(
                cluster_table.c.workspace.in_(workspaces_filter))
        if user_hashes_filter is not None:
            if current_user_hash in user_hashes_filter:
                # backwards compatibility for old clusters.
                # If current_user_hash is in user_hashes_filter, we include
                # clusters that have a null user_hash.
                query = query.filter(
                    (cluster_table.c.user_hash.in_(user_hashes_filter) |
                     (cluster_table.c.user_hash is None)))
            else:
                query = query.filter(
                    cluster_table.c.user_hash.in_(user_hashes_filter))
        if cluster_names is not None:
            query = query.filter(cluster_table.c.name.in_(cluster_names))
        launched_at = sqlalchemy.func.coalesce(cluster_table.c.launched_at, 0)
        if after is not None:
            after_launched_at, after_name = after
            query = query.filter(
                sqlalchemy.or_(
                    launched_at < after_launched_at,
                    sqlalchemy.and_(launched_at == after_launched_at,
                                    cluster_table.c.name > after_name)))
        query = query.order_by(launched_at.desc(), cluster_table.c.name.asc())
        if limit is not None:
            query = query.limit(limit)
        rows = query.all()
    records = []

    # Check if we need to fetch the current user's name,
    # for backwards compatibility, if user_hash is None.
    current_user_name = None
    needs_current_user = any(row.user_hash is None for row in rows)
    if needs_current_user:
        current_user = get_user(current_user_hash)
        current_user_name = (current_user.name
                             if current_user is not None else None)

    # Hoisted: needed by both the new launch-progress fill (any response)
    # and the existing last_event fill (summary_response=False only).
    cluster_hashes = {row.cluster_hash for row in rows}

    # Only fetch launch-progress events for clusters actually in INIT.
    # Keeps the zero-overhead promise for non-INIT callers (e.g. SSH
    # WebSocket validation uses summary_response=True specifically to
    # avoid cluster-event queries on the hot path; see comment near
    # `_get_cluster_and_validate` in server.py). The helper
    # short-circuits on an empty set, so this is a no-op when no INIT
    # clusters are in the result.
    # Newest launch/status-change event per INIT cluster. Its reason both tells
    # an actively-launching cluster apart from one stuck in an abnormal state
    # (see ABNORMAL_STATUS_REASON_PREFIX) and provides the message to display.
    latest_init_event_dict = _latest_init_reasons(rows)

    # get last cluster event for each row
    if not summary_response:
        last_cluster_event_dict = _get_last_or_terminal_cluster_event_multiple(
            cluster_hashes)

    for row in rows:
        handle = pickle.loads(row.handle)
        status = status_lib.ClusterStatus[row.status]
        # TODO: use namedtuple instead of dict
        record = {
            'name': row.name,
            'launched_at': row.launched_at,
            'handle': handle,
            'status': status,
            'autostop': row.autostop,
            'to_down': bool(row.to_down),
            'cluster_hash': row.cluster_hash,
            'cluster_ever_up': bool(row.cluster_ever_up),
            'user_hash': (row.user_hash
                          if row.user_hash is not None else current_user_hash),
            'user_name': (row.user_name
                          if row.user_name is not None else current_user_name),
            'workspace': row.workspace,
            'is_managed': False
                          if exclude_managed_clusters else bool(row.is_managed),
            # Outside the summary_response gate: both the list page and the
            # detail page show the INIT badge/banner.
            **_shared_record_fields(
                handle, status, row.node_names,
                latest_init_event_dict.get(row.cluster_hash)),
        }
        if not summary_response:
            record['last_creation_yaml'] = row.last_creation_yaml
            record['last_creation_command'] = row.last_creation_command
            record['last_event'] = last_cluster_event_dict.get(
                row.cluster_hash, None)
            record['config_hash'] = row.config_hash
            record['links'] = row.links if isinstance(row.links, dict) else {}
            record['owner'] = _load_owner(row.owner)
            record['metadata'] = json.loads(row.metadata)
            record['last_use'] = row.last_use
            record['status_updated_at'] = row.status_updated_at

        records.append(record)
    return records


@metrics_lib.time_me
def get_cluster_names(exclude_managed_clusters: bool = False,) -> List[str]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        query = session.query(cluster_table.c.name)
        if exclude_managed_clusters:
            query = query.filter(cluster_table.c.is_managed == int(False))
        rows = query.all()
    return [row[0] for row in rows]


@metrics_lib.time_me
def get_clusters_from_history(
        days: Optional[int] = None,
        abbreviate_response: bool = False,
        cluster_hashes: Optional[List[str]] = None,
        cluster_names: Optional[List[str]] = None,
        exclude_managed_clusters: bool = False,
        workspaces_filter: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """Get cluster reports from history.

    See iter_clusters_from_history for the arguments.

    Returns:
        List of cluster records with history information, most recently
        launched first.
    """
    return list(
        iter_clusters_from_history(
            days=days,
            abbreviate_response=abbreviate_response,
            cluster_hashes=cluster_hashes,
            cluster_names=cluster_names,
            exclude_managed_clusters=exclude_managed_clusters,
            workspaces_filter=workspaces_filter))


def iter_clusters_from_history(
        days: Optional[int] = None,
        abbreviate_response: bool = False,
        cluster_hashes: Optional[List[str]] = None,
        cluster_names: Optional[List[str]] = None,
        exclude_managed_clusters: bool = False,
        workspaces_filter: Optional[Set[str]] = None
) -> Iterator[Dict[str, Any]]:
    """Yield cluster reports from history, most recently launched first.

    All matching rows are fetched, and their usage intervals unpickled, before
    the first record is yielded. Only a row's launched resources are unpickled
    when its record is yielded, so a caller that consumes the records as they
    come never holds the whole history's Resources objects at once.

    Args:
        days: If specified, only include historical clusters (those not
              currently active) that were last used within the past 'days'
              days. Active clusters are always included regardless of this
              parameter.
        cluster_hashes: If specified, only include clusters whose hash is in
              this list.
        cluster_names: If specified, only include clusters whose name is in
              this list. When both cluster_hashes and cluster_names are
              specified, rows matching either are returned (logical OR).
              Note that a single cluster name can map to multiple history
              records when a name is reused across launches.
        exclude_managed_clusters: If True, exclude clusters launched by a
              controller (managed jobs and services). Rows recorded before the
              is_managed column existed are treated as not managed.
        workspaces_filter: If specified, only include clusters whose
              workspace is in this set. Rows with no recorded workspace are
              excluded.

    Yields:
        Cluster records with history information.
    """
    engine = _db_manager.get_engine()

    current_user_hash = common_utils.get_user_hash()

    # Prepare filtering parameters
    cutoff_time = 0
    if days is not None:
        cutoff_time = int(time.time()) - (days * 24 * 60 * 60)

    # last_creation_yaml / last_creation_command hold the full task YAML and
    # launch command for each history row. In aggregate these are by far the
    # largest columns (a 30-day report can span thousands of clusters), yet
    # only targeted by-hash / by-name lookups (e.g. a single cluster's detail
    # view) actually read them. Bulk reports such as `sky cost-report` and the
    # dashboard history list never use them, so fetch them only for filtered
    # queries to avoid loading every cluster's YAML into memory.
    include_creation_yaml = (not abbreviate_response and
                             (cluster_hashes is not None or
                              cluster_names is not None))

    with orm.Session(engine) as session:
        # Explicitly select columns from both tables to avoid ambiguity.
        selected_columns = [
            cluster_history_table.c.cluster_hash,
            cluster_history_table.c.name,
            cluster_history_table.c.num_nodes,
            cluster_history_table.c.launched_resources,
            cluster_history_table.c.usage_intervals,
            cluster_history_table.c.user_hash,
            cluster_history_table.c.workspace.label('history_workspace'),
            cluster_history_table.c.last_activity_time,
            cluster_history_table.c.launched_at,
            cluster_history_table.c.node_names,
            cluster_table.c.status,
            cluster_table.c.workspace,
        ]
        if include_creation_yaml:
            selected_columns.extend([
                cluster_history_table.c.last_creation_yaml,
                cluster_history_table.c.last_creation_command,
            ])
        query = session.query(*selected_columns)

        query = query.select_from(
            cluster_history_table.join(cluster_table,
                                       cluster_history_table.c.cluster_hash ==
                                       cluster_table.c.cluster_hash,
                                       isouter=True))

        # Only include clusters that are either active (status is not None)
        # or are within the cutoff time (cutoff_time <= last_activity_time).
        # If days is not specified, we include all clusters by setting
        # cutoff_time to 0.
        query = query.filter(
            (cluster_table.c.status.isnot(None) |
             (cluster_history_table.c.last_activity_time >= cutoff_time)))

        # Order by launched_at descending (most recent first)
        query = query.order_by(
            sqlalchemy.desc(cluster_history_table.c.launched_at))

        identifier_filters = []
        if cluster_hashes is not None:
            identifier_filters.append(
                cluster_history_table.c.cluster_hash.in_(cluster_hashes))
        if cluster_names is not None:
            identifier_filters.append(
                cluster_history_table.c.name.in_(cluster_names))
        if identifier_filters:
            query = query.filter(sqlalchemy.or_(*identifier_filters))
        if exclude_managed_clusters:
            # Treat NULL (rows predating the is_managed column) as not managed.
            query = query.filter(
                sqlalchemy.or_(
                    cluster_history_table.c.is_managed.is_(None),
                    cluster_history_table.c.is_managed == int(False)))
        if workspaces_filter is not None:
            # Same fallback as the record's 'workspace' below: the history
            # row's workspace if set, else the live cluster's.
            query = query.filter(
                _history_workspace_expr().in_(workspaces_filter))
        rows = query.all()

    usage_intervals_dict = {}
    row_to_user_hash = {}
    for row in rows:
        row_usage_intervals: List[Tuple[int, Optional[int]]] = []
        if row.usage_intervals:
            try:
                row_usage_intervals = pickle.loads(row.usage_intervals)
            except (pickle.PickleError, AttributeError):
                pass
        usage_intervals_dict[row.cluster_hash] = row_usage_intervals
        user_hash = (row.user_hash
                     if row.user_hash is not None else current_user_hash)
        row_to_user_hash[row.cluster_hash] = user_hash

    user_hashes = set(row_to_user_hash.values())
    user_hash_to_user = get_users(user_hashes)
    cluster_hashes = set(row_to_user_hash.keys())
    last_cluster_event_dict = _get_last_or_terminal_cluster_event_multiple(
        cluster_hashes)

    # Sort by launch time, descending in recency.
    for row in sorted(rows, key=lambda row: -(row.launched_at or 0)):
        user_hash = row_to_user_hash[row.cluster_hash]
        user = user_hash_to_user.get(user_hash, None)
        user_name = user.name if user is not None else None
        last_event = last_cluster_event_dict.get(row.cluster_hash, None)
        launched_at = row.launched_at
        usage_intervals: Optional[List[Tuple[
            int,
            Optional[int]]]] = usage_intervals_dict.get(row.cluster_hash, None)
        duration = _get_cluster_duration(usage_intervals)

        # Parse status
        status = None
        if row.status:
            status = status_lib.ClusterStatus[row.status]

        # Parse launched resources safely
        launched_resources = None
        if row.launched_resources:
            try:
                launched_resources = pickle.loads(row.launched_resources)
            except (pickle.PickleError, AttributeError):
                launched_resources = None

        workspace = (row.history_workspace
                     if row.history_workspace else row.workspace)

        record = {
            'name': row.name,
            'launched_at': launched_at,
            'duration': duration,
            'num_nodes': row.num_nodes,
            'resources': launched_resources,
            'priority': launched_resources.priority
                        if launched_resources is not None else None,
            'priority_class': launched_resources.priority_class
                              if launched_resources is not None else None,
            'cluster_hash': row.cluster_hash,
            'usage_intervals': usage_intervals,
            'status': status,
            'user_hash': user_hash,
            'user_name': user_name,
            'workspace': workspace,
            'last_event': last_event,
            'node_names': common_utils.get_display_node_names(row.node_names),
        }
        if include_creation_yaml:
            record['last_creation_yaml'] = row.last_creation_yaml
            record['last_creation_command'] = row.last_creation_command
        elif not abbreviate_response:
            # Preserve the dict schema for non-abbreviated callers: these keys
            # were always present (possibly None) before we stopped fetching
            # the heavy columns on bulk paths. The columns were not selected
            # here, so this is None at zero memory cost.
            record['last_creation_yaml'] = None
            record['last_creation_command'] = None

        yield record


@metrics_lib.time_me
def get_cluster_names_start_with(
        starts_with: str,
        workspaces_filter: Optional[Set[str]] = None) -> List[str]:
    """``workspaces_filter``: None means every workspace."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        query = session.query(cluster_table.c.name).filter(
            cluster_table.c.name.like(f'{starts_with}%'))
        if workspaces_filter is not None:
            query = query.filter(
                cluster_table.c.workspace.in_(list(workspaces_filter)))
        rows = query.all()
    return [row[0] for row in rows]


@metrics_lib.time_me
def get_cached_enabled_clouds(cloud_capability: 'cloud.CloudCapability',
                              workspace: str) -> List['clouds.Cloud']:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(config_table).filter_by(
            key=_get_enabled_clouds_key(cloud_capability, workspace)).first()
    return _parse_enabled_clouds(row.value if row else None)


@metrics_lib.time_me
def get_cached_enabled_clouds_batch(
        cloud_capability: 'cloud.CloudCapability',
        workspaces: List[str]) -> Dict[str, List['clouds.Cloud']]:
    """Same as `get_cached_enabled_clouds`, for many workspaces in one query."""
    # Resolve the per-user key suffix once: it reads the whole config.
    suffix = _config_key_user_suffix()
    key_to_workspace = {
        _ENABLED_CLOUDS_KEY_PREFIX + ws + '_' + cloud_capability.value + suffix:
        ws for ws in workspaces
    }
    values: Dict[str, Optional[str]] = {}
    if key_to_workspace:
        engine = _db_manager.get_engine()
        with orm.Session(engine) as session:
            rows = session.query(config_table).filter(
                config_table.c.key.in_(list(key_to_workspace))).all()
        values = {key_to_workspace[row.key]: row.value for row in rows}
    return {ws: _parse_enabled_clouds(values.get(ws)) for ws in workspaces}


def _parse_enabled_clouds(value: Optional[str]) -> List['clouds.Cloud']:
    ret = json.loads(value) if value else []
    enabled_clouds: List['clouds.Cloud'] = []
    for c in ret:
        try:
            cloud = registry.CLOUD_REGISTRY.from_str(c)
        except ValueError:
            # Handle the case for the clouds whose support has been
            # removed from SkyPilot, e.g., 'local' was a cloud in the past
            # and may be stored in the database for users before #3037.
            # We should ignore removed clouds and continue.
            continue
        if cloud is not None:
            enabled_clouds.append(cloud)
    return enabled_clouds


@metrics_lib.time_me
def set_enabled_clouds(enabled_clouds: List[str],
                       cloud_capability: 'cloud.CloudCapability',
                       workspace: str) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')
        insert_stmnt = insert_func(config_table).values(
            key=_get_enabled_clouds_key(cloud_capability, workspace),
            value=json.dumps(enabled_clouds))
        do_update_stmt = insert_stmnt.on_conflict_do_update(
            index_elements=[config_table.c.key],
            set_={config_table.c.value: json.dumps(enabled_clouds)})
        session.execute(do_update_stmt)
        session.commit()


def _slurm_submit_as_user_enabled() -> bool:
    slurm_config = skypilot_config.get_nested(('slurm',), default_value={})
    if slurm_config.get('submit_as_user', False):
        return True
    cluster_configs = slurm_config.get('cluster_configs', {})
    return any(
        config.get('submit_as_user', False)
        for config in cluster_configs.values())


def _config_key_user_suffix() -> str:
    if not _slurm_submit_as_user_enabled():
        return ''
    return f'_{common_utils.get_current_user().id}'


def _scope_config_key_to_user(key: str) -> str:
    return key + _config_key_user_suffix()


def _get_enabled_clouds_key(cloud_capability: 'cloud.CloudCapability',
                            workspace: str) -> str:
    key = (_ENABLED_CLOUDS_KEY_PREFIX + workspace + '_' +
           cloud_capability.value)
    return _scope_config_key_to_user(key)


_CHECK_RESULTS_KEY_PREFIX = 'check_results_'


def _get_check_results_key(workspace: str) -> str:
    return _scope_config_key_to_user(f'{_CHECK_RESULTS_KEY_PREFIX}{workspace}')


@metrics_lib.time_me
def get_cached_check_results(
        workspace: str) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Return persisted check results for a workspace, or {}.

    With Slurm submit-as-user enabled, results are scoped to the current user.

    Shape:
        {cloud_repr: {context_or_empty_str: {"enabled": bool, "reason": str}}}.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(config_table).filter_by(
            key=_get_check_results_key(workspace)).first()
    if row is None or row.value is None:
        return {}
    try:
        return json.loads(row.value)
    except (json.JSONDecodeError, TypeError):
        logger.warning(f'Corrupt check_results row for workspace '
                       f'{skypilot_config.workspace_label(workspace)}; '
                       f'returning empty dict.')
        return {}


@metrics_lib.time_me
def set_check_results(
    results: Dict[str, Dict[str, Dict[str, Any]]],
    workspace: str,
    *,
    is_full_workspace_run: bool,
) -> None:
    """Persist `results` for `workspace`.

    With Slurm submit-as-user enabled, results are scoped to the current user.

    `is_full_workspace_run=True` replaces the entire row (drops clouds /
    contexts not present in `results`).  `False` merges at *context*
    granularity within a cloud: read the existing row, update only the
    individual leaves under each `cloud_repr` in `results`, and preserve
    sibling contexts that the scoped run didn't probe.  Per-context
    merge (rather than replacing the whole cloud entry) is required so a
    single-context recheck — e.g. a per-context lookup on a multi-
    context Kubernetes cloud — does not clobber prior results for
    sibling contexts that the current run didn't iterate.  Stale leaves
    for contexts that have since been removed from a cloud will linger
    until the next full-workspace run rewrites the row.
    """
    engine = _db_manager.get_engine()
    if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
        insert_func = sqlite.insert
    elif engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value:
        insert_func = postgresql.insert
    else:
        raise ValueError('Unsupported database dialect')

    key = _get_check_results_key(workspace)
    with orm.Session(engine) as session:
        if is_full_workspace_run:
            new_value = results
        else:
            # Read-modify-write under the default session isolation. This
            # is NOT race-safe against concurrent scoped writes for
            # different clouds for the same cache scope: SQLAlchemy
            # `orm.Session` does not acquire row locks, and under the
            # default isolation (READ COMMITTED on Postgres, deferred on
            # SQLite) two interleaved RMW cycles can clobber each
            # other's per-cloud updates. The blast radius is limited
            # (one scoped run's leaves get overwritten until the next
            # write rewrites the row) and the source-of-truth
            # enabled_clouds_* rows are unaffected, so we accept the
            # race here rather than serialize through a per-key
            # advisory lock. If this row ever becomes load-bearing for
            # correctness, switch to `with_for_update()` (postgres) and
            # an explicit BEGIN IMMEDIATE (sqlite).
            row = session.query(config_table).filter_by(key=key).first()
            existing: Dict[str, Dict[str, Dict[str, Any]]] = {}
            if row is not None and row.value is not None:
                try:
                    existing = json.loads(row.value)
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        f'Corrupt check_results row for workspace '
                        f'{skypilot_config.workspace_label(workspace)}; '
                        'replacing.')
                    existing = {}
            new_value = dict(existing)
            for cloud_repr, ctx_dict in results.items():
                existing_for_cloud = new_value.get(cloud_repr)
                if not isinstance(existing_for_cloud, dict):
                    existing_for_cloud = {}
                new_value[cloud_repr] = {**existing_for_cloud, **ctx_dict}

        serialized = json.dumps(new_value)
        insert_stmnt = insert_func(config_table).values(key=key,
                                                        value=serialized)
        do_update_stmt = insert_stmnt.on_conflict_do_update(
            index_elements=[config_table.c.key],
            set_={config_table.c.value: serialized})
        session.execute(do_update_stmt)
        session.commit()


@metrics_lib.time_me
def get_allowed_clouds(workspace: str) -> List[str]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(config_table).filter_by(
            key=_get_allowed_clouds_key(workspace)).first()
    if row:
        return json.loads(row.value)
    # Nothing recorded yet: return the stale marker (sky.check), which unlike
    # `[]` matches no config, so the next read refreshes.
    return ['<stale>']


@metrics_lib.time_me
def set_allowed_clouds(allowed_clouds: List[str], workspace: str) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')
        insert_stmnt = insert_func(config_table).values(
            key=_get_allowed_clouds_key(workspace),
            value=json.dumps(allowed_clouds))
        do_update_stmt = insert_stmnt.on_conflict_do_update(
            index_elements=[config_table.c.key],
            set_={config_table.c.value: json.dumps(allowed_clouds)})
        session.execute(do_update_stmt)
        session.commit()


def _get_allowed_clouds_key(workspace: str) -> str:
    # Per user like the enabled clouds rows: one user's refresh must not mark
    # the config as applied for another user's rows.
    return _scope_config_key_to_user(_ALLOWED_CLOUDS_KEY_PREFIX + workspace)


@metrics_lib.time_me
def add_or_update_storage(storage_name: str,
                          storage_handle: 'Storage.StorageMetadata',
                          storage_status: status_lib.StorageStatus):
    engine = _db_manager.get_engine()
    storage_launched_at = int(time.time())
    handle = pickle.dumps(storage_handle)
    last_use = common_utils.get_current_command()
    user_hash = common_utils.get_current_user().id
    active_workspace = skypilot_config.get_active_workspace()

    def status_check(status):
        return status in status_lib.StorageStatus

    if not status_check(storage_status):
        raise ValueError(f'Error in updating global state. Storage Status '
                         f'{storage_status} is passed in incorrectly')
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')
        insert_stmnt = insert_func(storage_table).values(
            name=storage_name,
            handle=handle,
            last_use=last_use,
            launched_at=storage_launched_at,
            status=storage_status.value,
            user_hash=user_hash,
            workspace=active_workspace)
        do_update_stmt = insert_stmnt.on_conflict_do_update(
            index_elements=[storage_table.c.name],
            set_={
                storage_table.c.handle: handle,
                storage_table.c.last_use: last_use,
                storage_table.c.launched_at: storage_launched_at,
                storage_table.c.status: storage_status.value,
                # A re-registration keeps the original creator and
                # workspace: only a row that never had a creator takes the
                # current user, so authorization cannot be reassigned by
                # writing the same name again.
                storage_table.c.user_hash: sqlalchemy.func.coalesce(
                    storage_table.c.user_hash, user_hash),
            })
        session.execute(do_update_stmt)
        session.commit()


@metrics_lib.time_me
def remove_storage(storage_name: str):
    """Removes Storage from Database"""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.query(storage_table).filter_by(name=storage_name).delete()
        session.commit()


@metrics_lib.time_me
def set_storage_status(storage_name: str,
                       status: status_lib.StorageStatus) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        count = session.query(storage_table).filter_by(
            name=storage_name).update({storage_table.c.status: status.value})
        session.commit()
    assert count <= 1, count
    if count == 0:
        raise ValueError(f'Storage {storage_name} not found.')


@metrics_lib.time_me
def get_storage_status(storage_name: str) -> Optional[status_lib.StorageStatus]:
    engine = _db_manager.get_engine()
    assert storage_name is not None, 'storage_name cannot be None'
    with orm.Session(engine) as session:
        row = session.query(storage_table).filter_by(name=storage_name).first()
    if row:
        return status_lib.StorageStatus[row.status]
    return None


@metrics_lib.time_me
def set_storage_handle(storage_name: str,
                       handle: 'Storage.StorageMetadata') -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        count = session.query(storage_table).filter_by(
            name=storage_name).update(
                {storage_table.c.handle: pickle.dumps(handle)})
        session.commit()
    assert count <= 1, count
    if count == 0:
        raise ValueError(f'Storage{storage_name} not found.')


@metrics_lib.time_me
def get_handle_from_storage_name(
        storage_name: Optional[str]) -> Optional['Storage.StorageMetadata']:
    engine = _db_manager.get_engine()
    if storage_name is None:
        return None
    with orm.Session(engine) as session:
        row = session.query(storage_table).filter_by(name=storage_name).first()
    if row:
        return pickle.loads(row.handle)
    return None


@metrics_lib.time_me
def get_glob_storage_name(storage_name: str) -> List[str]:
    engine = _db_manager.get_engine()
    assert storage_name is not None, 'storage_name cannot be None'
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            rows = session.query(storage_table).filter(
                storage_table.c.name.op('GLOB')(storage_name)).all()
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            rows = session.query(storage_table).filter(
                storage_table.c.name.op('SIMILAR TO')(
                    _glob_to_similar(storage_name))).all()
        else:
            raise ValueError('Unsupported database dialect')
    return [row.name for row in rows]


@metrics_lib.time_me
def get_storage_names_start_with(
        starts_with: str,
        workspaces_filter: Optional[Set[str]] = None) -> List[str]:
    """Storage names with the given prefix, optionally in some workspaces.

    ``workspaces_filter`` works as in ``get_storage``: None means every
    workspace, an empty set matches nothing.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        query = session.query(storage_table.c.name).filter(
            storage_table.c.name.like(f'{starts_with}%'))
        if workspaces_filter is not None:
            query = query.filter(
                storage_table.c.workspace.in_(list(workspaces_filter)))
        rows = query.all()
    return [row.name for row in rows]


def _storage_record_from_row(row: Any) -> Dict[str, Any]:
    # TODO: use namedtuple instead of dict
    return {
        'name': row.name,
        'launched_at': row.launched_at,
        'handle': pickle.loads(row.handle),
        'last_use': row.last_use,
        'status': status_lib.StorageStatus[row.status],
        'user_hash': row.user_hash,
        'workspace': row.workspace,
    }


@metrics_lib.time_me
def get_storage(workspaces_filter: Optional[Set[str]] = None,
                limit: Optional[int] = None,
                after_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """Gets storage records, optionally limited to some workspaces.

    Args:
        workspaces_filter: If given, only storage in these workspaces is
            returned. An empty set therefore returns nothing, while None
            means the whole table.
        limit: If given, return at most this many records, by name.
        after_name: If given, only storage named after this.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        query = session.query(storage_table)
        if workspaces_filter is not None:
            query = query.filter(
                storage_table.c.workspace.in_(list(workspaces_filter)))
        if after_name is not None:
            query = query.filter(storage_table.c.name > after_name)
        if limit is not None:
            query = query.order_by(storage_table.c.name).limit(limit)
        rows = query.all()
    return [_storage_record_from_row(row) for row in rows]


@metrics_lib.time_me
def get_storage_by_name(storage_name: str) -> Optional[Dict[str, Any]]:
    """The record for one storage, in the same shape as ``get_storage``."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(storage_table).filter_by(name=storage_name).first()
    if row is None:
        return None
    return _storage_record_from_row(row)


@metrics_lib.time_me
def get_volume_names_start_with(
        starts_with: str,
        workspaces_filter: Optional[Set[str]] = None) -> List[str]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        query = session.query(volume_table.c.name).filter(
            volume_table.c.name.like(f'{starts_with}%'))
        if workspaces_filter is not None:
            query = query.filter(
                volume_table.c.workspace.in_(workspaces_filter))
        rows = query.all()
    return [row.name for row in rows]


def _volume_record_from_row(row: Any) -> Dict[str, Any]:
    """Builds a volume record from a volume table row.

    Shared so every accessor returns the same shape: a caller that switches
    between them must not have to check which keys it now has.
    """
    return {
        'name': row.name,
        'launched_at': row.launched_at,
        'handle': pickle.loads(row.handle),
        'user_hash': row.user_hash,
        'workspace': row.workspace,
        'last_attached_at': row.last_attached_at,
        'last_use': row.last_use,
        'status': status_lib.VolumeStatus[row.status],
        'is_ephemeral': bool(row.is_ephemeral),
        'error_message': row.error_message,
        # Decode JSON-encoded usedby fields
        'usedby_pods': json.loads(row.usedby_pods) if row.usedby_pods else [],
        'usedby_clusters':
            (json.loads(row.usedby_clusters) if row.usedby_clusters else []),
        'creation_yaml': row.creation_yaml,
        'resize_status': row.resize_status,
        'resize_target_size': row.resize_target_size,
        'resize_message': row.resize_message,
    }


def _query_volumes(
    columns: List[Any],
    is_ephemeral: Optional[bool],
    workspaces_filter: Optional[Set[str]],
    volume_names: Optional[List[str]],
    limit: Optional[int] = None,
    after_name: Optional[str] = None,
) -> List[Any]:
    """Rows of `columns` for the volumes every given filter allows.

    With `limit`, at most that many rows, by name.
    """
    engine = _db_manager.get_engine()

    def filtered(session: 'orm.Session') -> Any:
        query = session.query(*columns)
        if is_ephemeral is not None:
            query = query.filter_by(is_ephemeral=int(is_ephemeral))
        if workspaces_filter is not None:
            query = query.filter(
                volume_table.c.workspace.in_(workspaces_filter))
        if after_name is not None:
            query = query.filter(volume_table.c.name > after_name)
        return query

    def page(query: Any) -> Any:
        if limit is None:
            return query
        return query.order_by(volume_table.c.name).limit(limit)

    rows: List[Any] = []
    with orm.Session(engine) as session:
        if volume_names is None:
            rows = page(filtered(session)).all()
        else:
            # Chunk the IN list for the same reason as
            # get_volumes_from_names: SQLite caps bound parameters and
            # PostgreSQL plans huge IN clauses badly.
            for offset in range(0, len(volume_names),
                                _CLUSTER_IN_QUERY_CHUNK_SIZE):
                batch = volume_names[offset:offset +
                                     _CLUSTER_IN_QUERY_CHUNK_SIZE]
                rows.extend(
                    page(
                        filtered(session).filter(
                            volume_table.c.name.in_(batch))).all())
            if limit is not None:
                # Each batch is a page of its own.
                rows = sorted(rows, key=lambda row: row.name)[:limit]
    return rows


@metrics_lib.time_me
def get_volumes(
    is_ephemeral: Optional[bool] = None,
    workspaces_filter: Optional[Set[str]] = None,
    volume_names: Optional[List[str]] = None,
    limit: Optional[int] = None,
    after_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Get volumes from the database.

    Every filter given is applied, so a caller narrowing by name cannot widen
    what another filter allows -- naming a volume outside `workspaces_filter`
    still returns nothing.

    Args:
        is_ephemeral: If specified, only include volumes with this
            ephemerality.
        workspaces_filter: If specified, only include volumes whose workspace
            is in this set. Use workspace names.
        volume_names: If specified, only include volumes with these names.
            An empty list therefore matches nothing, while None means "do not
            filter by name". Names with no row are simply absent.
        limit: If specified, return at most this many volumes, by name.
        after_name: If specified, only volumes named after this.
    """
    return [
        _volume_record_from_row(row) for row in
        _query_volumes([volume_table], is_ephemeral, workspaces_filter,
                       volume_names, limit, after_name)
    ]


@metrics_lib.time_me
def get_volume_names(
    is_ephemeral: Optional[bool] = None,
    workspaces_filter: Optional[Set[str]] = None,
    volume_names: Optional[List[str]] = None,
) -> List[str]:
    """Names of the volumes every given filter allows.

    Same filters as `get_volumes`, but reads only the name column: building a
    record unpickles the handle and decodes the usedby fields, which a caller
    that wants names alone pays for and throws away.
    """
    return [
        row.name for row in _query_volumes([volume_table.c.name], is_ephemeral,
                                           workspaces_filter, volume_names)
    ]


def get_volume_owners(
    is_ephemeral: Optional[bool] = None,
    workspaces_filter: Optional[Set[str]] = None,
    with_handle: bool = False,
) -> List[Dict[str, Any]]:
    """Name, workspace and user_hash of each volume the filters allow.

    A corrupt handle cannot fail the caller: without `with_handle` the handle
    is not read, and with it a handle that fails to unpickle is None.
    """
    columns = [
        volume_table.c.name, volume_table.c.workspace, volume_table.c.user_hash
    ]
    if with_handle:
        columns.append(volume_table.c.handle)
    owners = []
    for row in _query_volumes(columns, is_ephemeral, workspaces_filter, None):
        owner = {
            'name': row.name,
            'workspace': row.workspace,
            'user_hash': row.user_hash,
        }
        if with_handle:
            try:
                owner['handle'] = pickle.loads(row.handle)
            except Exception:  # pylint: disable=broad-except
                owner['handle'] = None
        owners.append(owner)
    return owners


@metrics_lib.time_me
def get_volumes_from_names(
        volume_names: List[str],
        is_ephemeral: Optional[bool] = None) -> List[Dict[str, Any]]:
    """Batched ``get_volume_by_name`` for many volume names at once.

    Returns records in the same shape as ``get_volumes``. Names with no row
    are simply absent from the result, so the caller sees the same thing it
    would from a filtered ``get_volumes``.

    Args:
        volume_names: Volume names to look up.
        is_ephemeral: If given, keep only volumes with this ephemerality,
            matching ``get_volumes``.
    """
    if not volume_names:
        return []
    engine = _db_manager.get_engine()
    # Chunk the IN list for the same reason as _CLUSTER_IN_QUERY_CHUNK_SIZE:
    # SQLite caps bound parameters and PostgreSQL plans huge IN clauses badly.
    records: List[Dict[str, Any]] = []
    with orm.Session(engine) as session:
        for offset in range(0, len(volume_names), _CLUSTER_IN_QUERY_CHUNK_SIZE):
            batch = volume_names[offset:offset + _CLUSTER_IN_QUERY_CHUNK_SIZE]
            query = session.query(volume_table).filter(
                volume_table.c.name.in_(batch))
            if is_ephemeral is not None:
                query = query.filter(
                    volume_table.c.is_ephemeral == int(is_ephemeral))
            records.extend(_volume_record_from_row(row) for row in query.all())
    return records


@metrics_lib.time_me
def get_volume_by_name(name: str) -> Optional[Dict[str, Any]]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(volume_table).filter_by(name=name).first()
    if row:
        return _volume_record_from_row(row)
    return None


@metrics_lib.time_me
def add_volume(
    name: str,
    config: models.VolumeConfig,
    status: status_lib.VolumeStatus,
    is_ephemeral: bool = False,
    creation_yaml: Optional[str] = None,
    error_message: Optional[str] = None,
) -> None:
    engine = _db_manager.get_engine()
    volume_launched_at = int(time.time())
    handle = pickle.dumps(config)
    last_use = common_utils.get_current_command()
    user_hash = common_utils.get_current_user().id
    active_workspace = skypilot_config.get_active_workspace()
    if is_ephemeral:
        last_attached_at = int(time.time())
        status = status_lib.VolumeStatus.IN_USE
    else:
        last_attached_at = None

    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')
        insert_stmnt = insert_func(volume_table).values(
            name=name,
            launched_at=volume_launched_at,
            handle=handle,
            user_hash=user_hash,
            workspace=active_workspace,
            last_attached_at=last_attached_at,
            last_use=last_use,
            status=status.value,
            is_ephemeral=int(is_ephemeral),
            creation_yaml=creation_yaml,
            error_message=error_message,
        )
        do_update_stmt = insert_stmnt.on_conflict_do_nothing()
        session.execute(do_update_stmt)
        session.commit()


@metrics_lib.time_me
def update_volume_config(name: str, config: models.VolumeConfig) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.query(volume_table).filter_by(name=name).update({
            volume_table.c.handle: pickle.dumps(config),
        })
        session.commit()


@metrics_lib.time_me
def update_volume(name: str, last_attached_at: int,
                  status: status_lib.VolumeStatus) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.query(volume_table).filter_by(name=name).update({
            volume_table.c.last_attached_at: last_attached_at,
            volume_table.c.status: status.value,
        })
        session.commit()


@metrics_lib.time_me
def update_volume_status(name: str,
                         status: status_lib.VolumeStatus,
                         error_message: Optional[str] = None,
                         usedby_pods: Optional[List[str]] = None,
                         usedby_clusters: Optional[List[str]] = None,
                         resize_status: Optional[
                             models.VolumeResizeStatus] = None,
                         resize_target_size: Optional[str] = None,
                         resize_message: Optional[str] = None) -> None:
    """Update volume status and related fields.

    Args:
        name: Volume name.
        status: New volume status.
        error_message: Error message (None clears it).
        usedby_pods: List of pods using the volume (None keeps existing value).
        usedby_clusters: List of clusters using the volume (None keeps it).
        resize_status: How far a resize of the volume has got (None clears it,
            which is what a finished resize looks like).
        resize_target_size: The size that resize is heading for (None clears
            it).
        resize_message: What the cloud said about the resize (None clears it).
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        update_dict: Dict[str, Any] = {
            volume_table.c.status: status.value,
        }
        # Always update error_message (None clears it)
        update_dict[volume_table.c.error_message] = error_message
        # Same for the resize fields: a resize that finished stops being
        # reported, and that absence is the signal it is done.
        update_dict[volume_table.c.resize_status] = (
            resize_status.value if resize_status is not None else None)
        update_dict[volume_table.c.resize_target_size] = resize_target_size
        update_dict[volume_table.c.resize_message] = resize_message
        # Update usedby fields if provided (encode as JSON)
        if usedby_pods is not None:
            update_dict[volume_table.c.usedby_pods] = json.dumps(usedby_pods)
        if usedby_clusters is not None:
            update_dict[volume_table.c.usedby_clusters] = json.dumps(
                usedby_clusters)
        session.query(volume_table).filter_by(name=name).update(update_dict)
        session.commit()


@metrics_lib.time_me
def set_volume_workspace(names: List[str], workspace: str) -> None:
    """Move volumes to ``workspace``, e.g. along with the resource using them.

    Names with no row, and rows already in ``workspace``, are left alone.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        for offset in range(0, len(names), _CLUSTER_IN_QUERY_CHUNK_SIZE):
            batch = names[offset:offset + _CLUSTER_IN_QUERY_CHUNK_SIZE]
            session.query(volume_table).filter(
                volume_table.c.name.in_(batch),
                volume_table.c.workspace.is_distinct_from(workspace)).update(
                    {volume_table.c.workspace: workspace},
                    synchronize_session=False)
        session.commit()


@metrics_lib.time_me
def delete_volume(name: str) -> None:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.query(volume_table).filter_by(name=name).delete()
        session.commit()


@metrics_lib.time_me
def get_ssh_keys(user_hash: str) -> Tuple[str, str, bool]:
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(ssh_key_table).filter_by(
            user_hash=user_hash).first()
    if row:
        return row.ssh_public_key, row.ssh_private_key, True
    return '', '', False


@metrics_lib.time_me
def set_ssh_keys(user_hash: str, ssh_public_key: str, ssh_private_key: str):
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')
        insert_stmnt = insert_func(ssh_key_table).values(
            user_hash=user_hash,
            ssh_public_key=ssh_public_key,
            ssh_private_key=ssh_private_key)
        do_update_stmt = insert_stmnt.on_conflict_do_update(
            index_elements=[ssh_key_table.c.user_hash],
            set_={
                ssh_key_table.c.ssh_public_key: ssh_public_key,
                ssh_key_table.c.ssh_private_key: ssh_private_key
            })
        session.execute(do_update_stmt)
        session.commit()


@metrics_lib.time_me
def get_or_set_ssh_keys(user_hash: str, ssh_public_key: str,
                        ssh_private_key: str) -> Tuple[str, str]:
    """Insert a user's SSH key pair if absent, returning the live pair.

    Returns the pair stored in the database after the call, which is the
    pre-existing one whenever a row was already there -- callers must use the
    return value rather than assume the pair they passed won. Unlike
    `set_ssh_keys` this can never overwrite, so servers racing to bootstrap
    the same user's key converge on a single pair.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')
        insert_stmnt = insert_func(ssh_key_table).values(
            user_hash=user_hash,
            ssh_public_key=ssh_public_key,
            ssh_private_key=ssh_private_key)
        session.execute(
            insert_stmnt.on_conflict_do_nothing(
                index_elements=[ssh_key_table.c.user_hash]))
        session.commit()

        # Read back rather than trusting the generated pair: on conflict the
        # row keeps whatever the winner wrote, and that is the pair callers
        # must use.
        row = session.query(ssh_key_table).filter_by(
            user_hash=user_hash).first()
    if row is None:
        raise RuntimeError(f'SSH keys for user {user_hash!r} are missing '
                           'right after inserting them; they were '
                           'concurrently deleted.')
    return row.ssh_public_key, row.ssh_private_key


@metrics_lib.time_me
def add_service_account_token(token_id: str,
                              token_name: str,
                              token_hash: str,
                              creator_user_hash: str,
                              service_account_user_id: str,
                              expires_at: Optional[int] = None) -> None:
    """Add a service account token to the database."""
    engine = _db_manager.get_engine()
    created_at = int(time.time())

    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')

        insert_stmnt = insert_func(service_account_token_table).values(
            token_id=token_id,
            token_name=token_name,
            token_hash=token_hash,
            created_at=created_at,
            expires_at=expires_at,
            creator_user_hash=creator_user_hash,
            service_account_user_id=service_account_user_id)
        session.execute(insert_stmnt)
        session.commit()


@metrics_lib.time_me
def get_defining_service_account_token(
        service_account_user_id: str) -> Optional[Dict[str, Any]]:
    """The token row that created a service account, if it still exists.

    Other rows can carry the same service account id: the tokens of managed
    jobs the service account launched, whose creator is the account itself.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(service_account_token_table).filter(
            service_account_token_table.c.service_account_user_id ==
            service_account_user_id,
            service_account_token_table.c.creator_user_hash !=
            service_account_user_id).order_by(
                service_account_token_table.c.created_at).first()
    if row is None:
        return None
    return {
        'token_id': row.token_id,
        'token_name': row.token_name,
        'token_hash': row.token_hash,
        'created_at': row.created_at,
        'last_used_at': row.last_used_at,
        'expires_at': row.expires_at,
        'creator_user_hash': row.creator_user_hash,
        'service_account_user_id': row.service_account_user_id,
    }


@metrics_lib.time_me
def get_service_account_creator(
        service_account_user_id: str) -> Optional[models.User]:
    """Return the creator of a service account, if the creator still exists."""
    token_row = get_defining_service_account_token(service_account_user_id)
    if token_row is None:
        return None
    return get_user(token_row['creator_user_hash'])


@metrics_lib.time_me
def get_service_account_token(token_id: str) -> Optional[Dict[str, Any]]:
    """Get a service account token by token_id."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(service_account_token_table).filter_by(
            token_id=token_id).first()
    if row is None:
        return None
    return {
        'token_id': row.token_id,
        'token_name': row.token_name,
        'token_hash': row.token_hash,
        'created_at': row.created_at,
        'last_used_at': row.last_used_at,
        'expires_at': row.expires_at,
        'creator_user_hash': row.creator_user_hash,
        'service_account_user_id': row.service_account_user_id,
    }


@metrics_lib.time_me
def get_service_account_token_by_hash(
        token_hash: str) -> Optional[Dict[str, Any]]:
    """Get a service account token by its sha256 hash.

    Used by the request-auth middleware: hashing the incoming bearer token
    and matching against this column is what makes revocation and rotation
    take effect (the DB row's hash is updated on rotation, so old JWTs
    stop matching). Relies on the unique index on token_hash.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(service_account_token_table).filter_by(
            token_hash=token_hash).first()
    if row is None:
        return None
    return {
        'token_id': row.token_id,
        'token_name': row.token_name,
        'token_hash': row.token_hash,
        'created_at': row.created_at,
        'last_used_at': row.last_used_at,
        'expires_at': row.expires_at,
        'creator_user_hash': row.creator_user_hash,
        'service_account_user_id': row.service_account_user_id,
    }


@metrics_lib.time_me
def get_user_service_account_tokens(user_hash: str) -> List[Dict[str, Any]]:
    """Get all service account tokens for a user (as creator)."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        rows = session.query(service_account_token_table).filter_by(
            creator_user_hash=user_hash).all()
    return [{
        'token_id': row.token_id,
        'token_name': row.token_name,
        'token_hash': row.token_hash,
        'created_at': row.created_at,
        'last_used_at': row.last_used_at,
        'expires_at': row.expires_at,
        'creator_user_hash': row.creator_user_hash,
        'service_account_user_id': row.service_account_user_id,
    } for row in rows]


@metrics_lib.time_me
def update_service_account_token_last_used(token_id: str,
                                           min_interval_seconds: int = 0
                                          ) -> None:
    """Update the last_used_at timestamp for a service account token.

    With ``min_interval_seconds > 0`` the UPDATE is conditional: it only
    lands when the stored ``last_used_at`` is NULL or older than the
    interval. The staleness check lives in the WHERE clause (not in the
    caller) so concurrent callers that all read a stale timestamp cannot
    herd on the row at an interval boundary: the first transaction to
    commit refreshes the row, and every other caller's UPDATE re-evaluates
    against the committed row, matches zero rows, and writes nothing (no
    redundant WAL/dead-tuple churn).
    """
    engine = _db_manager.get_engine()
    last_used_at = int(time.time())

    with orm.Session(engine) as session:
        query = session.query(service_account_token_table).filter_by(
            token_id=token_id)
        if min_interval_seconds > 0:
            query = query.filter(
                sqlalchemy.or_(
                    service_account_token_table.c.last_used_at.is_(None),
                    service_account_token_table.c.last_used_at <
                    last_used_at - min_interval_seconds))
        # synchronize_session=False: the session is scoped to this single
        # statement, and the conditional criteria above are not evaluatable
        # in-memory by the default strategy.
        query.update({service_account_token_table.c.last_used_at: last_used_at},
                     synchronize_session=False)
        session.commit()


@db_retries.retry
@metrics_lib.time_me
def delete_service_account_token(token_id: str) -> bool:
    """Delete a service account token.

    Returns:
        True if token was found and deleted.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        result = session.query(service_account_token_table).filter_by(
            token_id=token_id).delete()
        session.commit()
    return result > 0


@db_retries.retry
@metrics_lib.time_me
def delete_service_account_tokens_of_principal(
        service_account_user_id: str) -> int:
    """Delete every token that acts as `service_account_user_id`."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        result = session.query(service_account_token_table).filter_by(
            service_account_user_id=service_account_user_id).delete()
        session.commit()
    return result


@metrics_lib.time_me
def rotate_service_account_token(token_id: str,
                                 new_token_hash: str,
                                 new_expires_at: Optional[int] = None) -> None:
    """Rotate a service account token by updating its hash and expiration.

    Args:
        token_id: The token ID to rotate.
        new_token_hash: The new hashed token value.
        new_expires_at: New expiration timestamp, or None for no expiration.
    """
    engine = _db_manager.get_engine()
    current_time = int(time.time())

    with orm.Session(engine) as session:
        count = session.query(service_account_token_table).filter_by(
            token_id=token_id
        ).update({
            service_account_token_table.c.token_hash: new_token_hash,
            service_account_token_table.c.expires_at: new_expires_at,
            service_account_token_table.c.last_used_at: None,  # Reset last used
            # Update creation time
            service_account_token_table.c.created_at: current_time,
        })
        session.commit()

    if count == 0:
        raise ValueError(f'Service account token {token_id} not found.')


@db_retries.retry
@metrics_lib.time_me
def get_cluster_yaml_str(cluster_yaml_path: Optional[str]) -> Optional[str]:
    """Get the cluster yaml from the database or the local file system.
    If the cluster yaml is not in the database, check if it exists on the
    local file system and migrate it to the database.

    It is assumed that the cluster yaml file is named as <cluster_name>.yml.
    """
    engine = _db_manager.get_engine()
    if cluster_yaml_path is None:
        raise ValueError('Attempted to read a None YAML.')
    cluster_file_name = os.path.basename(cluster_yaml_path)
    cluster_name, _ = os.path.splitext(cluster_file_name)
    with orm.Session(engine) as session:
        row = session.query(cluster_yaml_table).filter_by(
            cluster_name=cluster_name).first()
    if row is None:
        return _set_cluster_yaml_from_file(cluster_yaml_path, cluster_name)
    return row.yaml


def get_cluster_yaml_str_multiple(cluster_yaml_paths: List[str]) -> List[str]:
    """Get the cluster yaml from the database or the local file system.
    """
    engine = _db_manager.get_engine()
    cluster_names_to_yaml_paths = {}
    for cluster_yaml_path in cluster_yaml_paths:
        cluster_name, _ = os.path.splitext(os.path.basename(cluster_yaml_path))
        cluster_names_to_yaml_paths[cluster_name] = cluster_yaml_path

    cluster_names = list(cluster_names_to_yaml_paths.keys())
    with orm.Session(engine) as session:
        rows = session.query(cluster_yaml_table).filter(
            cluster_yaml_table.c.cluster_name.in_(cluster_names)).all()
    row_cluster_names_to_yaml = {row.cluster_name: row.yaml for row in rows}

    yaml_strs = []
    for cluster_name in cluster_names:
        if cluster_name in row_cluster_names_to_yaml:
            yaml_strs.append(row_cluster_names_to_yaml[cluster_name])
        else:
            yaml_str = _set_cluster_yaml_from_file(
                cluster_names_to_yaml_paths[cluster_name], cluster_name)
            yaml_strs.append(yaml_str)
    return yaml_strs


def _set_cluster_yaml_from_file(cluster_yaml_path: str,
                                cluster_name: str) -> Optional[str]:
    """Set the cluster yaml in the database from a file."""
    # If the cluster yaml is not in the database, check if it exists
    # on the local file system and migrate it to the database.
    # TODO(syang): remove this check once we have a way to migrate the
    # cluster from file to database. Remove on v0.12.0.
    if cluster_yaml_path is not None:
        # First try the exact path
        path_to_read = None
        if os.path.exists(cluster_yaml_path):
            path_to_read = cluster_yaml_path
        # Fallback: try with .debug suffix (when debug logging was enabled)
        # Debug logging causes YAML files to be saved with .debug suffix
        # but the path stored in the handle doesn't include it
        debug_path = cluster_yaml_path + '.debug'
        if os.path.exists(debug_path):
            path_to_read = debug_path
        if path_to_read is not None:
            with open(path_to_read, 'r', encoding='utf-8') as f:
                yaml_str = f.read()
            set_cluster_yaml(cluster_name, yaml_str)
            return yaml_str
    return None


def get_cluster_yaml_dict(cluster_yaml_path: Optional[str]) -> Dict[str, Any]:
    """Get the cluster yaml as a dictionary from the database.

    It is assumed that the cluster yaml file is named as <cluster_name>.yml.
    """
    yaml_str = get_cluster_yaml_str(cluster_yaml_path)
    if yaml_str is None:
        raise ValueError(f'Cluster yaml {cluster_yaml_path} not found.')
    return yaml_utils.safe_load(yaml_str)


def get_cluster_yaml_dict_multiple(
        cluster_yaml_paths: List[str]) -> List[Dict[str, Any]]:
    """Get the cluster yaml as a dictionary from the database."""
    yaml_strs = get_cluster_yaml_str_multiple(cluster_yaml_paths)
    yaml_dicts = []
    for idx, yaml_str in enumerate(yaml_strs):
        if yaml_str is None:
            raise ValueError(
                f'Cluster yaml {cluster_yaml_paths[idx]} not found.')
        yaml_dicts.append(yaml_utils.safe_load(yaml_str))
    return yaml_dicts


@metrics_lib.time_me
def set_cluster_yaml(cluster_name: str, yaml_str: str) -> None:
    """Set the cluster yaml in the database."""
    engine = _db_manager.get_engine()
    with orm.Session(_db_manager.get_engine()) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')
        insert_stmnt = insert_func(cluster_yaml_table).values(
            cluster_name=cluster_name, yaml=yaml_str)
        do_update_stmt = insert_stmnt.on_conflict_do_update(
            index_elements=[cluster_yaml_table.c.cluster_name],
            set_={cluster_yaml_table.c.yaml: yaml_str})
        session.execute(do_update_stmt)
        session.commit()


@metrics_lib.time_me
def remove_cluster_yaml(cluster_name: str):
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.query(cluster_yaml_table).filter_by(
            cluster_name=cluster_name).delete()
        session.commit()


@metrics_lib.time_me
def get_expired_service_account_tokens_by_name_prefix(
        name_prefix: str, now: int) -> List[Dict[str, Any]]:
    """Return service-account tokens that have expired and match a name prefix.

    Tokens with no expiration are excluded. The LIKE pattern is built with
    SQLAlchemy parameterization so the prefix cannot inject SQL.
    """
    engine = _db_manager.get_engine()
    # Escape the LIKE metacharacters in the prefix so callers can pass an
    # arbitrary string without it being treated as a pattern.
    escaped_prefix = name_prefix.replace('\\', '\\\\').replace('%',
                                                               '\\%').replace(
                                                                   '_', '\\_')
    like_pattern = f'{escaped_prefix}%'
    with orm.Session(engine) as session:
        rows = session.query(service_account_token_table).filter(
            service_account_token_table.c.token_name.like(like_pattern,
                                                          escape='\\'),
            service_account_token_table.c.expires_at.isnot(None),
            service_account_token_table.c.expires_at < now,
        ).all()
    return [{
        'token_id': row.token_id,
        'token_name': row.token_name,
        'token_hash': row.token_hash,
        'created_at': row.created_at,
        'last_used_at': row.last_used_at,
        'expires_at': row.expires_at,
        'creator_user_hash': row.creator_user_hash,
        'service_account_user_id': row.service_account_user_id,
    } for row in rows]


@metrics_lib.time_me
def get_all_service_account_tokens() -> List[Dict[str, Any]]:
    """Get all service account tokens across all users (for admin access)."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        rows = session.query(service_account_token_table).all()
    return [{
        'token_id': row.token_id,
        'token_name': row.token_name,
        'token_hash': row.token_hash,
        'created_at': row.created_at,
        'last_used_at': row.last_used_at,
        'expires_at': row.expires_at,
        'creator_user_hash': row.creator_user_hash,
        'service_account_user_id': row.service_account_user_id,
    } for row in rows]


@metrics_lib.time_me
def count_service_account_tokens() -> int:
    """Number of service account token rows."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        return session.query(service_account_token_table).count()


@metrics_lib.time_me
def get_system_config(config_key: str) -> Optional[str]:
    """Get a system configuration value by key."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(system_config_table).filter_by(
            config_key=config_key).first()
    if row is None:
        return None
    return row.config_value


def _system_config_insert(engine: sqlalchemy.engine.Engine, config_key: str,
                          config_value: str, current_time: int):
    """A dialect-appropriate INSERT for one system_config row.

    The caller adds the ON CONFLICT clause that distinguishes overwriting from
    insert-if-absent.
    """
    if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
        insert_func = sqlite.insert
    elif engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value:
        insert_func = postgresql.insert
    else:
        raise ValueError('Unsupported database dialect')
    return insert_func(system_config_table).values(config_key=config_key,
                                                   config_value=config_value,
                                                   created_at=current_time,
                                                   updated_at=current_time)


@metrics_lib.time_me
def set_system_config(config_key: str, config_value: str) -> None:
    """Set a system configuration value, overwriting any existing one."""
    engine = _db_manager.get_engine()
    current_time = int(time.time())

    with orm.Session(engine) as session:
        insert_stmnt = _system_config_insert(engine, config_key, config_value,
                                             current_time)
        upsert_stmnt = insert_stmnt.on_conflict_do_update(
            index_elements=[system_config_table.c.config_key],
            set_={
                system_config_table.c.config_value: config_value,
                system_config_table.c.updated_at: current_time,
            })
        session.execute(upsert_stmnt)
        session.commit()


@metrics_lib.time_me
def get_or_set_system_config(config_key: str, config_value: str) -> str:
    """Read a system configuration value, inserting `config_value` if absent.

    Returns the value that is live in the database after the call, which is
    the pre-existing one whenever a row was already there -- callers must use
    the return value rather than assume `config_value` won. Unlike
    `set_system_config` this can never overwrite, so servers racing to
    bootstrap the same key converge on a single value. Use it for keys others
    already depend on, where losing the original is not recoverable.
    """
    engine = _db_manager.get_engine()
    current_time = int(time.time())

    with orm.Session(engine) as session:
        insert_stmnt = _system_config_insert(engine, config_key, config_value,
                                             current_time)
        session.execute(
            insert_stmnt.on_conflict_do_nothing(
                index_elements=[system_config_table.c.config_key]))
        session.commit()

        # Read back rather than trusting `config_value`: on conflict the row
        # kept whatever the winner wrote, and that is the value callers must
        # use.
        row = session.query(system_config_table).filter_by(
            config_key=config_key).first()
    if row is None:
        raise RuntimeError(f'System config {config_key!r} is missing right '
                           'after inserting it; it was concurrently deleted.')
    return row.config_value


def get_max_db_connections() -> Optional[int]:
    """Get the maximum number of connections for the engine."""
    engine = _db_manager.get_engine()
    if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
        return None
    with sqlalchemy.orm.Session(engine) as session:
        max_connections = session.execute(
            sqlalchemy.text('SHOW max_connections')).scalar()
        if max_connections is None:
            return None
        return int(max_connections)


# --- Launch attempts ---------------------------------------------------------
#
# See launch_attempt_table for why these milestones are persisted rather than
# timed in memory.


class LaunchMilestone(enum.Enum):
    """A boundary in a provisioning attempt, one column of launch_attempts."""
    # Instances/pods asked for. Closes the provision-setup segment.
    INSTANCES_REQUESTED = 'instances_requested'
    # Stamped by a caller when an external gate admits the workload. Never
    # set otherwise.
    ADMITTED = 'admitted'
    # All instances/pods up. Closes the startup segment.
    INSTANCES_READY = 'instances_ready'


class LaunchOutcome(enum.Enum):
    """Terminal state of a provisioning attempt."""
    SUCCEEDED = 'succeeded'
    FAILED = 'failed'
    # The writing process died without closing the row; set by the startup
    # sweep. Only this outcome means a metric was actually lost.
    ABANDONED = 'abandoned'


def get_cluster_hash(cluster_name: str) -> Optional[str]:
    """The hash of the live cluster with this name, or None if there is none.

    A cluster's hash is minted on first launch and reused while its row lives,
    so it identifies one incarnation: failover keeps it, `sky down` + relaunch
    replaces it.
    """
    return _get_hash_for_existing_cluster(cluster_name)


def _best_effort(func):
    """Swallow a failure in a write whose caller must not fail because of it.

    For side observations that run on a user-facing path: the caller is doing
    something else, and this write is a note about it. Returns None when the
    write fails, so only wrap functions whose callers can read None as "it did
    not happen" -- not one returning a list a caller iterates.

    What it is for, concretely: the launch-attempt writes run inside the `try`
    in `bulk_provision` whose `except` tears the cluster down and fails over.
    A database blip in the two that run after a *successful* provision did not
    merely lose a measurement -- it raised past the return, landed in that
    handler, and destroyed a working cluster. `db_retries.retry` does not
    prevent that; it raises once retries are spent.

    Applied at the definition rather than at each call site on purpose: the
    guarantee has to hold for the call site somebody adds later.

    Not for background work. A daemon that raises gets logged with a traceback
    and retried on the next tick, which is strictly better than continuing as
    though there had been nothing to do.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f'Ignoring a failure in {func.__name__}, which is '
                           f'best-effort: {e}. Its caller carries on without '
                           f'it; what was being recorded is lost.')
            return None

    return wrapper


@_best_effort
@db_retries.retry
def get_job_spec_cluster_hash(cluster_name: str) -> Optional[str]:
    """The hash to record a job spec under for this cluster, if any.

    None if the cluster does not exist, or if it was launched by a jobs or
    serve controller (a managed job's cluster or a pool worker): the jobs the
    controller submits to it are shown on the managed job page from the
    user's YAML, and nothing reads their spec.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(
            cluster_table.c.cluster_hash,
            cluster_table.c.is_managed).filter_by(name=cluster_name).first()
    if row is None or row.cluster_hash is None or row.is_managed:
        return None
    return row.cluster_hash


@_best_effort
@db_retries.retry
def add_cluster_job_spec(cluster_hash: str, job_id: int,
                         task_yaml: Optional[str],
                         entrypoint: Optional[str]) -> None:
    """Records the task YAML and entrypoint a cluster job was submitted with.

    Drops the cluster's specs older than the last MAX_JOB_SPECS_PER_CLUSTER job
    ids. Best-effort: it runs on the job submission path and must not fail it.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        if engine.dialect.name == db_utils.SQLAlchemyDialect.SQLITE.value:
            insert_func = sqlite.insert
        elif (engine.dialect.name == db_utils.SQLAlchemyDialect.POSTGRESQL.value
             ):
            insert_func = postgresql.insert
        else:
            raise ValueError('Unsupported database dialect')
        values = {
            'task_yaml': task_yaml,
            'entrypoint': entrypoint,
        }
        insert_stmnt = insert_func(cluster_job_spec_table).values(
            cluster_hash=cluster_hash, job_id=job_id, **values)
        # A job id is only reused within a cluster_hash if the skylet's job
        # table was lost, in which case the newest submission is the right one.
        do_update_stmt = insert_stmnt.on_conflict_do_update(index_elements=[
            cluster_job_spec_table.c.cluster_hash,
            cluster_job_spec_table.c.job_id
        ],
                                                            set_=values)
        session.execute(do_update_stmt)
        # Job ids increase within a cluster_hash, so the last N ids are the
        # newest N jobs. Uses the (cluster_hash, job_id) primary key.
        session.execute(cluster_job_spec_table.delete().where(
            sqlalchemy.and_(
                cluster_job_spec_table.c.cluster_hash == cluster_hash,
                cluster_job_spec_table.c.job_id <=
                job_id - MAX_JOB_SPECS_PER_CLUSTER)))
        session.commit()


@db_retries.retry
def get_cluster_job_spec(cluster_hash: str,
                         job_id: int) -> Optional[Dict[str, Any]]:
    """Returns the task YAML and entrypoint of a cluster job, if recorded.

    None for jobs submitted before the spec was recorded (e.g. by an older API
    server version).
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.query(cluster_job_spec_table).filter_by(
            cluster_hash=cluster_hash, job_id=job_id).first()
    if row is None:
        return None
    return {
        'task_yaml': row.task_yaml,
        'entrypoint': row.entrypoint,
    }


@_best_effort
@db_retries.retry
def open_launch_attempt(
    cluster_name: str,
    # Optional because a cluster's row -- and so its hash -- may not exist yet
    # on a first launch.
    cluster_hash: Optional[str],
    request_id: Optional[str],
    provision_start: float,
    cluster_name_on_cloud: Optional[str] = None,
    workspace: Optional[str] = None,
    # None when the row could not be written -- see `_best_effort`. The caller
    # carries that through by skipping the milestones instead of failing.
) -> Optional[str]:
    """Open a provisioning attempt, or resume the one already in flight.

    Returns the attempt_id to record milestones against.

    A launch that parks on an external condition unwinds its whole provision
    call and resumes as a fresh one, possibly in another worker process. That
    resume must continue the *same* attempt: the resources were kept, so the
    wait it is still serving is one continuous interval. Resuming is keyed on
    the request, which survives the pause unchanged -- an open row left behind
    by some earlier, crashed launch of the same cluster carries a different
    request_id and is therefore never adopted.

    A failover retry is the opposite case: the previous attempt is closed as
    failed before the next begins, so no open row is found and a new attempt
    starts even though cluster_hash is unchanged.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        if request_id is not None:
            in_flight = session.execute(
                sqlalchemy.select(launch_attempt_table.c.attempt_id).where(
                    sqlalchemy.and_(
                        launch_attempt_table.c.cluster_name == cluster_name,
                        launch_attempt_table.c.request_id == request_id,
                        launch_attempt_table.c.outcome.is_(None),
                    )).order_by(
                        launch_attempt_table.c.provision_start.desc(),
                        launch_attempt_table.c.attempt_seq.desc()).limit(
                            1)).fetchone()
            if in_flight is not None:
                return in_flight[0]

        # A new attempt. The sequence is allocated per cluster_name rather
        # than per cluster_hash because a managed-job recovery tears the
        # cluster down and mints a *new* hash for what is still the same job:
        # scoping by hash would restart the sequence there and make the second
        # attempt look like the first. The name is stable across that, and for
        # a managed job it encodes the job id, so it is job-scoped in effect.
        #
        # The tradeoff is that relaunching a plain cluster under a reused name
        # continues the sequence instead of restarting at 0. That is cosmetic:
        # timelines are always scoped by cluster_hash (one incarnation) or by
        # the job, so ordering stays correct either way.
        # Read-then-insert, with no unique constraint on
        # (cluster_name, attempt_seq). Deliberate: a duplicate would need two
        # provisions of one cluster name to open a row at the same instant,
        # which the per-cluster launch lock already excludes, and a constraint
        # here could fail a launch over a measurement. The lookups above order
        # by provision_start first, so even a tie picks the newer row; the
        # sequence is a display and tie-break column, not an identifier.
        last_seq = session.execute(
            sqlalchemy.select(
                sqlalchemy.func.max(  # pylint: disable=not-callable
                    launch_attempt_table.c.attempt_seq)).where(
                        launch_attempt_table.c.cluster_name ==
                        cluster_name)).scalar()

        attempt_id = str(uuid.uuid4())
        session.execute(launch_attempt_table.insert().values(
            attempt_id=attempt_id,
            cluster_hash=cluster_hash,
            cluster_name=cluster_name,
            cluster_name_on_cloud=cluster_name_on_cloud,
            request_id=request_id,
            workspace=workspace,
            attempt_seq=0 if last_seq is None else last_seq + 1,
            provision_start=provision_start,
        ))
        session.commit()
    return attempt_id


@_best_effort
@db_retries.retry
def record_launch_milestone(attempt_id: str, milestone: LaunchMilestone,
                            timestamp: float) -> None:
    """Stamp a milestone on an attempt, keeping the earliest value.

    Write-once: a resumed launch re-walks the provisioning path and would
    otherwise restamp milestones it already passed, which is exactly how the
    wait before the pause would get erased.
    """
    column = launch_attempt_table.c[milestone.value]
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.execute(launch_attempt_table.update().where(
            sqlalchemy.and_(
                launch_attempt_table.c.attempt_id == attempt_id,
                column.is_(None),
            )).values({column: timestamp}))
        session.commit()


@db_retries.retry
def get_launch_attempts_for_cluster(cluster_name: str) -> List[Any]:
    """Every attempt made for this cluster, oldest first.

    All of them, not just the one that worked: the abandoned tries are what
    the retry overhead is measured from, and a job that took five tries waited
    through all of them.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        return list(
            session.execute(
                sqlalchemy.select(launch_attempt_table).where(
                    launch_attempt_table.c.cluster_name ==
                    cluster_name).order_by(
                        launch_attempt_table.c.attempt_seq)).all())


@db_retries.retry
def claim_unobserved_launch_attempts(limit: int = 500) -> List[Any]:
    """Claim finished attempts that have not been turned into metrics yet.

    Claiming is a conditional UPDATE, so an attempt is observed exactly once
    even when several API server instances sharing the database run this
    concurrently: only the writer whose UPDATE matched gets the row. That is
    what lets the observer be a plain background loop -- no global cursor to
    keep, and no leader election to decide who is allowed to run it.

    Only closed attempts are returned; an in-flight one has segments that have
    not happened yet.
    """
    engine = _db_manager.get_engine()
    # The claim is one UPDATE. A row-at-a-time loop would instead hold write
    # locks for its whole length, so a second instance would block for the
    # length of the batch rather than for one statement. It still comes away
    # with nothing this tick -- its UPDATE re-checks metrics_observed_at IS
    # NULL and matches none -- which is the point: the observation happens
    # exactly once, not once per instance.
    #
    # Which rows this call won comes from RETURNING where the backend has it,
    # so the claim is a single statement. The timestamp is still written, but
    # it is no longer read back as a token: doing that needed a third query on
    # an unindexable predicate, which scanned the table every minute.
    now = time.time()
    with orm.Session(engine) as session:
        candidates = sqlalchemy.select(launch_attempt_table.c.attempt_id).where(
            sqlalchemy.and_(
                # Spelled as the index's own predicate, not restated: a
                # PostgreSQL partial index is matched to a query only when the
                # planner can prove the two agree, so an edit to one that
                # misses the other silently drops back to a scan.
                sqlalchemy.text(UNOBSERVED_ATTEMPT_PREDICATE),)).order_by(
                    launch_attempt_table.c.provision_start).limit(limit)
        claim = launch_attempt_table.update().where(
            sqlalchemy.and_(
                launch_attempt_table.c.attempt_id.in_(
                    candidates.scalar_subquery()),
                launch_attempt_table.c.metrics_observed_at.is_(None),
            )).values({launch_attempt_table.c.metrics_observed_at: now})
        if _supports_returning():
            # One statement: the UPDATE hands back the rows it matched.
            claimed = session.execute(
                claim.returning(*launch_attempt_table.c)).all()
        else:
            # The fallback reads the rows back by the token. No index can
            # serve that -- the partial index above covers unobserved rows,
            # and these have just stopped being unobserved -- so it scans the
            # table once a minute, growing with the retention window. Kept
            # only for SQLite older than 3.35, where RETURNING does not exist.
            session.execute(claim)
            claimed = session.execute(
                sqlalchemy.select(launch_attempt_table).where(
                    launch_attempt_table.c.metrics_observed_at == now)).all()
        session.commit()
    return list(claimed)


@db_retries.retry
def sweep_abandoned_launch_attempts(
        older_than_hours: float = ABANDONED_LAUNCH_ATTEMPT_HOURS) -> int:
    """Close attempts left open by a process that died mid-launch.

    Marking them (rather than leaving them open) matters twice over: it keeps a
    later launch of the same cluster from stamping milestones onto a dead
    attempt, and it makes a lost measurement countable instead of silently
    missing.

    Bounded by age rather than sweeping every open row: a server starting up
    does not mean nothing is provisioning, since launches that were in flight
    across the restart may still resume, and closing their rows would discard
    their milestones. The bound is generous because a launch can legitimately
    stay open for hours; an attempt older than it has outlived any provision
    timeout.

    Returns the number of attempts closed.
    """
    cutoff = time.time() - older_than_hours * 3600
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        result = session.execute(launch_attempt_table.update().where(
            sqlalchemy.and_(
                launch_attempt_table.c.outcome.is_(None),
                launch_attempt_table.c.provision_start < cutoff,
            )).values({
                launch_attempt_table.c.outcome: LaunchOutcome.ABANDONED.value
            }))
        session.commit()
        return result.rowcount


@_best_effort
@db_retries.retry
def record_launch_queue_for_cluster(cluster_name: str, queue: str) -> None:
    """Record a queue name on the attempt in flight for this cluster.

    Set at most once per attempt, and independently of the ADMITTED
    milestone, so it can be recorded before admission.

    Same targeting and no-op behaviour as record_launch_milestone_for_cluster.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.execute(
            sqlalchemy.select(launch_attempt_table.c.attempt_id).where(
                sqlalchemy.and_(
                    sqlalchemy.or_(
                        launch_attempt_table.c.cluster_name == cluster_name,
                        launch_attempt_table.c.cluster_name_on_cloud ==
                        cluster_name,
                    ),
                    launch_attempt_table.c.outcome.is_(None),
                )).order_by(launch_attempt_table.c.provision_start.desc(),
                            launch_attempt_table.c.attempt_seq.desc()).limit(
                                1)).fetchone()
        if row is None:
            return
        session.execute(launch_attempt_table.update().where(
            sqlalchemy.and_(
                launch_attempt_table.c.attempt_id == row[0],
                launch_attempt_table.c.queue.is_(None),
            )).values({launch_attempt_table.c.queue: queue}))
        session.commit()


@_best_effort
@db_retries.retry
def record_launch_milestone_for_cluster(cluster_name: str,
                                        milestone: LaunchMilestone,
                                        timestamp: float) -> None:
    """Stamp a milestone on whichever attempt is in flight for this cluster.

    Lets provisioning code record a boundary without the attempt id being
    threaded down through every layer.
    A cluster has at most one launch running at a time, so the newest open row
    for the name is that launch: a row left behind by an earlier crashed launch
    is older, and the live attempt always sorts ahead of it.

    ``cluster_name`` may be either the display name or the on-cloud name, so a
    caller stamps with whichever it happens to hold (pod labels carry the
    on-cloud one).

    A no-op when nothing is in flight, so callers never have to guard.
    """
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        row = session.execute(
            sqlalchemy.select(
                launch_attempt_table.c.attempt_id,
                # For the admission event below: the queue it waited in, the
                # boundary the wait is measured from, and the name to file the
                # event under -- which is the display name even when this was
                # called with the on-cloud one.
                launch_attempt_table.c.queue,
                launch_attempt_table.c.instances_requested,
                launch_attempt_table.c.provision_start,
                launch_attempt_table.c.cluster_name,
            ).where(
                sqlalchemy.and_(
                    sqlalchemy.or_(
                        launch_attempt_table.c.cluster_name == cluster_name,
                        launch_attempt_table.c.cluster_name_on_cloud ==
                        cluster_name,
                    ),
                    launch_attempt_table.c.outcome.is_(None),
                )).order_by(launch_attempt_table.c.provision_start.desc(),
                            launch_attempt_table.c.attempt_seq.desc()).limit(
                                1)).fetchone()
        if row is None:
            return
        column = launch_attempt_table.c[milestone.value]
        result = session.execute(launch_attempt_table.update().where(
            sqlalchemy.and_(
                launch_attempt_table.c.attempt_id == row[0],
                column.is_(None),
            )).values({column: timestamp}))
        session.commit()
        stamped = bool(result.rowcount)

    # Outside the session: add_cluster_event opens its own, and an event
    # written before the commit above could outlive a rolled-back timestamp.
    #
    # Gated on `stamped`, which is what makes this emit-once. The UPDATE is
    # conditional on the column being NULL, and a launch that parks on an
    # external condition resumes into the *same* open row -- so the second
    # call matches nothing, and cannot announce the same admission twice.
    if stamped and milestone == LaunchMilestone.ADMITTED:
        _record_admission_event(row, timestamp)


def _record_admission_event(attempt: Any, admitted_at: float) -> None:
    """Note in the cluster's event log that a queued launch was admitted.

    Emitted once, when the ADMITTED milestone is first stamped.

    The duration comes from `launch_phases`, not from subtracting here: the
    wait is measured from `instances_requested` where the cloud stamps it and
    from `provision_start` where it does not, and a number computed by hand
    would disagree with `t_queue_wait` on exactly the clouds that fallback
    exists for.
    """
    waited_from = launch_phases.queue_wait_from(attempt)
    if waited_from is None or attempt.cluster_name is None:
        return
    where = f' by queue {attempt.queue}' if attempt.queue else ''
    waited = log_utils.readable_time_duration(waited_from,
                                              admitted_at,
                                              absolute=True)
    add_cluster_event(
        # The attempt's own display name, not the caller's argument: this is
        # reachable with the on-cloud name (pod labels carry that one), and
        # the event table is keyed by the display name at both ends -- so
        # filing it under the caller's name would silently drop the event for
        # every caller holding the other one.
        attempt.cluster_name,
        new_status=None,
        reason=f'Admitted{where} after waiting {waited}',
        # Not LAUNCH_PROGRESS: that type is consumed latest-wins as a managed
        # job's `details` column, answering "what is this launch waiting on
        # now". This row says a wait has ended, so it would sit there as a
        # stale answer for the rest of the launch.
        event_type=ClusterEventType.LAUNCH_MILESTONE,
        transitioned_at=int(admitted_at),
    )


@_best_effort
@db_retries.retry
def close_launch_attempt(attempt_id: str, outcome: LaunchOutcome) -> None:
    """Mark an attempt terminal. No-op if it is already closed."""
    engine = _db_manager.get_engine()
    with orm.Session(engine) as session:
        session.execute(launch_attempt_table.update().where(
            sqlalchemy.and_(
                launch_attempt_table.c.attempt_id == attempt_id,
                launch_attempt_table.c.outcome.is_(None),
            )).values({launch_attempt_table.c.outcome: outcome.value}))
        session.commit()
