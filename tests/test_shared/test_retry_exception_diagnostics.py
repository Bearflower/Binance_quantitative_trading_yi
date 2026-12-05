"""Retry diagnostics retain exception identity without changing retry behavior."""
from unittest.mock import Mock
import pytest
import shared.utils as utils


@pytest.mark.asyncio
async def test_empty_timeout_has_type_and_nonempty_message_on_retry_and_exhaustion(monkeypatch):
    log = Mock()
    monkeypatch.setattr(utils, 'logger', log)
    calls = 0
    @utils.retry_on_failure(max_retries=1, delay=0)
    async def fail():
        nonlocal calls
        calls += 1
        raise TimeoutError()
    with pytest.raises(TimeoutError):
        await fail()
    assert calls == 2
    for entry in (log.warning.call_args, log.error.call_args):
        assert entry.kwargs['error'] == 'TimeoutError()'
        assert entry.kwargs['error_type'] == 'TimeoutError'


@pytest.mark.asyncio
async def test_retry_retains_existing_message_and_recovers(monkeypatch):
    log = Mock()
    monkeypatch.setattr(utils, 'logger', log)
    calls = 0
    @utils.retry_on_failure(max_retries=2, delay=0)
    async def recover():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError('upstream disconnected')
        return 42
    assert await recover() == 42
    assert log.warning.call_args.kwargs['error'] == 'upstream disconnected'
    assert log.warning.call_args.kwargs['error_type'] == 'ConnectionError'
    log.error.assert_not_called()


def test_empty_timeout_diagnostic_is_not_dropped_by_legacy_bare_class_filter():
    # Production scanner filters bare error=TimeoutError before severity parsing.
    import re
    from ai_tuner.ops.inspection_log_severity import severity
    line = '2026-12-05 [error] 重试次数已达上限 error=TimeoutError() error_type=TimeoutError'
    assert not re.search(r'error=(TimeoutError|ReadTimeout|ConnectTimeout|ConnectError|ConnectionError|ClientConnectorError|ServerDisconnectedError)( |$)', line)
    assert severity(line) == 'error'
