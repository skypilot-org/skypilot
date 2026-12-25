"""Unit tests for database utilities with SKY_RUNTIME_DIR environment variable."""
import os
import sqlite3
import time
from unittest import mock

import pytest
import pytest_asyncio
import sqlalchemy
from sqlalchemy.ext import asyncio as sqlalchemy_async

from sky.utils.db import db_utils
from sky.utils.db import elastic_pool


def _rendered(url: sqlalchemy.engine.URL) -> str:
    return url.render_as_string(hide_password=False)


class TestSkyRuntimeDirEnvVar:
    """Test that db_utils correctly uses SKY_RUNTIME_DIR for database paths."""

    @pytest.mark.parametrize('use_custom_dir', [False, True])
    def test_get_engine_runtime_dir(self, tmp_path, monkeypatch,
                                    use_custom_dir):
        """Test get_engine respects SKY_RUNTIME_DIR when set."""
        monkeypatch.delenv('SKY_RUNTIME_DIR', raising=False)
        if use_custom_dir:
            monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            db_utils.get_engine(db_name='test')

            call_args = mock_create.call_args
            db_path = call_args[0][0]
            if use_custom_dir:
                expected_path = str(tmp_path / '.sky/test.db')
            else:
                expected_path = os.path.expanduser('~/.sky/test.db')
            assert expected_path in db_path

    def test_get_engine_async_custom_runtime_dir(self, tmp_path, monkeypatch):
        """Test async engine creation uses custom SKY_RUNTIME_DIR."""
        monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))

        with mock.patch(
                'sqlalchemy.ext.asyncio.create_async_engine') as mock_create:
            db_utils.get_engine(db_name='test', async_engine=True)

            call_args = mock_create.call_args
            db_path = call_args[0][0]
            expected_path = str(tmp_path / '.sky/test.db')
            assert expected_path in db_path


class TestSqliteEngineLockTimeout:
    """The SQLite engines wait for the write lock for _DB_TIMEOUT_S."""

    @pytest.fixture(autouse=True)
    def _isolated_engine_cache(self, tmp_path, monkeypatch):
        monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))
        monkeypatch.setattr(db_utils, '_sqlite_engine_cache', {})

    def test_busy_timeout_is_db_timeout(self):
        engine = db_utils.get_engine(db_name='lock_timeout')
        with engine.connect() as conn:
            busy_timeout_ms = conn.execute(
                sqlalchemy.text('PRAGMA busy_timeout')).scalar()
        assert busy_timeout_ms == db_utils._DB_TIMEOUT_S * 1000

    @pytest.mark.asyncio
    async def test_async_busy_timeout_is_db_timeout(self):
        engine = db_utils.get_engine(db_name='lock_timeout', async_engine=True)
        try:
            async with engine.connect() as conn:
                busy_timeout_ms = (await conn.execute(
                    sqlalchemy.text('PRAGMA busy_timeout'))).scalar()
        finally:
            await engine.dispose()
        assert busy_timeout_ms == db_utils._DB_TIMEOUT_S * 1000

    def test_write_fails_when_lock_budget_expires(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_utils, '_DB_TIMEOUT_S', 0.05)
        engine = db_utils.get_engine(db_name='lock_timeout')
        with engine.begin() as conn:
            conn.execute(sqlalchemy.text('CREATE TABLE items (value TEXT)'))
        blocker = sqlite3.connect(tmp_path / '.sky/lock_timeout.db')
        blocker.execute('BEGIN IMMEDIATE')
        try:
            start = time.monotonic()
            with pytest.raises(sqlalchemy.exc.OperationalError,
                               match='database is locked'):
                with engine.begin() as conn:
                    conn.execute(
                        sqlalchemy.text('INSERT INTO items VALUES (1)'))
            # sqlite3's default 5s timeout would exceed this bound.
            assert time.monotonic() - start < 2
        finally:
            blocker.rollback()
            blocker.close()
            engine.dispose()


@pytest_asyncio.fixture
async def isolated_database(tmp_path):
    """Create an isolated SQLiteConn backed by a real SQLite file."""
    db_path = tmp_path / 'db_utils_async.db'

    def create_table(cursor, conn):
        cursor.execute('CREATE TABLE IF NOT EXISTS items ('
                       'id INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT)')
        conn.commit()

    conn = db_utils.SQLiteConn(str(db_path), create_table)
    try:
        yield conn, str(db_path)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_execute_fetchall_async_error_does_not_stall_read_txn(
        isolated_database):
    conn, db_path = isolated_database

    await conn.execute_and_commit_async('INSERT INTO items (value) VALUES (?)',
                                        ('initial',))
    with pytest.raises(sqlite3.OperationalError):
        with mock.patch.object(db_utils,
                               'fault_point',
                               side_effect=sqlite3.OperationalError('BOOM')):
            async with conn.execute_fetchall_async('SELECT * FROM items') as _:
                pass

    # Another connection writes to the database while the failed read is cleaned
    # up to ensure there is no lingering read transaction.
    with sqlite3.connect(db_path) as external_conn:
        external_conn.execute('INSERT INTO items (value) VALUES (?)',
                              ('external',))

    # The original connection should be able to promote to a write txn without
    # hitting "database is locked".
    await conn.execute_and_commit_async('INSERT INTO items (value) VALUES (?)',
                                        ('after_error',))

    async with conn.execute_fetchall_async(
            'SELECT value FROM items ORDER BY id') as rows:
        values = [row[0] for row in rows]

    assert values == ['initial', 'external', 'after_error']


class TestGetEngine:
    """Tests for get_engine function."""

    @pytest.fixture(autouse=True)
    def clear_caches(self, monkeypatch):
        """Clear engine caches before each test."""
        # Clear the module-level caches
        db_utils._postgres_engine_cache.clear()
        db_utils._sqlite_engine_cache.clear()
        # Reset max_connections to default
        db_utils.set_max_connections(0)
        # Ensure we're not in server mode by default
        monkeypatch.delenv('IS_SKYPILOT_SERVER', raising=False)
        monkeypatch.delenv('SKYPILOT_DB_CONNECTION_URI', raising=False)
        monkeypatch.delenv('SKYPILOT_DB_POOL_HOSTPORT', raising=False)
        monkeypatch.delenv('SKYPILOT_DB_POOL_CONNECTION_URI', raising=False)
        monkeypatch.delenv('SKYPILOT_SERVER_DB_CONNECTION_POOL_SIZE',
                           raising=False)
        monkeypatch.delenv('SKYPILOT_SERVER_DB_CONNECTION_POOL_MAX_OVERFLOW',
                           raising=False)

    def test_sqlite_sync_engine_creation(self, tmp_path, monkeypatch):
        """Test SQLite sync engine is created correctly."""
        monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            engine = db_utils.get_engine(db_name='test_db')

            mock_create.assert_called_once()
            call_args = mock_create.call_args
            assert 'sqlite:///' in call_args[0][0]
            assert 'test_db.db' in call_args[0][0]
            assert engine == mock_engine

    def test_sqlite_sync_engine_caching(self, tmp_path, monkeypatch):
        """Test SQLite sync engine is cached and reused."""
        monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            engine1 = db_utils.get_engine(db_name='cached_db')
            engine2 = db_utils.get_engine(db_name='cached_db')

            # Should only create once
            assert mock_create.call_count == 1
            assert engine1 is engine2

    def test_sqlite_async_engine_creation(self, tmp_path, monkeypatch):
        """Test SQLite async engine is created correctly."""
        monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))

        with mock.patch(
                'sqlalchemy.ext.asyncio.create_async_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            engine = db_utils.get_engine(db_name='async_db', async_engine=True)

            mock_create.assert_called_once()
            call_args = mock_create.call_args
            assert 'sqlite+aiosqlite:///' in call_args[0][0]
            assert 'async_db.db' in call_args[0][0]
            assert call_args[1]['connect_args'] == {
                'timeout': db_utils._DB_TIMEOUT_S
            }
            assert engine == mock_engine

    def test_sqlite_async_engine_not_cached(self, tmp_path, monkeypatch):
        """Test SQLite async engines are NOT cached (unlike sync engines)."""
        monkeypatch.setenv('SKY_RUNTIME_DIR', str(tmp_path))

        with mock.patch(
                'sqlalchemy.ext.asyncio.create_async_engine') as mock_create:
            mock_engine1 = mock.MagicMock()
            mock_engine2 = mock.MagicMock()
            mock_create.side_effect = [mock_engine1, mock_engine2]

            engine1 = db_utils.get_engine(db_name='async_db', async_engine=True)
            engine2 = db_utils.get_engine(db_name='async_db', async_engine=True)

            # Async SQLite engines are NOT cached, so create should be called twice
            assert mock_create.call_count == 2
            assert engine1 is not engine2

    def test_sqlite_db_name_required(self, monkeypatch):
        """Test that db_name is required for SQLite."""
        monkeypatch.delenv('IS_SKYPILOT_SERVER', raising=False)

        with pytest.raises(AssertionError,
                           match='db_name must be provided for SQLite'):
            db_utils.get_engine(db_name=None)

    def test_postgres_sync_engine_creation_with_nullpool(self, monkeypatch):
        """Test Postgres sync engine with NullPool when max_connections=0."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')
        db_utils.set_max_connections(0)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            engine = db_utils.get_engine(db_name='ignored')

            mock_create.assert_called_once()
            call_args = mock_create.call_args
            assert _rendered(call_args[0][0]) == (
                'postgresql+psycopg2://user:pass@localhost/db')
            assert call_args[1]['poolclass'] == sqlalchemy.NullPool
            assert engine == mock_engine

    def test_postgres_sync_engine_creation_with_queuepool(self, monkeypatch):
        """Test Postgres sync engine with QueuePool when max_connections>0."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')
        db_utils.set_max_connections(10)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            engine = db_utils.get_engine(db_name='ignored')

            mock_create.assert_called_once()
            call_args = mock_create.call_args
            assert _rendered(call_args[0][0]) == (
                'postgresql+psycopg2://user:pass@localhost/db')
            assert call_args[1]['poolclass'] == sqlalchemy.pool.QueuePool
            assert call_args[1]['pool_size'] == 10
            assert call_args[1]['max_overflow'] == 0  # max(0, 5-10)
            assert call_args[1]['pool_pre_ping'] is True
            assert call_args[1]['pool_recycle'] == 1800
            assert engine == mock_engine

    def test_postgres_no_pool_engine_is_nullpool_with_bounded_connect(
            self, monkeypatch):
        """no_pool returns a NullPool engine with a bounded connect phase,
        even when a pool size is configured (which would otherwise pick
        QueuePool)."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')
        db_utils.set_max_connections(10)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.return_value = mock.MagicMock()

            db_utils.get_engine(None, direct=True, no_pool=True)

            mock_create.assert_called_once()
            call_args = mock_create.call_args
            assert call_args[1]['poolclass'] == sqlalchemy.NullPool
            assert call_args[1]['connect_args'] == {
                'connect_timeout': db_utils._NO_POOL_CONNECT_TIMEOUT_SECONDS
            }

    def test_postgres_no_pool_direct_bypasses_pooler_and_default_engine(
            self, monkeypatch):
        """no_pool+direct connects to the direct URI (not the pooler rewrite)
        and is cached separately from the default engine, so the two never
        share pool state."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@h:5432/db')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        db_utils.set_max_connections(10)

        default = db_utils.get_engine(None)
        nopool = db_utils.get_engine(None, direct=True, no_pool=True)

        assert nopool is not default
        # The default engine routes through the pooler; no_pool goes direct.
        assert '127.0.0.1:6432' in str(default.url)
        assert 'h:5432' in str(nopool.url)
        assert isinstance(nopool.pool, sqlalchemy.NullPool)
        # Both are cached: repeat calls return the same objects.
        assert db_utils.get_engine(None) is default
        assert db_utils.get_engine(None, direct=True, no_pool=True) is nopool

    def test_postgres_sync_engine_queuepool_max_overflow_calculation(
            self, monkeypatch):
        """Test max_overflow calculation with different pool sizes."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')

        # Test with pool_size=2, max_overflow should be 3
        db_utils.set_max_connections(2)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            db_utils.get_engine(db_name='ignored')

            call_args = mock_create.call_args
            assert call_args[1]['max_overflow'] == 3  # max(0, 5-2)

    def test_postgres_async_engine_creation(self, monkeypatch):
        """Test Postgres async engine uses asyncpg and NullPool."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')

        with mock.patch(
                'sqlalchemy.ext.asyncio.create_async_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            engine = db_utils.get_engine(db_name='ignored', async_engine=True)

            mock_create.assert_called_once()
            call_args = mock_create.call_args
            # URL is just the dialect placeholder; all connection params
            # are supplied via async_creator (see _make_asyncpg_creator).
            assert call_args[0][0] == 'postgresql+asyncpg://'
            assert call_args[1]['poolclass'] == sqlalchemy.NullPool
            assert callable(call_args[1].get('async_creator'))
            assert engine == mock_engine

    @pytest.mark.asyncio
    async def test_postgres_async_engine_does_not_leak_libpq_kwargs_to_asyncpg(
            self, monkeypatch):
        """End-to-end check: with a sslmode-bearing URI, real SQLAlchemy
        must not forward libpq query params as kwargs to asyncpg.connect.

        Without the fix in ``get_engine``, SQLAlchemy's asyncpg dialect
        parses the URL into kwargs and calls
        ``asyncpg.connect(host=..., port=..., ..., sslmode='require')``,
        which asyncpg rejects with
        ``unexpected keyword argument 'sslmode'``. We exercise the real
        SQLAlchemy stack with ``asyncpg.connect`` mocked at the boundary
        and inspect how it was actually called.

        See https://github.com/sqlalchemy/sqlalchemy/issues/6275.
        """
        libpq_uri = 'postgresql://user:pass@localhost/db?sslmode=require'
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI', libpq_uri)

        # Mock asyncpg.connect at the integration boundary. Returning an
        # AsyncMock connection lets SQLAlchemy's adapter wrap it without
        # immediately exploding; downstream operations on the mock may
        # fail, but we only care about how asyncpg.connect itself was
        # invoked (the failure point of the bug).
        with mock.patch('asyncpg.connect',
                        new_callable=mock.AsyncMock) as mock_connect:
            mock_connect.return_value = mock.AsyncMock()

            engine = db_utils.get_engine(db_name='ignored', async_engine=True)

            try:
                async with engine.connect():
                    pass
            except Exception:  # pylint: disable=broad-except
                # SQLAlchemy will likely fail to use the mocked connection
                # past the connect() call. That's fine — asyncpg.connect
                # has already been invoked and the call args captured.
                pass

        mock_connect.assert_called()
        _, call_kwargs = mock_connect.call_args_list[0]
        forbidden_libpq_kwargs = {
            'sslmode', 'sslcert', 'sslkey', 'sslrootcert', 'sslcrl'
        }
        leaked = forbidden_libpq_kwargs & set(call_kwargs)
        assert not leaked, (
            f'libpq query params leaked as kwargs to asyncpg.connect: '
            f'{sorted(leaked)}. asyncpg only accepts these inside a DSN '
            f'string. Full call kwargs: {call_kwargs!r}')

    def test_postgres_engine_caching(self, monkeypatch):
        """Test Postgres sync engines are cached and reused."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')
        db_utils.set_max_connections(0)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            engine1 = db_utils.get_engine(db_name='ignored')
            engine2 = db_utils.get_engine(db_name='any_name')

            # Should only create once regardless of db_name
            assert mock_create.call_count == 1
            assert engine1 is engine2

    def test_postgres_async_engine_caching(self, monkeypatch):
        """Test Postgres async engines are cached and reused."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')

        with mock.patch(
                'sqlalchemy.ext.asyncio.create_async_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            engine1 = db_utils.get_engine(db_name='ignored', async_engine=True)
            engine2 = db_utils.get_engine(db_name='any_name', async_engine=True)

            # Should only create once regardless of db_name
            assert mock_create.call_count == 1
            assert engine1 is engine2

    def test_postgres_sync_and_async_engines_cached_separately(
            self, monkeypatch):
        """Test sync and async Postgres engines are cached separately."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')
        db_utils.set_max_connections(0)

        with mock.patch('sqlalchemy.create_engine') as mock_sync_create, \
             mock.patch('sqlalchemy.ext.asyncio.create_async_engine') as mock_async_create:
            mock_sync_engine = mock.MagicMock()
            mock_async_engine = mock.MagicMock()
            mock_sync_create.return_value = mock_sync_engine
            mock_async_create.return_value = mock_async_engine

            sync_engine = db_utils.get_engine(db_name='ignored')
            async_engine = db_utils.get_engine(db_name='ignored',
                                               async_engine=True)

            assert mock_sync_create.call_count == 1
            assert mock_async_create.call_count == 1
            assert sync_engine is not async_engine

    def test_postgres_db_name_ignored(self, monkeypatch):
        """Test that db_name is ignored when using Postgres."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')
        db_utils.set_max_connections(0)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            # db_name can be None or any value for Postgres
            engine1 = db_utils.get_engine(db_name=None)
            engine2 = db_utils.get_engine(db_name='some_db')
            engine3 = db_utils.get_engine(db_name='other_db')

            # All should return the same cached engine
            assert engine1 is engine2 is engine3
            assert mock_create.call_count == 1

    def test_env_var_is_skypilot_server_required_for_postgres(
            self, monkeypatch):
        """Test IS_SKYPILOT_SERVER env var is required for Postgres mode."""
        # Only set DB_CONNECTION_URI, not IS_SKYPILOT_SERVER
        monkeypatch.delenv('IS_SKYPILOT_SERVER', raising=False)
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            # Should fall back to SQLite mode since IS_SKYPILOT_SERVER is not set
            with pytest.raises(AssertionError,
                               match='db_name must be provided'):
                db_utils.get_engine(db_name=None)

    def test_directory_created_for_sqlite(self, tmp_path, monkeypatch):
        """Test that parent directory is created for SQLite database."""
        runtime_dir = tmp_path / 'nonexistent' / 'path'
        monkeypatch.setenv('SKY_RUNTIME_DIR', str(runtime_dir))

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_engine = mock.MagicMock()
            mock_create.return_value = mock_engine

            db_utils.get_engine(db_name='test_db')

            # Parent directory should be created
            expected_dir = runtime_dir / '.sky'
            assert expected_dir.exists()

    def test_pool_hostport_rewrites_default_engine(self, monkeypatch):
        """With a pooler configured, the default engine uses the pooled URI."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@10.0.0.5:5432/db')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        db_utils.set_max_connections(1)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.return_value = mock.MagicMock()
            db_utils.get_engine(db_name='ignored')

            assert _rendered(mock_create.call_args[0][0]) == (
                'postgresql+psycopg2://user:pass@127.0.0.1:6432/db'
                '?sslmode=disable')

    def test_direct_bypasses_pooler(self, monkeypatch):
        """direct=True keeps the raw URI even when a pooler is configured."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@10.0.0.5:5432/db')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        db_utils.set_max_connections(1)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.return_value = mock.MagicMock()
            db_utils.get_engine(db_name='ignored', direct=True)

            assert _rendered(mock_create.call_args[0][0]) == (
                'postgresql+psycopg2://user:pass@10.0.0.5:5432/db')

    def test_pooled_and_direct_engines_cached_separately(self, monkeypatch):
        """Pooled and direct engines are distinct entries in the cache."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@10.0.0.5:5432/db')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        db_utils.set_max_connections(1)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.side_effect = lambda *a, **k: mock.MagicMock()
            pooled = db_utils.get_engine(db_name='ignored')
            direct = db_utils.get_engine(db_name='ignored', direct=True)

            # Two distinct conn strings -> two engines, two create calls.
            assert mock_create.call_count == 2
            assert pooled is not direct

    def test_no_pooler_direct_equals_pooled(self, monkeypatch):
        """Without a pooler, direct and default resolve to the same engine."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@10.0.0.5:5432/db')
        db_utils.set_max_connections(1)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.side_effect = lambda *a, **k: mock.MagicMock()
            default = db_utils.get_engine(db_name='ignored')
            direct = db_utils.get_engine(db_name='ignored', direct=True)

            assert mock_create.call_count == 1
            assert default is direct

    def test_direct_engine_uses_nullpool_when_pooler_configured(
            self, monkeypatch):
        """With a pooler, the direct engine is NullPool (no idle backend);
        the pooled engine stays QueuePool."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@10.0.0.5:5432/db')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        db_utils.set_max_connections(1)

        pools = {}

        def rec(conn, **kw):
            pools[_rendered(conn)] = kw.get('poolclass')
            return mock.MagicMock()

        with mock.patch('sqlalchemy.create_engine', side_effect=rec):
            db_utils.get_engine(db_name='ignored')  # pooled
            db_utils.get_engine(db_name='ignored', direct=True)  # direct

        assert pools['postgresql+psycopg2://user:pass@127.0.0.1:6432/db'
                     '?sslmode=disable'] == sqlalchemy.pool.QueuePool
        assert pools['postgresql+psycopg2://user:pass@10.0.0.5:5432/db'] == (
            sqlalchemy.NullPool)

    def test_direct_engine_uses_queuepool_when_no_pooler(self, monkeypatch):
        """Without a pooler, direct=True keeps QueuePool (no separate engine);
        order-independent — creating the direct one first must not force
        NullPool onto the shared engine."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@10.0.0.5:5432/db')
        db_utils.set_max_connections(1)

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.side_effect = lambda *a, **k: mock.MagicMock()
            db_utils.get_engine(db_name='ignored', direct=True)
            assert mock_create.call_args[1]['poolclass'] == (
                sqlalchemy.pool.QueuePool)


class TestDbConnectionPoolSizeOverride:
    """Tests for the SKYPILOT_SERVER_DB_CONNECTION_POOL_SIZE override."""

    _ENV = 'SKYPILOT_SERVER_DB_CONNECTION_POOL_SIZE'
    _OVERFLOW_ENV = 'SKYPILOT_SERVER_DB_CONNECTION_POOL_MAX_OVERFLOW'

    @pytest.fixture(autouse=True)
    def clear_state(self, monkeypatch):
        db_utils._postgres_engine_cache.clear()
        db_utils.set_max_connections(0)
        monkeypatch.delenv(self._ENV, raising=False)
        monkeypatch.delenv(self._OVERFLOW_ENV, raising=False)
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')
        monkeypatch.delenv('SKYPILOT_DB_POOL_HOSTPORT', raising=False)
        monkeypatch.delenv('SKYPILOT_DB_POOL_CONNECTION_URI', raising=False)
        yield
        db_utils._postgres_engine_cache.clear()
        db_utils.set_max_connections(0)

    @pytest.mark.parametrize('value', ['', '   '])
    def test_unset_or_blank_defers_to_the_derived_budget(
            self, monkeypatch, value):
        db_utils.set_max_connections(3)
        assert db_utils.get_db_connection_pool_size() == 3
        monkeypatch.setenv(self._ENV, value)
        assert db_utils.get_db_connection_pool_size() == 3

    def test_override_wins_over_the_derived_budget(self, monkeypatch):
        db_utils.set_max_connections(3)
        monkeypatch.setenv(self._ENV, '7')
        assert db_utils.get_db_connection_pool_size() == 7

    def test_override_of_zero_disables_pooling(self, monkeypatch):
        db_utils.set_max_connections(3)
        monkeypatch.setenv(self._ENV, '0')
        assert db_utils.get_db_connection_pool_size() == 0

    @pytest.mark.parametrize('value', ['abc', '1.5', '2 connections'])
    def test_non_integer_is_refused(self, monkeypatch, value):
        monkeypatch.setenv(self._ENV, value)
        with pytest.raises(ValueError, match='not an integer'):
            db_utils.get_db_connection_pool_size()

    def test_negative_is_refused(self, monkeypatch):
        monkeypatch.setenv(self._ENV, '-1')
        with pytest.raises(ValueError, match='non-negative'):
            db_utils.get_db_connection_pool_size()

    def test_engine_pools_without_the_process_setting_a_budget(
            self, monkeypatch):
        """The override applies to an engine built before the process sets
        its budget -- the case the derived budget cannot reach, since
        get_engine() caches that engine for the life of the process."""
        monkeypatch.setenv(self._ENV, '4')

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.return_value = mock.MagicMock()
            db_utils.get_engine(db_name='ignored')

        call_kwargs = mock_create.call_args[1]
        assert call_kwargs['poolclass'] == sqlalchemy.pool.QueuePool
        assert call_kwargs['pool_size'] == 4
        assert call_kwargs['max_overflow'] == 1  # max(0, 5-4)

    def test_engine_stays_unpooled_when_the_override_is_zero(self, monkeypatch):
        """An explicit 0 keeps NullPool even where the derived budget asked
        for a pool."""
        db_utils.set_max_connections(3)
        monkeypatch.setenv(self._ENV, '0')

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.return_value = mock.MagicMock()
            db_utils.get_engine(db_name='ignored')

        assert mock_create.call_args[1]['poolclass'] == sqlalchemy.NullPool

    @pytest.mark.parametrize('pool_size,expected_overflow', [(1, 4), (4, 1),
                                                             (5, 0), (8, 0)])
    def test_burst_defaults_to_topping_up_to_the_default_concurrency(
            self, pool_size, expected_overflow):
        assert db_utils.get_db_connection_pool_max_overflow(
            pool_size) == expected_overflow

    def test_burst_override_wins_over_the_default(self, monkeypatch):
        """A wide pool can still be given burst room, which the default
        (top up to the default concurrency) would have left at 0."""
        monkeypatch.setenv(self._OVERFLOW_ENV, '20')
        assert db_utils.get_db_connection_pool_max_overflow(8) == 20

    def test_burst_override_of_zero_caps_the_process_at_the_pool(
            self, monkeypatch):
        monkeypatch.setenv(self._OVERFLOW_ENV, '0')
        assert db_utils.get_db_connection_pool_max_overflow(1) == 0

    @pytest.mark.parametrize('value', ['abc', '-1'])
    def test_invalid_burst_is_refused(self, monkeypatch, value):
        monkeypatch.setenv(self._OVERFLOW_ENV, value)
        with pytest.raises(ValueError, match='connections'):
            db_utils.get_db_connection_pool_max_overflow(1)

    def test_engine_takes_both_the_pool_size_and_the_burst(self, monkeypatch):
        monkeypatch.setenv(self._ENV, '2')
        monkeypatch.setenv(self._OVERFLOW_ENV, '20')

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.return_value = mock.MagicMock()
            db_utils.get_engine(db_name='ignored')

        call_kwargs = mock_create.call_args[1]
        assert call_kwargs['poolclass'] == sqlalchemy.pool.QueuePool
        assert call_kwargs['pool_size'] == 2
        assert call_kwargs['max_overflow'] == 20

    def test_burst_alone_leaves_the_derived_budget_in_charge(self, monkeypatch):
        """The burst override sizes the pool the derived budget asked for; it
        does not turn pooling on by itself."""
        monkeypatch.setenv(self._OVERFLOW_ENV, '20')

        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.return_value = mock.MagicMock()
            db_utils.get_engine(db_name='ignored')

        assert mock_create.call_args[1]['poolclass'] == sqlalchemy.NullPool

    def test_direct_engine_stays_unpooled_behind_a_pooler(self, monkeypatch):
        """The override sizes the pooled engine; it does not put a reuse pool
        on the direct engine, which would pin an idle backend per process."""
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        monkeypatch.setenv(self._ENV, '4')

        pools = {}

        def rec(conn, **kwargs):
            pools[_rendered(conn)] = kwargs.get('poolclass')
            return mock.MagicMock()

        with mock.patch('sqlalchemy.create_engine', side_effect=rec):
            db_utils.get_engine(db_name='ignored')
            db_utils.get_engine(db_name='ignored', direct=True)

        assert pools['postgresql+psycopg2://user:pass@127.0.0.1:6432/db?'
                     'sslmode=disable'] == sqlalchemy.pool.QueuePool
        assert pools['postgresql+psycopg2://user:pass@localhost/db'] == (
            sqlalchemy.NullPool)


class TestDbConnectionPoolElastic:
    """Tests for SKYPILOT_SERVER_DB_CONNECTION_POOL_ELASTIC."""

    _ENV = 'SKYPILOT_SERVER_DB_CONNECTION_POOL_ELASTIC'
    _IDLE_ENV = 'SKYPILOT_SERVER_DB_CONNECTION_POOL_IDLE_TIMEOUT_SECONDS'
    _SIZE_ENV = 'SKYPILOT_SERVER_DB_CONNECTION_POOL_SIZE'
    _OVERFLOW_ENV = 'SKYPILOT_SERVER_DB_CONNECTION_POOL_MAX_OVERFLOW'

    @pytest.fixture(autouse=True)
    def clear_state(self, monkeypatch):
        db_utils._postgres_engine_cache.clear()
        db_utils.set_max_connections(0)
        for env in (self._ENV, self._IDLE_ENV, self._SIZE_ENV,
                    self._OVERFLOW_ENV, 'SKYPILOT_DB_POOL_HOSTPORT',
                    'SKYPILOT_DB_POOL_CONNECTION_URI'):
            monkeypatch.delenv(env, raising=False)
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://user:pass@localhost/db')
        yield
        for engine in db_utils._postgres_engine_cache.values():
            engine.dispose()
        db_utils._postgres_engine_cache.clear()
        db_utils.set_max_connections(0)

    def _create_engine_kwargs(self):
        with mock.patch('sqlalchemy.create_engine') as mock_create:
            mock_create.return_value = mock.MagicMock()
            db_utils.get_engine(db_name='ignored')
        return mock_create.call_args[1]

    @pytest.mark.parametrize('value', [None, '', '0', 'false', 'No'])
    def test_off(self, monkeypatch, value):
        if value is not None:
            monkeypatch.setenv(self._ENV, value)
        assert not db_utils.db_connection_pool_is_elastic()

    @pytest.mark.parametrize('value', ['1', 'true', 'YES', ' true '])
    def test_on(self, monkeypatch, value):
        monkeypatch.setenv(self._ENV, value)
        assert db_utils.db_connection_pool_is_elastic()

    def test_non_boolean_is_refused(self, monkeypatch):
        monkeypatch.setenv(self._ENV, 'maybe')
        with pytest.raises(ValueError, match='not a boolean'):
            db_utils.db_connection_pool_is_elastic()

    def test_idle_timeout_defaults(self):
        assert db_utils.get_db_connection_pool_idle_timeout_seconds() == 300

    def test_idle_timeout_override(self, monkeypatch):
        monkeypatch.setenv(self._IDLE_ENV, '60')
        assert db_utils.get_db_connection_pool_idle_timeout_seconds() == 60

    @pytest.mark.parametrize('value', ['abc', '0', '-1', 'inf', 'nan'])
    def test_invalid_idle_timeout_is_refused(self, monkeypatch, value):
        monkeypatch.setenv(self._IDLE_ENV, value)
        with pytest.raises(ValueError, match='seconds'):
            db_utils.get_db_connection_pool_idle_timeout_seconds()

    def test_off_keeps_the_queue_pool(self, monkeypatch):
        monkeypatch.setenv(self._SIZE_ENV, '2')
        kwargs = self._create_engine_kwargs()
        assert kwargs['poolclass'] == sqlalchemy.pool.QueuePool
        assert kwargs['pool_size'] == 2
        assert kwargs['max_overflow'] == 3

    def test_on_keeps_the_ceiling_and_shrinks_to_the_pool_size(
            self, monkeypatch):
        monkeypatch.setenv(self._ENV, 'true')
        monkeypatch.setenv(self._SIZE_ENV, '2')
        kwargs = self._create_engine_kwargs()
        assert kwargs['poolclass'] == elastic_pool.ElasticQueuePool
        assert kwargs['pool_size'] == 5  # 2 + max(0, 5 - 2)
        assert kwargs['min_size'] == 2
        assert kwargs['idle_timeout'] == 300
        assert 'max_overflow' not in kwargs

    def test_on_takes_the_burst_and_idle_overrides(self, monkeypatch):
        monkeypatch.setenv(self._ENV, 'true')
        monkeypatch.setenv(self._SIZE_ENV, '2')
        monkeypatch.setenv(self._OVERFLOW_ENV, '20')
        monkeypatch.setenv(self._IDLE_ENV, '60')
        kwargs = self._create_engine_kwargs()
        assert kwargs['pool_size'] == 22
        assert kwargs['min_size'] == 2
        assert kwargs['idle_timeout'] == 60

    def test_on_leaves_an_unpooled_process_unpooled(self, monkeypatch):
        monkeypatch.setenv(self._ENV, 'true')
        assert self._create_engine_kwargs()['poolclass'] == sqlalchemy.NullPool

    def test_on_leaves_the_direct_engine_unpooled_behind_a_pooler(
            self, monkeypatch):
        monkeypatch.setenv(self._ENV, 'true')
        monkeypatch.setenv(self._SIZE_ENV, '2')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')

        pools = {}

        def rec(conn, **kwargs):
            pools[_rendered(conn)] = kwargs.get('poolclass')
            return mock.MagicMock()

        with mock.patch('sqlalchemy.create_engine', side_effect=rec):
            db_utils.get_engine(db_name='ignored')
            db_utils.get_engine(db_name='ignored', direct=True)

        assert pools['postgresql+psycopg2://user:pass@127.0.0.1:6432/db?'
                     'sslmode=disable'] == elastic_pool.ElasticQueuePool
        assert pools['postgresql+psycopg2://user:pass@localhost/db'] == (
            sqlalchemy.NullPool)

    def test_engine_builds_the_elastic_pool(self, monkeypatch):
        """create_engine hands min_size and idle_timeout to the pool."""
        monkeypatch.setenv(self._ENV, 'true')
        monkeypatch.setenv(self._SIZE_ENV, '1')
        monkeypatch.setenv(self._IDLE_ENV, '60')
        pool = db_utils.get_engine(db_name='ignored').pool
        assert isinstance(pool, elastic_pool.ElasticQueuePool)
        assert pool.size() == 5
        assert pool._min_size == 1
        assert pool._idle_timeout == 60


class TestConnStringResolution:
    """Tests for _rewrite_hostport and _resolve_conn_string."""

    @pytest.fixture(autouse=True)
    def clear_env(self, monkeypatch):
        monkeypatch.delenv('IS_SKYPILOT_SERVER', raising=False)
        monkeypatch.delenv('SKYPILOT_DB_CONNECTION_URI', raising=False)
        monkeypatch.delenv('SKYPILOT_DB_POOL_HOSTPORT', raising=False)
        monkeypatch.delenv('SKYPILOT_DB_POOL_CONNECTION_URI', raising=False)

    @pytest.mark.parametrize('conn_string,expected', [
        ('postgresql://u:p%40ss@h:5432/db?sslmode=require',
         'postgresql+psycopg2://u:p%40ss@h:5432/db?sslmode=require'),
        ('postgresql+psycopg2://u:p@h/db', 'postgresql+psycopg2://u:p@h/db'),
        ('postgresql+psycopg://u:p@h/db', 'postgresql+psycopg://u:p@h/db'),
    ])
    def test_psycopg2_url(self, conn_string, expected):
        assert _rendered(db_utils.psycopg2_url(conn_string)) == expected

    def test_rewrite_preserves_userinfo_and_dbname(self):
        out = db_utils._rewrite_hostport(
            'postgresql://u:p%40ss@10.0.0.5:5432/staging-db', '127.0.0.1:6432')
        assert out == (
            'postgresql://u:p%40ss@127.0.0.1:6432/staging-db?sslmode=disable')

    def test_rewrite_no_userinfo(self):
        out = db_utils._rewrite_hostport('postgresql://10.0.0.5:5432/db',
                                         '127.0.0.1:6432')
        assert out == 'postgresql://127.0.0.1:6432/db?sslmode=disable'

    def test_rewrite_no_explicit_port(self):
        out = db_utils._rewrite_hostport('postgresql://u:p@host/db',
                                         '127.0.0.1:6432')
        assert out == 'postgresql://u:p@127.0.0.1:6432/db?sslmode=disable'

    def test_rewrite_drops_ssl_params_and_forces_disable(self):
        """ssl* params from the direct URI must not reach the plaintext
        pooler; sslmode=disable is set explicitly and the other params are
        kept."""
        out = db_utils._rewrite_hostport(
            'postgresql://u:p@10.0.0.5:5432/db'
            '?sslmode=require&sslrootcert=/x.pem&connect_timeout=10',
            '127.0.0.1:6432')
        assert out == ('postgresql://u:p@127.0.0.1:6432/db'
                       '?connect_timeout=10&sslmode=disable')

    def test_rewrite_no_query_gains_sslmode_disable(self):
        """Even without ssl params in the direct URI, the pooled DSN must
        say sslmode=disable explicitly: URI params take precedence over
        libpq env (e.g. PGSSLMODE), so this makes the pooled connection
        deterministic regardless of process environment."""
        out = db_utils._rewrite_hostport('postgresql://u:p@10.0.0.5:5432/db',
                                         '127.0.0.1:6432')
        assert out == 'postgresql://u:p@127.0.0.1:6432/db?sslmode=disable'

    def test_rewrite_keeps_non_ssl_params(self):
        out = db_utils._rewrite_hostport(
            'postgresql://u:p@10.0.0.5:5432/db'
            '?application_name=sky&sslmode=verify-full', '127.0.0.1:6432')
        assert out == ('postgresql://u:p@127.0.0.1:6432/db'
                       '?application_name=sky&sslmode=disable')

    def test_rewrite_non_postgres_is_noop(self):
        uri = 'sqlite:////var/lib/sky/state.db'
        assert db_utils._rewrite_hostport(uri, '127.0.0.1:6432') == uri

    def test_resolve_none_when_not_server(self, monkeypatch):
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://u:p@h:5432/db')
        assert db_utils._resolve_conn_string(direct=False) is None
        assert db_utils._resolve_conn_string(direct=True) is None

    def test_resolve_direct_when_no_pooler(self, monkeypatch):
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://u:p@h:5432/db')
        assert db_utils._resolve_conn_string(
            direct=False) == 'postgresql://u:p@h:5432/db'

    def test_resolve_rewrites_hostport(self, monkeypatch):
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://u:p@h:5432/db')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        assert db_utils._resolve_conn_string(direct=False) == (
            'postgresql://u:p@127.0.0.1:6432/db?sslmode=disable')
        # direct always bypasses the pooler.
        assert db_utils._resolve_conn_string(
            direct=True) == 'postgresql://u:p@h:5432/db'

    def test_resolve_direct_keeps_ssl_params_untouched(self, monkeypatch):
        """direct=True returns the base URI verbatim, ssl params included,
        even when a pooler hostport is configured."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv(
            'SKYPILOT_DB_CONNECTION_URI',
            'postgresql://u:p@h:5432/db?sslmode=require&sslrootcert=/x.pem')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        assert db_utils._resolve_conn_string(direct=True) == (
            'postgresql://u:p@h:5432/db?sslmode=require&sslrootcert=/x.pem')

    def test_resolve_full_override_wins(self, monkeypatch):
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://u:p@h:5432/db')
        monkeypatch.setenv('SKYPILOT_DB_POOL_HOSTPORT', '127.0.0.1:6432')
        monkeypatch.setenv('SKYPILOT_DB_POOL_CONNECTION_URI',
                           'postgresql://u:p@pooler:6432/db')
        assert db_utils._resolve_conn_string(
            direct=False) == 'postgresql://u:p@pooler:6432/db'

    def test_resolve_full_override_is_verbatim_including_ssl(self, monkeypatch):
        """ENV_VAR_DB_POOL_CONNECTION_URI is the explicit escape hatch (e.g.
        a TLS-terminating or remote pooler): it is used verbatim, including
        any ssl params it carries."""
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://u:p@h:5432/db')
        monkeypatch.setenv(
            'SKYPILOT_DB_POOL_CONNECTION_URI',
            'postgresql://u:p@pooler:6432/db?sslmode=verify-full')
        assert db_utils._resolve_conn_string(direct=False) == (
            'postgresql://u:p@pooler:6432/db?sslmode=verify-full')


class TestIdleInTransactionTimeout:
    """Tests for the per-transaction idle_in_transaction_session_timeout
    bound that get_engine installs on Postgres engines."""

    @staticmethod
    def _begin_listeners(engine):
        return list(engine.dispatch.begin)

    def test_not_installed_on_sqlite(self, tmp_path):
        engine = sqlalchemy.create_engine(
            f'sqlite:///{tmp_path}/idle_tx_sqlite.db')
        before = len(self._begin_listeners(engine))
        db_utils._install_idle_in_transaction_timeout(engine)
        assert len(self._begin_listeners(engine)) == before
        # A real sqlite transaction runs no SET statement.
        statements = []

        @sqlalchemy.event.listens_for(engine, 'before_cursor_execute')
        def _spy(conn, cursor, statement, parameters, context, executemany):
            del conn, cursor, parameters, context, executemany
            statements.append(statement)

        with engine.begin() as conn:
            conn.execute(sqlalchemy.text('select 1'))
        assert not any(s.startswith('SET LOCAL') for s in statements)

    def test_installed_on_postgres_engine_emits_set_local(self):
        # create_engine does not connect, so a Postgres URL is safe here.
        engine = sqlalchemy.create_engine('postgresql+psycopg2://u:p@h/db',
                                          poolclass=sqlalchemy.NullPool)
        before = len(self._begin_listeners(engine))
        db_utils._install_idle_in_transaction_timeout(engine)
        listeners = self._begin_listeners(engine)
        assert len(listeners) == before + 1
        listener = listeners[-1]

        conn = self._fake_connection(autocommit=False)
        listener(conn)
        conn.exec_driver_sql.assert_called_once_with(
            db_utils._IDLE_IN_TRANSACTION_TIMEOUT_SQL)
        # The result is closed so nothing is left unconsumed on the cursor
        # (matters for the asyncpg adapter).
        conn.exec_driver_sql.return_value.close.assert_called_once_with()

    @staticmethod
    def _fake_connection(autocommit: bool) -> mock.MagicMock:
        """A stand-in for sqlalchemy.engine.Connection as the listener sees
        it: a DBAPI connection with an ``autocommit`` attribute."""
        conn = mock.MagicMock()
        conn.connection.dbapi_connection.autocommit = autocommit
        return conn

    def _installed_listener(self):
        engine = sqlalchemy.create_engine('postgresql+psycopg2://u:p@h/db',
                                          poolclass=sqlalchemy.NullPool)
        db_utils._install_idle_in_transaction_timeout(engine)
        return self._begin_listeners(engine)[-1]

    def test_skipped_on_autocommit_connection(self):
        """A transaction-local setting outside a transaction block is a
        no-op, so an autocommit DBAPI connection gets no statement."""
        listener = self._installed_listener()
        conn = self._fake_connection(autocommit=True)
        listener(conn)
        conn.exec_driver_sql.assert_not_called()

    def test_statement_only_lowers_the_timeout(self):
        """The bound is applied only when the value in effect is 0 or looser
        than ours, so a tighter bound is kept whether it came from a
        server/role default, from a caller's SET LOCAL issued before this
        statement (e.g. prepended to it by a before_cursor_execute hook), or
        from one issued after it. That is what makes the statement safe to
        run first in every transaction regardless of other hooks' order."""
        sql = db_utils._IDLE_IN_TRANSACTION_TIMEOUT_SQL
        value = db_utils._IDLE_IN_TRANSACTION_TIMEOUT_MS
        # Transaction-local (SET LOCAL semantics): reset at COMMIT/ROLLBACK,
        # so it cannot leak through a transaction-mode pooler.
        assert ('set_config(\'idle_in_transaction_session_timeout\', '
                f'\'{value}\', true)') in sql
        # Conditional on the value currently in effect for this session, read
        # with current_setting() and compared as an interval (the GUC's text
        # form carries a unit: '0', '30s', '90500ms', '1d').
        assert ('current_setting(\'idle_in_transaction_session_timeout\')'
                '::interval = interval \'0\'') in sql
        assert ('current_setting(\'idle_in_transaction_session_timeout\')'
                f'::interval > interval \'{value} ms\'') in sql
        # Never through pg_settings: that view formats every GUC on each call
        # (~0.8 ms of server CPU per transaction on Postgres 16, ~20x the
        # statement itself), and this runs once per transaction fleet-wide.
        assert 'pg_settings' not in sql
        assert ' FROM ' not in sql.upper()
        # One statement: no `;`, so it is safe for the asyncpg adapter too
        # (extended protocol rejects multi-statement strings).
        assert ';' not in sql

    def test_statement_is_transaction_local_not_session_wide(self):
        # A session-wide SET would leak onto the next client that borrows
        # the server connection through a transaction-mode pooler.
        sql = db_utils._IDLE_IN_TRANSACTION_TIMEOUT_SQL.upper()
        assert 'SET_CONFIG(' in sql and ', TRUE)' in sql
        assert not sql.startswith('SET ')

    def test_installed_on_async_engine_sync_side(self):
        """For an AsyncEngine the listener goes on sync_engine, where
        SQLAlchemy emits connection events."""
        pytest.importorskip('asyncpg')
        engine = sqlalchemy_async.create_async_engine(
            'postgresql+asyncpg://u:p@h/db', poolclass=sqlalchemy.NullPool)
        before = len(self._begin_listeners(engine.sync_engine))
        db_utils._install_idle_in_transaction_timeout(engine)
        assert len(self._begin_listeners(engine.sync_engine)) == before + 1

    def test_timeout_value_is_a_sane_default(self):
        # A minute: far above the milliseconds of in-process work any of our
        # transactions does between statements, far below the time an
        # orphaned row lock needs to stall a thread pool.
        assert db_utils._IDLE_IN_TRANSACTION_TIMEOUT_MS == 60_000

    def test_get_engine_installs_on_postgres(self, monkeypatch):
        monkeypatch.setenv('IS_SKYPILOT_SERVER', 'true')
        monkeypatch.setenv('SKYPILOT_DB_CONNECTION_URI',
                           'postgresql://u:p@h:5432/db')
        monkeypatch.delenv('SKYPILOT_DB_POOL_HOSTPORT', raising=False)
        monkeypatch.delenv('SKYPILOT_DB_POOL_CONNECTION_URI', raising=False)
        db_utils._postgres_engine_cache.clear()
        db_utils.set_max_connections(0)
        try:
            with mock.patch.object(
                    db_utils, '_install_idle_in_transaction_timeout') as inst:
                engine = db_utils.get_engine(None)
                # cached on the second call: installed exactly once.
                assert db_utils.get_engine(None) is engine
            inst.assert_called_once_with(engine)
        finally:
            db_utils._postgres_engine_cache.clear()


@pytest.mark.skipif(not hasattr(os, 'register_at_fork'), reason='needs os.fork')
def test_forked_child_drops_inherited_connections(tmp_path, monkeypatch):
    """A forked child gets a fresh pool; the parent keeps its connections."""
    engine = sqlalchemy.create_engine(f'sqlite:///{tmp_path / "fork.db"}',
                                      poolclass=sqlalchemy.pool.QueuePool)
    monkeypatch.setattr(db_utils, '_sqlite_engine_cache', {'fork': engine})
    monkeypatch.setattr(db_utils, '_postgres_engine_cache', {})
    with engine.connect() as conn:
        conn.exec_driver_sql('SELECT 1')
    parent_pool = engine.pool
    assert parent_pool.checkedin() == 1

    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            if engine.pool is not parent_pool and engine.pool.checkedin() == 0:
                code = 0
        finally:
            os._exit(code)  # pylint: disable=protected-access
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    assert engine.pool is parent_pool
    assert parent_pool.checkedin() == 1
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT 1').scalar() == 1
