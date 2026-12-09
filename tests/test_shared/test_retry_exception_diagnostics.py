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


class _RetryableFalseError(Exception):
    """模拟本地让路异常——retryable=False，不可重试。"""
    retryable = False


class _NoRetryableFlagError(Exception):
    """模拟普通异常——无 retryable 属性，按默认 retryable=True 处理。"""
    pass


@pytest.mark.asyncio
async def test_retryable_false_exception_no_retry_no_error_log(monkeypatch):
    """retryable=False 的异常：只调用 1 次、info 级别 1 次、error 未调用。"""
    log = Mock()
    monkeypatch.setattr(utils, 'logger', log)
    calls = 0

    @utils.retry_on_failure(max_retries=3, delay=0)
    async def local_yield():
        nonlocal calls
        calls += 1
        raise _RetryableFalseError('AI 请求预算让路')

    with pytest.raises(_RetryableFalseError) as caught:
        await local_yield()
    assert str(caught.value) == 'AI 请求预算让路'
    # 关键断言：只调用 1 次，不重试
    assert calls == 1
    # 关键断言：info 级别 1 次（本地主动放弃），error 未调用
    log.info.assert_called_once()
    info_kwargs = log.info.call_args.kwargs
    assert info_kwargs['error_type'] == '_RetryableFalseError'
    assert info_kwargs['error'] == 'AI 请求预算让路'
    log.error.assert_not_called()
    log.warning.assert_not_called()


@pytest.mark.asyncio
async def test_bare_binance_minus_1003_still_retries(monkeypatch):
    """裸 BinanceAPIError(-1003) 没有 retryable 属性，仍按 max_retries 重试并最终 error。"""
    from shared.binance_api import BinanceAPIError

    log = Mock()
    monkeypatch.setattr(utils, 'logger', log)
    calls = 0

    @utils.retry_on_failure(max_retries=2, delay=0)
    async def real_exchange_1003():
        nonlocal calls
        calls += 1
        raise BinanceAPIError(-1003, 'TOO_MANY_REQUESTS from real exchange')

    with pytest.raises(BinanceAPIError) as caught:
        await real_exchange_1003()
    assert caught.value.code == -1003
    # 重试 2 次 + 首次调用 = 3 次
    assert calls == 3
    # 最终到达 error 级别
    log.error.assert_called_once()
    assert log.error.call_args.kwargs['attempts'] == 2
