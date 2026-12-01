"""Constants for the database schemas."""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import typing
from typing import Optional

import filelock

from sky import sky_logging
from sky.adaptors import common as adaptors_common
from sky.skylet import constants
from sky.utils.db import sqlalchemy_deps

_SA_MSG = sqlalchemy_deps.SQLALCHEMY_INSTALL_MSG
if typing.TYPE_CHECKING:
    import alembic.command as alembic_command
    import alembic.config as _alembic_config
    import alembic.runtime.migration as migration
    import sqlalchemy
else:
    alembic_command = adaptors_common.LazyImport('alembic.command',
                                                 import_error_message=_SA_MSG)
    # alembic.config.Config is a class - LazyImport module then Config attr
    _alembic_config = adaptors_common.LazyImport('alembic.config',
                                                 import_error_message=_SA_MSG)
    migration = adaptors_common.LazyImport('alembic.runtime.migration',
                                           import_error_message=_SA_MSG)
    sqlalchemy = adaptors_common.LazyImport('sqlalchemy',
                                            import_error_message=_SA_MSG)


def _alembic_config_cls():
    return _alembic_config.Config


logger = sky_logging.init_logger(__name__)

DB_INIT_LOCK_TIMEOUT_SECONDS = 10

# Serialize all Alembic migrations within a process. Alembic's
# EnvironmentContext stores the active migration context in a module-level
# global (alembic.context._proxy), not in threading.local(). Concurrent
# alembic.command.upgrade() calls from different threads overwrite each
# other's proxy, corrupting migration state. The per-section file locks
# (db_lock) only protect the same section across OS processes; they don't
# prevent two threads from running different sections concurrently within
# the same process.
_alembic_thread_lock = threading.Lock()

GLOBAL_USER_STATE_DB_NAME = 'state_db'
GLOBAL_USER_STATE_VERSION = '028'  # storage user_hash and workspace
GLOBAL_USER_STATE_LOCK_PATH = f'~/.sky/locks/.{GLOBAL_USER_STATE_DB_NAME}.lock'

SPOT_JOBS_DB_NAME = 'spot_jobs_db'
SPOT_JOBS_VERSION = '038'  # per-task accelerators for finished-job Telemetry
SPOT_JOBS_LOCK_PATH = f'~/.sky/locks/.{SPOT_JOBS_DB_NAME}.lock'

SERVE_DB_NAME = 'serve_db'
SERVE_VERSION = '006'  # add workspace column to services
SERVE_LOCK_PATH = f'~/.sky/locks/.{SERVE_DB_NAME}.lock'

SKYPILOT_CONFIG_DB_NAME = 'sky_config_db'
SKYPILOT_CONFIG_VERSION = '001'  # initial alembic for config_yaml table
SKYPILOT_CONFIG_LOCK_PATH = f'~/.sky/locks/.{SKYPILOT_CONFIG_DB_NAME}.lock'

KV_CACHE_DB_NAME = 'kv_cache_db'
KV_CACHE_VERSION = '001'  # initial kv_cache table for AWS AMIs
KV_CACHE_LOCK_PATH = f'~/.sky/locks/.{KV_CACHE_DB_NAME}.lock'

RECIPES_DB_NAME = 'recipes_db'
RECIPES_VERSION = '002'
RECIPES_LOCK_PATH = f'~/.sky/locks/.{RECIPES_DB_NAME}.lock'


@contextlib.contextmanager
def db_lock(db_name: str):
    lock_path = os.path.expanduser(f'~/.sky/locks/.{db_name}.lock')
    try:
        with filelock.FileLock(lock_path, timeout=DB_INIT_LOCK_TIMEOUT_SECONDS):
            yield
    except filelock.Timeout as e:
        raise RuntimeError(f'Failed to initialize database due to a timeout '
                           f'when trying to acquire the lock at '
                           f'{lock_path}. '
                           'Please try again or manually remove the lock '
                           f'file if you believe it is stale.') from e


def get_alembic_config(engine: sqlalchemy.engine.Engine,
                       section: str,
                       alembic_ini_path: Optional[str] = None):
    """Get Alembic configuration for the given section.

    Args:
        engine: SQLAlchemy engine for the database.
        section: Alembic section name (e.g., 'state_db' or 'spot_jobs_db').
        alembic_ini_path: Optional path to a custom alembic.ini file.
            If not provided, uses the default SkyPilot alembic.ini.
    """
    if alembic_ini_path is None:
        # Default to SkyPilot's alembic.ini
        alembic_ini_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            'setup_files', 'alembic.ini')
    alembic_cfg = _alembic_config.Config(alembic_ini_path, ini_section=section)

    # Override the database URL to match SkyPilot's current connection
    # Use render_as_string to get the full URL with password
    url = engine.url.render_as_string(hide_password=False)
    # Replace % with %% to escape the % character in the URL
    # set_section_option uses variable interpolation, which treats % as a
    # special character.
    # any '%' symbol not used for interpolation needs to be escaped.
    url = url.replace('%', '%%')
    alembic_cfg.set_section_option(section, 'sqlalchemy.url', url)

    return alembic_cfg


def needs_upgrade(engine: sqlalchemy.engine.Engine,
                  section: str,
                  target_revision: str,
                  alembic_ini_path: Optional[str] = None):
    """Check if the database needs to be upgraded.

    Args:
        engine: SQLAlchemy engine for the database.
        section: Alembic section to upgrade (e.g., 'state_db' or
        'spot_jobs_db').
        target_revision: Target revision to upgrade to (e.g., '001').
        alembic_ini_path: Optional path to a custom alembic.ini file.
    """
    current_rev = None

    # get alembic config for the given section
    alembic_config = get_alembic_config(engine, section, alembic_ini_path)
    version_table = alembic_config.get_section_option(
        alembic_config.config_ini_section, 'version_table', 'alembic_version')

    with engine.connect() as connection:
        context = migration.MigrationContext.configure(
            connection, opts={'version_table': version_table})
        current_rev = context.get_current_revision()

    target_rev_num = int(target_revision)
    if current_rev is None:
        if os.environ.get(constants.ENV_VAR_IS_SKYPILOT_SERVER) is not None:
            logger.debug(f'{section} database currently uninitialized, '
                         f'targeting revision {target_rev_num}')
        return True

    # Compare revisions - assuming they are numeric strings like '001', '002'
    current_rev_num = int(current_rev)
    if (current_rev_num < target_rev_num and
            os.environ.get(constants.ENV_VAR_IS_SKYPILOT_SERVER) is not None):
        logger.debug(
            f'{section} database currently at revision {current_rev_num}, '
            f'targeting revision {target_rev_num}')

    return current_rev_num < target_rev_num


def safe_alembic_upgrade(engine: sqlalchemy.engine.Engine,
                         section: str,
                         target_revision: str,
                         alembic_ini_path: Optional[str] = None):
    """Upgrade the database if needed. Uses a file lock to ensure
    that only one process tries to upgrade the database at a time.

    Args:
        engine: SQLAlchemy engine for the database.
        section: Alembic section to upgrade (e.g., 'state_db' or
        'spot_jobs_db').
        target_revision: Target revision to upgrade to (e.g., '001').
        alembic_ini_path: Optional path to a custom alembic.ini file.
    """
    # set alembic logger to warning level
    alembic_logger = logging.getLogger('alembic')
    alembic_logger.setLevel(logging.WARNING)

    alembic_config = get_alembic_config(engine, section, alembic_ini_path)

    # only acquire lock if db needs upgrade
    if needs_upgrade(engine, section, target_revision, alembic_ini_path):
        with _alembic_thread_lock:
            with db_lock(section):
                # check again if db needs upgrade in case another
                # process upgraded it while we were waiting for the lock
                if needs_upgrade(engine, section, target_revision,
                                 alembic_ini_path):
                    alembic_command.upgrade(alembic_config, target_revision)
