"""Logging utilities."""
import builtins
import contextlib
from datetime import datetime
import logging
import os
import sys
import threading
from typing import Optional, Tuple

import colorama

from sky.skylet import constants
from sky.skylet import runtime_utils
from sky.utils import context
from sky.utils import env_options
from sky.utils import rich_utils

# UX: Should we show logging prefixes and some extra information in optimizer?
_FORMAT = ('%(levelname).1s %(asctime)s.%(msecs)03d PID=%(process)d '
           '%(filename)s:%(lineno)d] %(message)s')
_DATE_FORMAT = '%m-%d %H:%M:%S'
_SENSITIVE_LOGGER = ['sky.provisioner', 'sky.optimizer']

DEBUG_LOG_DIR = runtime_utils.expanduser('~/.sky/api_server/request_debug_logs')

DEBUG = logging.DEBUG
INFO = logging.INFO
WARNING = logging.WARNING
ERROR = logging.ERROR
CRITICAL = logging.CRITICAL

# Values to leave out of the logs, see register_sensitive_value(). Limited to
# the most recent ones, as each of them is looked up in every log message.
_MAX_SENSITIVE_VALUES = 1000
_sensitive_values: Tuple[str, ...] = ()


def _show_logging_prefix():
    return env_options.Options.SHOW_DEBUG_INFO.get(
    ) or not env_options.Options.MINIMIZE_LOGGING.get()


def register_sensitive_value(value: str) -> None:
    """Redacts a value in everything that this process logs from now on.

    This is for a credential that ends up in places SkyPilot logs as a matter
    of course, e.g. an access token that a cloud takes as the SSH username.
    """
    global _sensitive_values
    if value and value not in _sensitive_values:
        # Replace the tuple instead of changing a list in place, because other
        # threads may be iterating over it.
        _sensitive_values = (*_sensitive_values, value)[-_MAX_SENSITIVE_VALUES:]


def redact(text: str) -> str:
    """Replaces the registered sensitive values in a text."""
    for value in _sensitive_values:
        text = text.replace(value, '<redacted>')
    return text


class NewLineFormatter(logging.Formatter):
    """Adds logging prefix to newlines to align multi-line messages.

    It also redacts the values from register_sensitive_value().
    """

    def __init__(self, fmt, datefmt=None, dim=False):
        logging.Formatter.__init__(self, fmt, datefmt)
        self.dim = dim

    def format(self, record):
        msg = logging.Formatter.format(self, record)
        if record.message != '':
            parts = msg.partition(record.message)
            msg = msg.replace('\n', '\r\n' + parts[0])
            if self.dim:
                msg = colorama.Style.DIM + msg + colorama.Style.RESET_ALL
        return redact(msg)


class EnvAwareHandler(rich_utils.RichSafeStreamHandler):
    """A handler that awares environment variables.

    This handler dynamically reflects the log level from environment variables.
    """

    def __init__(self, stream=None, level=logging.NOTSET, sensitive=False):
        super().__init__(stream)
        self.level = level
        self._sensitive = sensitive

    @property
    def level(self):
        # Only refresh log level if we are in a context, since the log level
        # has already been reloaded eagerly in multi-processing. Refresh again
        # is a no-op and can be avoided.
        # TODO(aylei): unify the mechanism for coroutine context and
        # multi-processing.
        if context.get() is not None:
            if self._sensitive:
                # For sensitive logger, suppress debug log despite the
                # SKYPILOT_DEBUG env var if SUPPRESS_SENSITIVE_LOG is set
                if env_options.Options.SUPPRESS_SENSITIVE_LOG.get():
                    return logging.INFO
            if env_options.Options.SHOW_DEBUG_INFO.get():
                return logging.DEBUG
            else:
                return self._level
        else:
            return self._level

    @level.setter
    def level(self, level):
        # pylint: disable=protected-access
        self._level = logging._checkLevel(level)  # type: ignore[attr-defined]


_root_logger = logging.getLogger('sky')
_default_handler = None
_logging_config = threading.local()

NO_PREFIX_FORMATTER = NewLineFormatter(None, datefmt=_DATE_FORMAT)
FORMATTER = NewLineFormatter(_FORMAT, datefmt=_DATE_FORMAT)
DIM_FORMATTER = NewLineFormatter(_FORMAT, datefmt=_DATE_FORMAT, dim=True)

# All code inside the library should use sky_logging.print()
# rather than print().
# This is to make controlled logging via is_silent() possible:
# in some situation we would like to disable any
# printing/logging.
print = builtins.print  # pylint: disable=redefined-builtin


def _setup_logger():
    _root_logger.setLevel(logging.DEBUG)
    global _default_handler
    if _default_handler is None:
        _default_handler = EnvAwareHandler(sys.stdout)
        if env_options.Options.SHOW_DEBUG_INFO.get():
            _default_handler.setLevel(logging.DEBUG)
        else:
            _default_handler.setLevel(logging.INFO)
        _root_logger.addHandler(_default_handler)
    if _show_logging_prefix():
        _default_handler.setFormatter(FORMATTER)
    else:
        _default_handler.setFormatter(NO_PREFIX_FORMATTER)
    # Setting this will avoid the message
    # being propagated to the parent logger.
    _root_logger.propagate = False
    if env_options.Options.SUPPRESS_SENSITIVE_LOG.get():
        # If the sensitive log is enabled, we reinitialize a new handler
        # and force set the level to INFO to suppress the debug logs
        # for certain loggers.
        for logger_name in _SENSITIVE_LOGGER:
            logger = logging.getLogger(logger_name)
            handler_to_logger = EnvAwareHandler(sys.stdout, sensitive=True)
            logger.addHandler(handler_to_logger)
            logger.setLevel(logging.INFO)
            if _show_logging_prefix():
                handler_to_logger.setFormatter(FORMATTER)
            else:
                handler_to_logger.setFormatter(NO_PREFIX_FORMATTER)
            # Do not propagate to the parent logger to avoid parent
            # logger printing the logs.
            logger.propagate = False


def reload_logger():
    """Reload the logger.

    This ensures that the logger takes the new environment variables,
    such as SKYPILOT_DEBUG.
    """
    global _default_handler
    if _default_handler is not None:
        _root_logger.removeHandler(_default_handler)
    _default_handler = None
    _setup_logger()


# The logger is initialized when the module is imported.
# This is thread-safe as the module is only imported once,
# guaranteed by the Python GIL.
_setup_logger()


def init_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


@contextlib.contextmanager
def set_sky_logging_levels(level: int):
    """Set the logging level for all loggers."""
    # Turn off logger
    previous_levels = {}
    for logger_name in logging.Logger.manager.loggerDict:
        if logger_name.startswith('sky'):
            logger = logging.getLogger(logger_name)
            previous_levels[logger_name] = logger.level
            logger.setLevel(level)
    if level == logging.DEBUG:
        previous_show_debug_info = env_options.Options.SHOW_DEBUG_INFO.get()
        os.environ[env_options.Options.SHOW_DEBUG_INFO.env_key] = '1'
    try:
        yield
    finally:
        # Restore logger
        for logger_name in logging.Logger.manager.loggerDict:
            if logger_name.startswith('sky'):
                logger = logging.getLogger(logger_name)
                try:
                    logger.setLevel(previous_levels[logger_name])
                except KeyError:
                    # New loggers maybe initialized after the context manager,
                    # no need to restore the level.
                    pass
        if level == logging.DEBUG and not previous_show_debug_info:
            os.environ.pop(env_options.Options.SHOW_DEBUG_INFO.env_key)


def logging_enabled(logger: logging.Logger, level: int) -> bool:
    # Note(cooperc): This may return true in a lot of cases where we won't
    # actually log anything, since the log level is set on the handler in
    # _setup_logger. To skip building an expensive message, use will_log.
    return logger.getEffectiveLevel() <= level


def will_log(logger: logging.Logger, level: int) -> bool:
    """Whether a record at ``level`` reaches a handler that would emit it.

    ``_setup_logger`` keeps the loggers at DEBUG and sets the level on the
    handlers, so check those, the way ``Logger.callHandlers`` walks them.
    """
    if not isinstance(logger, logging.Logger):
        # A stand-in (e.g. a test double) has no real handler chain to walk.
        return logging_enabled(logger, level)
    if not logger.isEnabledFor(level):
        return False
    current: Optional[logging.Logger] = logger
    found = False
    while isinstance(current, logging.Logger):
        for handler in current.handlers:
            found = True
            if level >= handler.level:
                return True
        if not current.propagate:
            break
        current = current.parent
    # With no handler on the path, logging falls back to `lastResort`.
    return (not found and logging.lastResort is not None and
            level >= logging.lastResort.level)


@contextlib.contextmanager
def silent(should_silence: bool = True):
    """Make all sky_logging.print() and logger.{info, warning...} silent.

    We preserve the ERROR level logging, so that errors are
    still printed.

    Args:
        should_silence: Whether to actually suppress the logging. If False, this
            is a no-op context manager. Provided for convenience when we want to
            suppress logging conditionally.
    """
    if not should_silence:
        yield
        return

    global print
    previous_level = _root_logger.level
    previous_is_silent = is_silent()
    previous_print = print

    # Turn off logger
    _root_logger.setLevel(logging.ERROR)
    _logging_config.is_silent = True
    print = lambda *args, **kwargs: None
    try:
        yield
    finally:
        # Restore logger
        print = previous_print
        _root_logger.setLevel(previous_level)
        _logging_config.is_silent = previous_is_silent


def is_silent():
    if not hasattr(_logging_config, 'is_silent'):
        # Should not set it globally, as the global assignment
        # will be executed only once if the module is imported
        # in the main thread, and will not be executed in other
        # threads.
        _logging_config.is_silent = False
    return _logging_config.is_silent


def get_run_timestamp() -> str:
    return 'sky-' + datetime.now().strftime('%Y-%m-%d-%H-%M-%S-%f')


def generate_tmp_logging_file_path(file_name: str) -> str:
    """Generate an absolute path of a tmp file for logging."""
    run_timestamp = get_run_timestamp()
    log_dir = os.path.join(constants.SKY_LOGS_DIRECTORY, run_timestamp)
    log_path = os.path.expanduser(os.path.join(log_dir, file_name))

    return log_path


class _OncePerRecordFilter(logging.Filter):
    """Passes each record once, for a handler attached at two levels."""

    def filter(self, record: logging.LogRecord) -> bool:
        seen = record.__dict__.setdefault('_sky_once_filters', set())
        if id(self) in seen:
            return False
        seen.add(id(self))
        return True


def attach_to_sky_and_provision(handler: logging.Handler) -> None:
    """Attaches ``handler`` to ``sky`` and ``sky.provision``.

    ``sky.provision`` stops propagating during a provision, so the direct
    attachment is what captures provision logs then; at other times its
    records also propagate to ``sky``, and the filter keeps them single.
    """
    handler.addFilter(_OncePerRecordFilter())
    _root_logger.addHandler(handler)
    logging.getLogger('sky.provision').addHandler(handler)


def detach_from_sky_and_provision(handler: logging.Handler) -> None:
    _root_logger.removeHandler(handler)
    logging.getLogger('sky.provision').removeHandler(handler)


@contextlib.contextmanager
def add_debug_log_handler(request_id: str):
    if os.getenv(constants.ENV_VAR_ENABLE_REQUEST_DEBUG_LOGGING) != 'true':
        yield
        return

    os.makedirs(DEBUG_LOG_DIR, exist_ok=True)
    log_path = os.path.join(DEBUG_LOG_DIR, f'{request_id}.log')
    try:
        debug_log_handler = logging.FileHandler(log_path)
        debug_log_handler.setFormatter(FORMATTER)
        debug_log_handler.setLevel(logging.DEBUG)
        attach_to_sky_and_provision(debug_log_handler)
        logging.getLogger('sky.provision').setLevel(logging.DEBUG)
        yield
    finally:
        detach_from_sky_and_provision(debug_log_handler)
        debug_log_handler.close()
