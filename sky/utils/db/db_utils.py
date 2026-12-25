"""Utils for sky databases."""
from __future__ import annotations

import asyncio
import contextlib
import enum
import functools
import math
import os
import pathlib
import sqlite3
import threading
import typing
from typing import Any, Callable, Dict, Iterable, Literal, Optional, Union
import urllib.parse

from sky import sky_logging
from sky.adaptors import common as adaptors_common
from sky.skylet import constants
from sky.skylet import runtime_utils
from sky.utils.db import elastic_pool
from sky.utils.db import sql_metrics
from sky.utils.db import sqlalchemy_deps

logger = sky_logging.init_logger(__name__)

_SA_MSG = sqlalchemy_deps.SQLALCHEMY_INSTALL_MSG
if typing.TYPE_CHECKING:
    import aiosqlite
    import aiosqlite.context
    import sqlalchemy
    from sqlalchemy.ext import asyncio as sqlalchemy_async
    from sqlalchemy.orm import Session
    sqlalchemy_exc = sqlalchemy.exc
else:
    aiosqlite = adaptors_common.LazyImport('aiosqlite',
                                           import_error_message=_SA_MSG)
    sqlalchemy = adaptors_common.LazyImport('sqlalchemy',
                                            import_error_message=_SA_MSG)
    sqlalchemy_exc = adaptors_common.LazyImport('sqlalchemy.exc',
                                                import_error_message=_SA_MSG)
    sqlalchemy_async = adaptors_common.LazyImport('sqlalchemy.ext.asyncio',
                                                  import_error_message=_SA_MSG)

# This parameter (passed to sqlite3.connect) controls how long we will wait to
# obtains a database lock (not necessarily during connection, but whenever it is
# needed). It is not a connection timeout.
# Even in WAL mode, only a single writer is allowed at a time. Other writers
# will block until the write lock can be obtained. This behavior is described in
# the SQLite documentation for WAL: https://www.sqlite.org/wal.html
# Python's default timeout is 5s. In normal usage, lock contention is very low,
# and this is more than sufficient. However, in some highly concurrent cases,
# such as a jobs controller suddenly recovering thousands of jobs at once, we
# can see a small number of processes that take much longer to obtain the lock.
# In contrived highly contentious cases, around 0.1% of transactions will take
# >30s to take the lock. We have not seen cases that take >60s. For cases up to
# 1000x parallelism, this is thus thought to be a conservative setting.
# For more info, see the PR description for #4552.
_DB_TIMEOUT_S = 60


class UniqueConstraintViolationError(Exception):
    """Exception raised for unique constraint violation.
    Attributes:
        value -- the input value that caused the error
        message -- explanation of the error
    """

    def __init__(self, value, message='Unique constraint violation'):
        self.value = value
        self.message = message
        super().__init__(self.message)

    def __str__(self):
        return (f'UniqueConstraintViolationError: {self.message} '
                f'(Value: {self.value})')


class SQLAlchemyDialect(enum.Enum):
    SQLITE = 'sqlite'
    POSTGRESQL = 'postgresql'


@contextlib.contextmanager
def safe_cursor(db_path: str):
    """A newly created, auto-committing, auto-closing cursor."""
    conn = sqlite3.connect(db_path, timeout=_DB_TIMEOUT_S)
    cursor = conn.cursor()
    try:
        yield cursor
    finally:
        cursor.close()
        conn.commit()
        conn.close()


@contextlib.contextmanager
def safe_cursor_on_connection(conn: 'sqlite3.Connection'):
    """A auto-committing, auto-closing cursor on an existing connection."""
    # Ensure commit() is called when the context is exited.
    with conn:
        cursor = conn.cursor()
        try:
            yield cursor
        finally:
            cursor.close()


def add_column_to_table(
    cursor: 'sqlite3.Cursor',
    conn: 'sqlite3.Connection',
    table_name: str,
    column_name: str,
    column_type: str,
    copy_from: Optional[str] = None,
    value_to_replace_existing_entries: Optional[Any] = None,
):
    """Add a column to a table."""
    for row in cursor.execute(f'PRAGMA table_info({table_name})'):
        if row[1] == column_name:
            break
    else:
        try:
            add_column_cmd = (f'ALTER TABLE {table_name} '
                              f'ADD COLUMN {column_name} {column_type}')
            cursor.execute(add_column_cmd)
            if copy_from is not None:
                cursor.execute(f'UPDATE {table_name} '
                               f'SET {column_name} = {copy_from}')
            if value_to_replace_existing_entries is not None:
                cursor.execute(
                    f'UPDATE {table_name} '
                    f'SET {column_name} = (?) '
                    f'WHERE {column_name} IS NULL',
                    (value_to_replace_existing_entries,))
        except sqlite3.OperationalError as e:
            if 'duplicate column name' in str(e):
                # We may be trying to add the same column twice, when
                # running multiple threads. This is fine.
                pass
            else:
                raise
    conn.commit()


def add_all_tables_to_db_sqlalchemy(
    metadata: sqlalchemy.MetaData,
    engine: Union[sqlalchemy.Engine, sqlalchemy.engine.Connection],
):
    """Add tables to the database."""
    for table in metadata.tables.values():
        try:
            table.create(bind=engine, checkfirst=True)
        except (sqlalchemy_exc.OperationalError,
                sqlalchemy_exc.ProgrammingError) as e:
            if 'already exists' in str(e):
                pass
            else:
                raise


def add_table_to_db_sqlalchemy(
    metadata: sqlalchemy.MetaData,
    engine: Union[sqlalchemy.Engine, sqlalchemy.engine.Connection],
    table_name: str,
):
    """Add a specific table to the database."""
    try:
        table = metadata.tables[table_name]
    except KeyError as e:
        raise e

    try:
        table.create(bind=engine, checkfirst=True)
    except (sqlalchemy_exc.OperationalError,
            sqlalchemy_exc.ProgrammingError) as e:
        if 'already exists' in str(e):
            pass
        else:
            raise


def add_column_to_table_sqlalchemy(
    session: 'Session',
    table_name: str,
    column_name: str,
    column_type: sqlalchemy.types.TypeEngine,
    default_statement: Optional[str] = None,
    copy_from: Optional[str] = None,
    value_to_replace_existing_entries: Optional[Any] = None,
):
    """Add a column to a table."""
    # column type may be different for different dialects.
    # for example, sqlite uses BLOB for LargeBinary
    # while postgres uses BYTEA.
    column_type_str = column_type.compile(dialect=session.bind.dialect)
    default_statement_str = (f' {default_statement}'
                             if default_statement is not None else '')
    try:
        session.execute(
            sqlalchemy.text(f'ALTER TABLE {table_name} '
                            f'ADD COLUMN {column_name} {column_type_str}'
                            f'{default_statement_str}'))
        if copy_from is not None:
            session.execute(
                sqlalchemy.text(f'UPDATE {table_name} '
                                f'SET {column_name} = {copy_from}'))
        if value_to_replace_existing_entries is not None:
            session.execute(
                sqlalchemy.text(f'UPDATE {table_name} '
                                f'SET {column_name} = :replacement_value '
                                f'WHERE {column_name} IS NULL'),
                {'replacement_value': value_to_replace_existing_entries})
    #sqlite
    except sqlalchemy_exc.OperationalError as e:
        if 'duplicate column name' in str(e):
            pass
        else:
            raise
    #postgresql
    except sqlalchemy_exc.ProgrammingError as e:
        if 'already exists' in str(e):
            pass
        else:
            raise
    session.commit()


def add_column_to_table_alembic(
    table_name: str,
    column_name: str,
    column_type: sqlalchemy.types.TypeEngine,
    server_default: Optional[str] = None,
    copy_from: Optional[str] = None,
    value_to_replace_existing_entries: Optional[Any] = None,
    index: Optional[bool] = None,
):
    """Add a column to a table using Alembic operations.

    This provides the same interface as add_column_to_table_sqlalchemy but
    uses Alembic's connection context for proper migration support.

    Args:
        table_name: Name of the table to add column to
        column_name: Name of the new column
        column_type: SQLAlchemy column type
        server_default: Server-side default value for the column
        copy_from: Column name to copy values from (for existing rows)
        value_to_replace_existing_entries: Default value for existing NULL
            entries
        index: If True, create an index on this column. If None, no index
            is created.
    """
    from alembic import op  # pylint: disable=import-outside-toplevel

    try:
        # Create the column with server_default if provided
        column = sqlalchemy.Column(column_name,
                                   column_type,
                                   server_default=server_default,
                                   index=index)
        op.add_column(table_name, column)

        # Handle data migration
        if copy_from is not None:
            op.execute(
                sqlalchemy.text(
                    f'UPDATE {table_name} SET {column_name} = {copy_from}'))

        if value_to_replace_existing_entries is not None:
            # Use parameterized query for safety
            op.get_bind().execute(
                sqlalchemy.text(f'UPDATE {table_name} '
                                f'SET {column_name} = :replacement_value '
                                f'WHERE {column_name} IS NULL'),
                {'replacement_value': value_to_replace_existing_entries})
    except sqlalchemy_exc.ProgrammingError as e:
        if 'already exists' in str(e).lower():
            pass  # Column already exists, that's fine
        else:
            raise
    except sqlalchemy_exc.OperationalError as e:
        if 'duplicate column name' in str(e).lower():
            pass  # Column already exists, that's fine
        else:
            raise


def drop_column_from_table_alembic(
    table_name: str,
    column_name: str,
):
    """Drop a column from a table using Alembic operations.

    Args:
        table_name: Name of the table to drop column from.
        column_name: Name of the column to drop.
    """
    from alembic import op  # pylint: disable=import-outside-toplevel

    # Check if column exists before trying to drop it
    bind = op.get_bind()
    inspector = sqlalchemy.inspect(bind)
    columns = [col['name'] for col in inspector.get_columns(table_name)]

    if column_name not in columns:
        # Column doesn't exist; nothing to do
        return

    try:
        op.drop_column(table_name, column_name)
    except (sqlalchemy_exc.ProgrammingError,
            sqlalchemy_exc.OperationalError) as e:
        if 'does not exist' in str(e).lower():
            pass  # Already dropped
        else:
            raise


def fault_point():
    """For test fault injection."""
    pass


def _aiosqlite_contextmanager(fn: Callable):
    """Apply aiosqlite.context.contextmanager lazily (server dep)."""
    decorated: list = []

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not decorated:
            decorated.append(aiosqlite.context.contextmanager(fn))
        return decorated[0](*args, **kwargs)

    return wrapper


class SQLiteConn(threading.local):
    """Thread-local connection to the sqlite3 database."""

    def __init__(self, db_path: str, create_table: Callable):
        super().__init__()
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, timeout=_DB_TIMEOUT_S)
        self.cursor = self.conn.cursor()
        create_table(self.cursor, self.conn)
        self._async_conn: Optional[aiosqlite.Connection] = None
        self._async_conn_lock: Optional[asyncio.Lock] = None

    async def _get_async_conn(self) -> aiosqlite.Connection:
        """Get the shared aiosqlite connection for current thread.

        Typically, external caller should not get the connection directly,
        instead, SQLiteConn.{operation}_async methods should be used. This
        is to avoid txn interleaving on the shared aiosqlite connection.
        E.g.
        coroutine 1:
            A: await write(row1)
            B: cursor = await conn.execute(read_row1)
            C: await cursor.fetchall()
        coroutine 2:
            D: await write(row2)
            E: cursor = await conn.execute(read_row2)
            F: await cursor.fetchall()
        The A -> B -> D -> E -> C time sequence will cause B and D read at the
        same snapshot point when B started, thus cause coroutine2 lost the
        read-after-write consistency. When you are adding new async operations
        to SQLiteConn, make sure the txn pattern does not cause this issue.
        """
        # Python 3.8 binds current event loop to asyncio.Lock(), which requires
        # a loop available in current thread. Lazy-init the lock to avoid this
        # dependency. The correctness is guranteed since SQLiteConn is
        # thread-local so there is no race condition between check and init.
        if self._async_conn_lock is None:
            self._async_conn_lock = asyncio.Lock()
        if self._async_conn is None:
            async with self._async_conn_lock:
                if self._async_conn is None:
                    # Init logic like requests.init_db_within_lock will handle
                    # initialization like setting the WAL mode, so we do not
                    # duplicate that logic here.
                    self._async_conn = await aiosqlite.connect(self.db_path)
        return self._async_conn

    async def execute_and_commit_async(self,
                                       sql: str,
                                       parameters: Optional[
                                           Iterable[Any]] = None) -> None:
        """Execute the sql and commit the transaction in a sync block."""
        conn = await self._get_async_conn()

        if parameters is None:
            parameters = []

        def exec_and_commit(sql: str, parameters: Optional[Iterable[Any]]):
            # pylint: disable=protected-access
            with safe_cursor_on_connection(conn._conn) as cursor:
                cursor.execute(sql, parameters)

        # pylint: disable=protected-access
        await conn._execute(exec_and_commit, sql, parameters)

    @_aiosqlite_contextmanager
    async def execute_fetchall_async(self,
                                     sql: str,
                                     parameters: Optional[Iterable[Any]] = None
                                    ) -> Iterable[sqlite3.Row]:
        conn = await self._get_async_conn()
        if parameters is None:
            parameters = []

        def exec_fetch_all(sql: str, parameters: Optional[Iterable[Any]]):
            # pylint: disable=protected-access
            with safe_cursor_on_connection(conn._conn) as cursor:
                cursor.execute(sql, parameters)
                # Note(dev): sqlite3.Connection cannot be patched, keep
                # fault_point here to test the integrity of exec_fetch_all()
                fault_point()
                return cursor.fetchall()

        # pylint: disable=protected-access
        return await conn._execute(exec_fetch_all, sql, parameters)

    async def execute_get_returning_value_async(
            self,
            sql: str,
            parameters: Optional[Iterable[Any]] = None
    ) -> Optional[sqlite3.Row]:
        conn = await self._get_async_conn()

        if parameters is None:
            parameters = []

        def exec_and_get_returning_value(sql: str,
                                         parameters: Optional[Iterable[Any]]):
            # pylint: disable=protected-access
            with safe_cursor_on_connection(conn._conn) as cursor:
                cursor.execute(sql, parameters)
                return cursor.fetchone()

        # pylint: disable=protected-access
        return await conn._execute(exec_and_get_returning_value, sql,
                                   parameters)

    async def close(self):
        if self._async_conn is not None:
            await self._async_conn.close()
        self.conn.close()


class DatabaseManager:
    """Encapsulates lazy engine initialization with double-checked locking.

    Replaces the common pattern of module-level globals (_SQLALCHEMY_ENGINE,
    _SQLALCHEMY_ENGINE_LOCK) and per-module initialize_and_get_db() functions.

    Usage:
        _db_manager = DatabaseManager('my_db', create_table_fn)
    """

    def __init__(
        self,
        db_name: str,
        create_table_fn: Callable[[sqlalchemy.engine.Engine], Any],
        post_init_fn: Optional[Callable[[sqlalchemy.engine.Engine],
                                        Any]] = None,
    ):
        self._db_name = db_name
        self._create_table_fn = create_table_fn
        self._post_init_fn = post_init_fn
        self._lock = threading.Lock()
        self._engine: Optional[sqlalchemy.engine.Engine] = None
        self._engine_async: Optional[sqlalchemy_async.AsyncEngine] = None

    def get_engine(self) -> sqlalchemy.engine.Engine:
        """Lazy sync engine init with double-checked locking."""
        if self._engine is not None:
            return self._engine
        with self._lock:
            if self._engine is not None:
                return self._engine
            engine = get_engine(self._db_name)
            # Run schema creation / migrations on a direct (unpooled)
            # connection: Alembic's autocommit_block DDL relies on
            # session-scoped COMMIT/BEGIN control that a transaction-mode
            # pooler does not preserve, whereas the runtime engine returned to
            # callers may be pooled. Tables live in the same physical database
            # either way, so the pooled runtime engine sees them. When no
            # pooler is configured, direct == pooled (same cached engine), so
            # this is a no-op.
            self._create_table_fn(get_engine(self._db_name, direct=True))
            # Set _engine before post_init_fn so that post_init_fn
            # can access self.engine (e.g. _sqlite_supports_returning).
            self._engine = engine
            if self._post_init_fn is not None:
                self._post_init_fn(engine)
            return self._engine

    async def get_async_engine(self) -> sqlalchemy_async.AsyncEngine:
        """Lazy async engine init; delegates table creation to get_engine."""
        if self._engine_async is not None:
            return self._engine_async

        def init_db():
            with self._lock:
                if self._engine_async is not None:
                    return
                self._engine_async = get_engine(self._db_name,
                                                async_engine=True)
            # Ensure tables are created via the sync path.
            self.get_engine()

        # Use asyncio.to_thread to avoid blocking the event loop, matching the
        # original _init_db_async pattern.
        await asyncio.to_thread(init_db)
        return self._engine_async


_max_connections = 0
_postgres_engine_cache: Dict[str, sqlalchemy.engine.Engine] = {}
_sqlite_engine_cache: Dict[str, sqlalchemy.engine.Engine] = {}

_db_creation_lock = threading.Lock()


def _drop_inherited_connections() -> None:
    """Make a forked child open its own DB connections.

    Pooled connections a child inherits are sockets its parent, and every
    other child forked from that parent, may still use. ``close=False``
    leaves them open for the parent and gives each engine a fresh pool.
    """
    for engine in (list(_postgres_engine_cache.values()) +
                   list(_sqlite_engine_cache.values())):
        engine.dispose(close=False)


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_drop_inherited_connections)


def set_max_connections(max_connections: int):
    global _max_connections
    _max_connections = max_connections


def get_max_connections():
    return _max_connections


def get_db_connection_pool_size() -> int:
    """Persistent state-DB connections this process pools, 0 to not pool.

    ``constants.ENV_VAR_SERVER_DB_CONNECTION_POOL_SIZE`` when it is set,
    otherwise the budget the process was given via ``set_max_connections()``.
    See that constant for why a deployment may want to state the size itself,
    and for how to size it.

    The environment is read on each call rather than captured at import time
    or in ``set_max_connections()``, so the override also covers engines built
    before the process sets its budget -- ``skypilot_config`` reads the server
    config from the state DB while it is being imported, long before any
    server process calls ``set_max_connections()``, and ``get_engine()``
    caches that engine for the life of the process.

    Raises:
        ValueError: if the variable is set but is not a non-negative integer.
    """
    return _read_connection_count_env(
        constants.ENV_VAR_SERVER_DB_CONNECTION_POOL_SIZE,
        default=_max_connections)


def get_db_connection_pool_max_overflow(pool_size: int) -> int:
    """Burst connections this process may open beyond the pooled ones.

    ``constants.ENV_VAR_SERVER_DB_CONNECTION_POOL_MAX_OVERFLOW`` when it is
    set, otherwise whatever it takes to reach
    ``constants.DEFAULT_DB_CONNECTION_POOL_MAX_CONCURRENCY`` concurrent
    connections -- which is 0 once the pool alone is that wide.

    Raises:
        ValueError: if the variable is set but is not a non-negative integer.
    """
    return _read_connection_count_env(
        constants.ENV_VAR_SERVER_DB_CONNECTION_POOL_MAX_OVERFLOW,
        default=max(
            0,
            constants.DEFAULT_DB_CONNECTION_POOL_MAX_CONCURRENCY - pool_size))


def db_connection_pool_is_elastic() -> bool:
    """Whether a pooling process keeps its burst connections for reuse.

    ``constants.ENV_VAR_SERVER_DB_CONNECTION_POOL_ELASTIC``, off when unset.

    Raises:
        ValueError: if the variable is set but is not a boolean.
    """
    env_var = constants.ENV_VAR_SERVER_DB_CONNECTION_POOL_ELASTIC
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return False
    value = raw.strip().lower()
    if value in ('1', 'true', 'yes'):
        return True
    if value in ('0', 'false', 'no'):
        return False
    raise ValueError(f'{env_var}={raw!r} is not a boolean.')


def get_db_connection_pool_idle_timeout_seconds() -> float:
    """Seconds an elastic pool keeps an idle connection beyond its pool size.

    ``constants.ENV_VAR_SERVER_DB_CONNECTION_POOL_IDLE_TIMEOUT_SECONDS`` when
    it is set, otherwise
    ``constants.DEFAULT_DB_CONNECTION_POOL_IDLE_TIMEOUT_SECONDS``.

    Raises:
        ValueError: if the variable is set but is not a positive, finite
            number of seconds.
    """
    env_var = constants.ENV_VAR_SERVER_DB_CONNECTION_POOL_IDLE_TIMEOUT_SECONDS
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return constants.DEFAULT_DB_CONNECTION_POOL_IDLE_TIMEOUT_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        raise ValueError(
            f'{env_var}={raw!r} is not a number of seconds.') from None
    if not (math.isfinite(seconds) and seconds > 0):
        raise ValueError(
            f'{env_var}={raw!r} must be a positive, finite number of seconds.')
    return seconds


def _read_connection_count_env(env_var: str, default: int) -> int:
    """A number of connections read from ``env_var``, ``default`` if unset.

    Raises:
        ValueError: if the variable is set but is not a non-negative integer.
            A misconfigured pool is refused loudly rather than silently
            ignored, since falling back would quietly give a deployment a
            connection profile it asked not to have.
    """
    raw = os.environ.get(env_var)
    if raw is None or not raw.strip():
        return default
    try:
        count = int(raw)
    except ValueError:
        raise ValueError(f'{env_var}={raw!r} is not an integer number of '
                         'connections.') from None
    if count < 0:
        raise ValueError(f'{env_var}={raw!r} must be a non-negative number of '
                         'connections.')
    return count


def _make_asyncpg_creator(dsn: str) -> Callable[[], Any]:
    """Build a SQLAlchemy ``async_creator`` that hands asyncpg a libpq DSN.

    SQLAlchemy's asyncpg dialect normally parses the URL into kwargs and calls
    ``asyncpg.connect(**kwargs)``. asyncpg's kwarg path accepts ``ssl=`` only;
    the libpq query-param names (``sslmode``, ``sslcert``, ``sslkey``,
    ``sslrootcert``, ``sslcrl``) are recognized only when asyncpg parses them
    out of a DSN string itself (see ``asyncpg.connect_utils.
    _parse_connect_dsn_and_args``). Leaving e.g. ``?sslmode=require`` in the
    URL therefore raises ``connect() got an unexpected keyword argument
    'sslmode'``.

    Bypassing SQLAlchemy's URL disassembly via ``async_creator`` lets asyncpg
    parse the DSN itself, so every libpq URI param is handled natively without
    us having to translate. The creator takes no arguments per SQLAlchemy's
    contract — connection params come from the captured DSN, not the URL
    passed to ``create_async_engine`` (which is used only for dialect
    selection).

    Refs:
      https://github.com/sqlalchemy/sqlalchemy/issues/6275
      https://github.com/MagicStack/asyncpg/issues/737
    """
    # pylint: disable=import-outside-toplevel
    import asyncpg

    async def _connect() -> Any:
        # statement_cache_size=0 disables asyncpg's per-connection
        # prepared-statement cache so the connection is safe behind a
        # transaction-mode pooler (e.g. PgBouncer), where a statement prepared
        # on one backend connection may not exist on the next. Harmless (a
        # small perf trade-off) on a direct connection, so set unconditionally.
        return await asyncpg.connect(dsn, timeout=15, statement_cache_size=0)

    return _connect


def psycopg2_url(conn_string: str) -> sqlalchemy.engine.URL:
    """Return *conn_string* as a URL that selects the psycopg2 driver.

    SQLAlchemy 2.1 resolves a bare ``postgresql://`` URL to psycopg 3, which
    is not a SkyPilot dependency; psycopg2 is. A driver named explicitly in
    the URL is kept.
    """
    url = sqlalchemy.engine.make_url(conn_string)
    if url.drivername == 'postgresql':
        url = url.set(drivername='postgresql+psycopg2')
    return url


def _rewrite_hostport(uri: str, hostport: str) -> str:
    """Return *uri* with its netloc host:port replaced by *hostport*.

    Userinfo (``user:password@``) is preserved verbatim so an already
    percent-encoded password is not re-encoded. Non-PostgreSQL URIs are
    returned unchanged (only PostgreSQL URIs have a rewritable host:port
    netloc).

    ``ENV_VAR_DB_POOL_HOSTPORT`` targets a plaintext loopback sidecar (e.g.
    PgBouncer on 127.0.0.1) that typically does not terminate client TLS, so
    every ``ssl*`` libpq query param carried by the direct URI (``sslmode``,
    ``sslcert``, ``sslkey``, ``sslrootcert``, ``sslcrl``, ...) is dropped and
    ``sslmode=disable`` is set explicitly — otherwise a direct URI with e.g.
    ``?sslmode=require`` would demand TLS from the pooler and every pooled
    connect would fail with "server does not support SSL, but SSL was
    required". Setting ``disable`` explicitly (rather than merely stripping
    the params) matters because URI params take precedence over libpq
    environment variables such as ``PGSSLMODE``, making the pooled DSN
    deterministic regardless of process environment. All non-ssl query params
    are preserved. A TLS-terminating or remote pooler must be configured via
    ``ENV_VAR_DB_POOL_CONNECTION_URI`` instead, which is used verbatim.
    """
    parts = urllib.parse.urlsplit(uri)
    if not parts.scheme.startswith('postgres'):
        return uri
    at = parts.netloc.rfind('@')
    userinfo = parts.netloc[:at + 1] if at != -1 else ''
    # The pooler is a plaintext loopback sidecar: drop every ssl* libpq param
    # and force sslmode=disable (see docstring).
    query_params = [(key, value)
                    for key, value in urllib.parse.parse_qsl(
                        parts.query, keep_blank_values=True)
                    if not key.lower().startswith('ssl')]
    query_params.append(('sslmode', 'disable'))
    query = urllib.parse.urlencode(query_params)
    return urllib.parse.urlunsplit(
        (parts.scheme, userinfo + hostport, parts.path, query, parts.fragment))


def _resolve_conn_string(direct: bool) -> Optional[str]:
    """Resolve the Postgres connection string for a state-DB engine.

    Returns None when the server is not configured for Postgres, so the caller
    falls back to SQLite.

    When ``direct`` is True, always returns the unpooled
    ``ENV_VAR_DB_CONNECTION_URI`` so session-scoped advisory locks keep a
    direct, session-pinned connection. When False, routes through a pooler if
    one is configured (``ENV_VAR_DB_POOL_CONNECTION_URI`` wins and is used
    verbatim, else a host:port rewrite via ``ENV_VAR_DB_POOL_HOSTPORT`` that
    also forces ``sslmode=disable`` for the plaintext loopback sidecar — see
    ``_rewrite_hostport``); otherwise returns the direct URI unchanged, so
    deployments without a pooler are unaffected.
    """
    if os.environ.get(constants.ENV_VAR_IS_SKYPILOT_SERVER) is None:
        return None
    base = os.environ.get(constants.ENV_VAR_DB_CONNECTION_URI)
    if not base or direct:
        return base
    override = os.environ.get(constants.ENV_VAR_DB_POOL_CONNECTION_URI)
    if override:
        return override
    hostport = os.environ.get(constants.ENV_VAR_DB_POOL_HOSTPORT)
    if hostport:
        return _rewrite_hostport(base, hostport)
    return base


def pooler_configured() -> bool:
    """Whether a connection pooler is configured for non-direct engines."""
    return bool(
        os.environ.get(constants.ENV_VAR_DB_POOL_CONNECTION_URI) or
        os.environ.get(constants.ENV_VAR_DB_POOL_HOSTPORT))


# Postgres timeout settings (lock_timeout, statement_timeout,
# idle_in_transaction_session_timeout) are 32-bit signed milliseconds, so the
# largest deadline whose derived timeouts the database still accepts is
# 2147483.647 s; anything above that would make every users upsert fail on
# the SET LOCAL itself.
AUTH_DB_TIMEOUT_MAX_SECONDS = 2147483


def get_auth_db_timeout_seconds() -> float:
    """The deadline on the API server's auth-path DB calls, in seconds.

    Read from ``constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS`` (default
    ``constants.DEFAULT_AUTH_DB_TIMEOUT_SECONDS``). This is the single
    source for that value: ``sky.server.auth.db_lookup`` uses it as the
    client-side ``asyncio.wait_for`` deadline on every auth DB lookup, and
    ``sky.global_user_state.add_or_update_user`` derives the server-side
    ``SET LOCAL`` timeouts on the users upsert from it, so the database
    always gives up at or before the caller does. The environment is read
    on each call (a cheap lookup) so tests can vary it; that read always
    sees the server's own setting, because the variable is stripped from
    client request payloads (`payloads.request_body_env_vars`) and again
    from the per-request environment overlay on the server
    (`executor.override_request_env_and_config`).

    Raises:
        ValueError: if the variable is set but is not a positive, finite
            number of seconds no greater than
            ``AUTH_DB_TIMEOUT_MAX_SECONDS``. A non-positive deadline would
            fail every auth call client-side, and as a Postgres timeout
            ``0`` means *disabled* (and a negative value is rejected), so
            such a value is refused loudly rather than silently substituted;
            a larger one would exceed Postgres' millisecond range.
    """
    raw = os.environ.get(constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS)
    if raw is None:
        return constants.DEFAULT_AUTH_DB_TIMEOUT_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        raise ValueError(
            f'{constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS}={raw!r} is not a '
            'number of seconds.') from None
    if not (math.isfinite(seconds) and
            0 < seconds <= AUTH_DB_TIMEOUT_MAX_SECONDS):
        raise ValueError(
            f'{constants.ENV_VAR_AUTH_DB_TIMEOUT_SECONDS}={raw!r} must be a '
            'positive, finite number of seconds, at most '
            f'{AUTH_DB_TIMEOUT_MAX_SECONDS}.')
    return seconds


# Bound on the connect phase of a no_pool engine. Unlike a pooled checkout,
# connection establishment is part of every operation on a NullPool engine,
# and a server-side statement_timeout cannot bound it — an unresponsive
# database would otherwise hang the caller for the OS default.
_NO_POOL_CONNECT_TIMEOUT_SECONDS = 10

# Server-side bound on how long one of our transactions may sit idle (no
# statement in flight) before Postgres terminates the session, rolling the
# transaction back and releasing every lock it held.
#
# Why: a client that opens a transaction and then never speaks again (a
# thread parked forever on a dead socket, a process frozen mid-transaction)
# leaves its backend `idle in transaction` holding its row locks until
# something closes the session. Postgres' default for this timeout is 0
# (never), and a transaction-mode pooler in front of the database never
# touches a live-but-silent client either. Every later writer of the same
# row then blocks on the lock; on a hot row (e.g. the per-request `users`
# upsert) that turns one orphaned transaction into a stalled thread pool.
#
# Why 60 s: every transaction in this codebase runs DB statements with only
# in-process Python between them, so legitimate idle-in-transaction time is
# milliseconds — low seconds under GIL starvation on a saturated process.
# Anything idle for a minute is a fault, and cutting it is the desired
# outcome: the transaction is rolled back atomically and the caller sees an
# OperationalError on its next statement (most writers retry via
# db_retries). Only IDLE time counts: a long-running statement (a slow
# query, a lock wait, a big DDL) never trips it, nor does a transaction
# that keeps issuing statements. Session-scoped advisory locks (see
# sky/utils/locks.py) are held on autocommit connections, which are `idle`,
# not `idle in transaction`, so they are unaffected.
#
# Why per transaction (`SET LOCAL`) rather than a connection option: a
# libpq startup `options=-c ...` is dropped or rejected by transaction-mode
# poolers (PgBouncer ignores it when `options` is in
# ignore_startup_parameters and refuses the connection otherwise), and a
# plain `SET` on connect leaks onto whichever client next borrows that
# server connection. `SET LOCAL` inside the transaction reaches the server
# on a direct connection AND through a transaction-mode pooler, and is
# scoped to that one transaction. Cost: one extra round trip per
# transaction.
#
# Why "lower, never raise": the statement only applies the bound when the
# value in effect is 0 (unbounded) or looser than ours, so a tighter bound
# is always kept no matter where it came from or when it ran -- a stricter
# server/role/database default set by a DBA, a caller's own tighter
# `SET LOCAL` issued after this one (the usual case: the later `SET LOCAL`
# wins anyway), and a caller's tighter `SET LOCAL` that ran BEFORE this
# statement. The last case matters for event hooks: this listener's
# statement is the first cursor execute of every transaction, so a hook that
# prepends its own `SET LOCAL ...;` to "the first statement of the
# transaction" (a `before_cursor_execute` listener with retval=True) attaches
# them to this statement; a plain `SET LOCAL 60000` would then run last and
# silently undo the tighter bound. The conditional form makes the ordering
# irrelevant, so no coordination flag is needed between hooks.
_IDLE_IN_TRANSACTION_TIMEOUT_MS = 60_000
# `set_config(name, value, is_local => true)` is `SET LOCAL` in function
# form. The guard reads the value in effect for this session and transaction
# with `current_setting()`, a direct GUC lookup (microseconds). It must NOT
# go through `pg_settings`: that view calls pg_show_all_settings(), which
# formats every GUC (~360 rows) on each call -- measured 0.8 ms of server CPU
# per transaction on Postgres 16, ~20x the statement's own cost. The GUC's
# text form is always `0` or a number with one unit (`30s`, `90500ms`, `1d`),
# which `::interval` parses, so the comparison is unit-safe.
_IDLE_IN_TRANSACTION_TIMEOUT_SQL = (
    'SELECT pg_catalog.set_config('
    '\'idle_in_transaction_session_timeout\', '
    f'\'{_IDLE_IN_TRANSACTION_TIMEOUT_MS}\', true) '
    'WHERE pg_catalog.current_setting('
    '\'idle_in_transaction_session_timeout\')::interval = interval \'0\' '
    'OR pg_catalog.current_setting('
    '\'idle_in_transaction_session_timeout\')::interval '
    f'> interval \'{_IDLE_IN_TRANSACTION_TIMEOUT_MS} ms\'')


def _install_idle_in_transaction_timeout(engine: Any) -> None:
    """Bound idle_in_transaction_session_timeout on every transaction of a
    Postgres engine (sync or async) to at most
    ``_IDLE_IN_TRANSACTION_TIMEOUT_MS``. No-op for other dialects. See the
    constant's comment for the rationale and the lower-never-raise rule."""
    target = getattr(engine, 'sync_engine', engine)
    if target.dialect.name != 'postgresql':
        return

    @sqlalchemy.event.listens_for(target, 'begin')
    def _set_idle_in_transaction_timeout(conn):
        # A transaction-local setting outside a transaction block is a no-op,
        # and a connection in DBAPI autocommit mode (e.g. isolation_level=
        # 'AUTOCOMMIT') never has one, so skip it there. Advisory-lock
        # holders bypass SQLAlchemy Connections entirely
        # (engine.raw_connection()) and never reach this listener.
        if getattr(conn.connection.dbapi_connection, 'autocommit', False):
            return
        # Runs inside the connection's begin(): SQLAlchemy does not
        # re-enter begin for statements issued from this event, and the
        # driver sends its BEGIN before this statement, so the setting lands
        # inside the transaction it bounds.
        conn.exec_driver_sql(_IDLE_IN_TRANSACTION_TIMEOUT_SQL).close()


@typing.overload
def get_engine(db_name: Optional[str],
               async_engine: Literal[False] = False,
               direct: bool = False,
               no_pool: bool = False) -> sqlalchemy.engine.Engine:
    ...


@typing.overload
def get_engine(db_name: Optional[str],
               async_engine: Literal[True],
               direct: bool = False,
               no_pool: bool = False) -> sqlalchemy_async.AsyncEngine:
    ...


def get_engine(
    db_name: Optional[str],
    async_engine: bool = False,
    direct: bool = False,
    no_pool: bool = False,
) -> Union[sqlalchemy.engine.Engine, sqlalchemy_async.AsyncEngine]:
    """Get the engine for the given database name.

    Args:
        db_name: The name of the database. ONLY used for SQLite. On Postgres,
        we use a single database, which we get from the connection string.
        async_engine: Whether to return an async engine.
        direct: When True, bypass any configured connection pooler and connect
        directly to ``ENV_VAR_DB_CONNECTION_URI``. Used for session-scoped
        advisory locks and schema migrations, which are unsafe through a
        transaction-mode pooler. When no pooler is configured (the default),
        direct and non-direct resolve to the same connection string and thus
        the same cached engine.
        no_pool: When True (Postgres, sync only), return a dedicated
        ``NullPool`` engine: every operation opens a fresh connection and
        closes it afterwards, and the engine shares no pool state with the
        default engine for the same connection string. For low-frequency
        control-plane calls (e.g. the leader-election heartbeat) that must
        not queue behind application traffic on a shared pool — a pool
        exhausted by slow application queries would otherwise starve exactly
        the calls that need to stay reliable under DB pressure. The connect
        phase is bounded by ``connect_timeout``, since unlike a pooled
        checkout it is part of every call. No effect on SQLite (a file open
        is effectively unpooled already).
    """
    conn_string = _resolve_conn_string(direct)
    if conn_string:
        # We use the same cache for both sync and async engines
        # because we prefix the cache key in the async case,
        # so they would not overlap.
        cache_key = f'async:{conn_string}' if async_engine else conn_string
        if no_pool and not async_engine:
            cache_key = f'nopool:{conn_string}'
        with _db_creation_lock:
            if cache_key not in _postgres_engine_cache:
                engine_type = 'sync' if not async_engine else 'async'
                pool_size = get_db_connection_pool_size()
                logger.debug(
                    f'Creating a new postgres {engine_type} engine with '
                    f'maximum {pool_size} connections')
                # The engine role that labels this engine's metrics. Derived
                # from the same conditions as the cache key, so one cached
                # engine always carries one role: when `direct` resolves to
                # the same connection string as the pooled path (no pooler
                # configured) it IS the same engine, and is labelled as such.
                role = sql_metrics.DB_STATE
                if no_pool and not async_engine:
                    role = sql_metrics.DB_STATE_NOPOOL
                    # Isolated per-operation engine: never shares (or starves
                    # on) the default engine's pool. See the docstring.
                    engine_no_pool = sqlalchemy.create_engine(
                        psycopg2_url(conn_string),
                        poolclass=sqlalchemy.NullPool,
                        connect_args={
                            'connect_timeout': _NO_POOL_CONNECT_TIMEOUT_SECONDS
                        })
                    _postgres_engine_cache[cache_key] = engine_no_pool
                elif async_engine:
                    role = sql_metrics.DB_STATE_ASYNC
                    # Use NullPool for async engines to avoid event loop binding
                    # issues. asyncpg connection pools bind to the event loop on
                    # first use, which causes "Future attached to a different
                    # loop" errors if the engine is created in a different
                    # context (e.g., a thread). NullPool creates a fresh
                    # connection per operation, avoiding this issue.
                    # Refer to https://docs.sqlalchemy.org/en/21/orm/extensions/asyncio.html#using-multiple-asyncio-event-loops for more details. # pylint: disable=line-too-long
                    _postgres_engine_cache[cache_key] = (
                        sqlalchemy_async.create_async_engine(
                            # The URL is used only for dialect selection;
                            # all connection params come from async_creator.
                            'postgresql+asyncpg://',
                            poolclass=sqlalchemy.NullPool,
                            async_creator=_make_asyncpg_creator(conn_string)))
                elif pool_size == 0 or (direct and pooler_configured()):
                    if direct and pooler_configured():
                        role = sql_metrics.DB_STATE_DIRECT
                    # NullPool: no persistent connections. Used when no pool
                    # size is configured, and — crucially — for the direct
                    # engine when a pooler IS configured. The direct engine
                    # then only serves brief advisory-lock holds and one-time
                    # startup migrations; a reuse pool (QueuePool) would pin
                    # one idle direct backend per process for the process's
                    # whole life, defeating the pooling (each process would
                    # keep a direct connection on top of its pooled one). With
                    # NullPool the direct path opens a connection only while a
                    # lock or migration actively needs it and closes it after.
                    _postgres_engine_cache[cache_key] = (
                        sqlalchemy.create_engine(psycopg2_url(conn_string),
                                                 poolclass=sqlalchemy.NullPool))
                elif db_connection_pool_is_elastic():
                    # Same concurrency ceiling as the QueuePool below, but
                    # burst connections stay open until they sit idle.
                    _postgres_engine_cache[cache_key] = (
                        sqlalchemy.create_engine(
                            psycopg2_url(conn_string),
                            poolclass=elastic_pool.ElasticQueuePool,
                            pool_size=pool_size +
                            get_db_connection_pool_max_overflow(pool_size),
                            min_size=pool_size,
                            idle_timeout=(
                                get_db_connection_pool_idle_timeout_seconds()),
                            pool_pre_ping=True,
                            pool_recycle=1800))
                else:
                    # Sync engines can safely use QueuePool for connection reuse
                    _postgres_engine_cache[cache_key] = (
                        sqlalchemy.create_engine(
                            psycopg2_url(conn_string),
                            poolclass=sqlalchemy.pool.QueuePool,
                            pool_size=pool_size,
                            max_overflow=get_db_connection_pool_max_overflow(
                                pool_size),
                            pool_pre_ping=True,
                            pool_recycle=1800))
                sql_metrics.install(_postgres_engine_cache[cache_key], role)
                _install_idle_in_transaction_timeout(
                    _postgres_engine_cache[cache_key])
            engine = _postgres_engine_cache[cache_key]
    else:
        assert db_name is not None, 'db_name must be provided for SQLite'
        db_path = runtime_utils.get_runtime_dir_path(f'.sky/{db_name}.db')
        pathlib.Path(db_path).parents[0].mkdir(parents=True, exist_ok=True)
        if async_engine:
            # This is an AsyncEngine, instead of a (normal, synchronous) Engine,
            # so we should not put it in the cache. Instead, just return.
            async_sqlite_engine = sqlalchemy_async.create_async_engine(
                'sqlite+aiosqlite:///' + db_path,
                connect_args={'timeout': _DB_TIMEOUT_S})
            sql_metrics.install(async_sqlite_engine, f'sqlite_{db_name}')
            return async_sqlite_engine
        if db_path not in _sqlite_engine_cache:
            _sqlite_engine_cache[db_path] = sqlalchemy.create_engine(
                'sqlite:///' + db_path, connect_args={'timeout': _DB_TIMEOUT_S})
            sql_metrics.install(_sqlite_engine_cache[db_path],
                                f'sqlite_{db_name}')
        engine = _sqlite_engine_cache[db_path]
    return engine


def get_lock_engine() -> sqlalchemy.engine.Engine:
    """Return the direct, unpooled engine used by advisory locks."""
    return get_engine(None, direct=True, no_pool=True)
