"""Unit tests for sky.sky_logging module."""

import io
import logging
from unittest import mock

import pytest

from sky import sky_logging
from sky.utils import context
from sky.utils import env_options


@pytest.fixture
def stream():
    """Fixture to provide a string IO stream."""
    return io.StringIO()


@pytest.fixture
def handler(stream):
    """Fixture to provide an EnvAwareHandler instance."""
    return sky_logging.EnvAwareHandler(stream=stream, level=logging.INFO)


@pytest.fixture
def sensitive_handler(stream):
    """Fixture to provide a sensitive EnvAwareHandler instance."""
    return sky_logging.EnvAwareHandler(stream=stream,
                                       level=logging.INFO,
                                       sensitive=True)


@mock.patch('sky.utils.context.get', return_value=None)
def test_handler_default_level(mock_get, handler, monkeypatch):
    """Test handler's default log level behavior."""
    monkeypatch.setattr(env_options.Options.SHOW_DEBUG_INFO, 'get',
                        lambda: False)
    assert handler.level == logging.INFO
    handler.level = logging.DEBUG
    assert handler.level == logging.DEBUG


@mock.patch('sky.utils.context.get', return_value=context.SkyPilotContext())
def test_handler_with_debug_env(mock_get, handler, monkeypatch):
    """Test handler respects SHOW_DEBUG_INFO env var."""
    # Mock the env var to enable debug
    monkeypatch.setattr(env_options.Options.SHOW_DEBUG_INFO, 'get',
                        lambda: True)
    assert handler.level == logging.DEBUG

    # Mock the env var to disable debug
    monkeypatch.setattr(env_options.Options.SHOW_DEBUG_INFO, 'get',
                        lambda: False)
    assert handler.level == logging.INFO


@mock.patch('sky.utils.context.get', return_value=None)
def test_handler_without_context(mock_get, handler, monkeypatch):
    """Test handler behavior when no context is available."""
    # Even with debug env var set, should return original level
    monkeypatch.setattr(env_options.Options.SHOW_DEBUG_INFO, 'get',
                        lambda: True)
    assert handler.level == logging.INFO


@mock.patch('sky.utils.context.get', return_value=context.SkyPilotContext())
def test_sensitive_handler(mock_get, sensitive_handler, monkeypatch):
    """Test sensitive handler's log level behavior."""
    # Test when sensitive logs are suppressed
    monkeypatch.setattr(env_options.Options.SUPPRESS_SENSITIVE_LOG, 'get',
                        lambda: True)
    monkeypatch.setattr(env_options.Options.SHOW_DEBUG_INFO, 'get',
                        lambda: True)
    assert sensitive_handler.level == logging.INFO

    # Test when sensitive logs are not suppressed
    monkeypatch.setattr(env_options.Options.SUPPRESS_SENSITIVE_LOG, 'get',
                        lambda: False)
    assert sensitive_handler.level == logging.DEBUG


@mock.patch('sky.utils.context.get', return_value=context.SkyPilotContext())
def test_handler_invalid_level(mock_get, handler, monkeypatch):
    """Test setting invalid log levels."""
    monkeypatch.setattr(env_options.Options.SHOW_DEBUG_INFO, 'get',
                        lambda: False)
    with pytest.raises(ValueError):
        handler.level = 'INVALID_LEVEL'

    # Test valid level setting
    handler.level = logging.WARNING
    assert handler._level == logging.WARNING


@pytest.mark.asyncio
@mock.patch('sky.utils.context.get', return_value=None)
async def test_handler_with_context_override(mock_get, handler, monkeypatch):
    """Test setting invalid log levels."""
    assert handler.level == logging.INFO
    ctx = context.SkyPilotContext()
    ctx.override_envs({'SKYPILOT_DEBUG': '1'})
    mock_get.return_value = ctx
    assert handler.level == logging.DEBUG


@mock.patch('sky.utils.context.get', return_value=None)
def test_handler_output(mock_get, handler, stream, monkeypatch):
    """Sanity check."""
    monkeypatch.setattr(env_options.Options.SHOW_DEBUG_INFO, 'get',
                        lambda: False)
    logger = logging.getLogger('test')
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)

    logger.debug('Debug message')
    assert stream.getvalue() == ''

    logger.info('Info message')
    assert 'Info message' in stream.getvalue()

    handler.level = logging.DEBUG
    logger.debug('Debug message 2')
    assert 'Debug message 2' in stream.getvalue()


@pytest.fixture
def no_sensitive_values(monkeypatch):
    monkeypatch.setattr(sky_logging, '_sensitive_values', ())


@pytest.mark.usefixtures('no_sensitive_values')
@pytest.mark.parametrize('formatter', [
    sky_logging.FORMATTER, sky_logging.DIM_FORMATTER,
    sky_logging.NO_PREFIX_FORMATTER
])
def test_sensitive_value_is_redacted(formatter):
    """Test that a registered value is redacted wherever it is in a record."""
    record = logging.LogRecord('test', logging.DEBUG, 'file.py', 1,
                               'ssh %s@host\nssh other@host', ('s3cret',), None)
    record_with_error = logging.LogRecord('test', logging.DEBUG, 'file.py', 1,
                                          'failed', (), None)
    record_with_error.exc_text = 'RuntimeError: ssh s3cret@host'
    before = formatter.format(record)
    assert 's3cret' in before

    sky_logging.register_sensitive_value('s3cret')
    # Nothing else changes, e.g. the prefix of the second line.
    assert formatter.format(record) == before.replace('s3cret', '<redacted>')
    assert 'ssh <redacted>@host' in formatter.format(record_with_error)


@pytest.mark.usefixtures('no_sensitive_values')
def test_sensitive_values_are_limited(monkeypatch):
    """Test that a long-lived process does not collect values forever."""
    monkeypatch.setattr(sky_logging, '_MAX_SENSITIVE_VALUES', 2)
    for value in ('', 'one', 'two', 'two', 'three'):
        sky_logging.register_sensitive_value(value)
    assert sky_logging.redact('one two three') == ('one <redacted> <redacted>')
