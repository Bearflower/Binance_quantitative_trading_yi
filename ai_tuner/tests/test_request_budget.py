"""Offline regression for AI evidence request admission (no exchange traffic)."""
import asyncio
import importlib.util
from pathlib import Path

import pytest


MODULE = Path(__file__).parents[1] / 'engine' / 'request_budget.py'


def load():
    assert MODULE.exists(), 'AI Tuner must admit requests before signing/HTTP'
    spec = importlib.util.spec_from_file_location('budget_under_test', MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def budget(module):
    clock = Clock()
    return module.RequestBudget(clock=clock.monotonic, sleep=clock.sleep), clock


@pytest.mark.asyncio
async def test_high_ip_weight_waits_full_window_before_next_request():
    m = load()
    b, clock = budget(m)
    b.observe(200, {'X-MBX-USED-WEIGHT-1M': '1800'})
    await b.admit()
    assert clock.now >= 61


@pytest.mark.asyncio
async def test_429_waits_retry_after_and_never_clears_on_small_weight():
    m = load()
    b, clock = budget(m)
    b.observe(429, {'Retry-After': '70'})
    b.observe(200, {'X-MBX-USED-WEIGHT-1M': '1'})
    await b.admit()
    assert clock.now >= 71


@pytest.mark.asyncio
async def test_long_ban_blocks_without_waiting_or_dispatching():
    m = load()
    b, clock = budget(m)
    b.observe(418, {'Retry-After': '600'})
    with pytest.raises(m.BinanceAPIError) as caught:
        await b.admit()
    assert caught.value.code == -1003
    assert not clock.sleeps


@pytest.mark.asyncio
async def test_pacing_does_not_cache_financial_data():
    m = load()
    b, clock = budget(m)
    await b.admit()
    await b.admit()
    assert clock.now >= .25


@pytest.mark.asyncio
async def test_malformed_headers_cannot_disable_cooldown():
    m = load()
    for value in ('nan', '-1', 'inf', 'bad', None):
        b, clock = budget(m)
        b.observe(429, {'Retry-After': value})
        await b.admit()
        assert clock.now >= 61


@pytest.mark.asyncio
async def test_current_shared_cooldown_is_honored_before_signing(monkeypatch):
    m = load()
    b, clock = budget(m)
    monkeypatch.setattr(m, 'legacy_cooldown_remaining', lambda url: max(0, 60-clock.now))
    await b.admit('https://fapi.binance.com/fapi/v1/time')
    assert clock.now >= 61


@pytest.mark.asyncio
async def test_clients_share_host_budget_and_preserve_readonly_boundary():
    m = load()
    from shared.readonly_client import ReadOnlyViolationError
    a = m.BudgetedReadOnlyBinanceClient('a', 's', instance_id='test-a')
    b = m.BudgetedReadOnlyBinanceClient('b', 's', instance_id='test-b')
    assert a.request_budget('https://fapi.binance.com/x') is b.request_budget('https://fapi.binance.com/y')
    assert a.request_budget('https://api.binance.com/x') is not a.request_budget('https://fapi.binance.com/x')
    with pytest.raises(ReadOnlyViolationError):
        await a._request('POST', '/fapi/v1/order')


def test_main_wires_both_client_types_to_admission():
    text = MODULE.parents[1].joinpath('main.py').read_text()
    assert 'BudgetedBinanceClient as BinanceClient' in text
    assert 'BudgetedReadOnlyBinanceClient as ReadOnlyBinanceClient' in text


@pytest.mark.asyncio
async def test_actual_http_response_drives_admission_and_resigns(monkeypatch):
    from aiohttp import web
    m = load()
    b, clock = budget(m)
    calls = []
    async def handler(request):
        calls.append(dict(request.query))
        return web.json_response({'ok': True}, headers={'X-MBX-USED-WEIGHT-1M': '1800' if len(calls) == 1 else '1'})
    runner = web.AppRunner(web.Application())
    runner.app.router.add_get('/probe', handler)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    url = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
    client = m.BudgetedReadOnlyBinanceClient('test', 'secret', base_url=url, instance_id='test')
    monkeypatch.setattr(client, 'request_budget', lambda url: b)
    monkeypatch.setattr(m.binance_api.time, 'time', lambda: 100000 + clock.now)
    try:
        assert await client._request_once('GET', '/probe') == {'ok': True}
        assert await client._request_once('GET', '/probe') == {'ok': True}
        assert clock.now >= 61
        assert int(calls[1]['timestamp']) - int(calls[0]['timestamp']) >= 61000
        assert calls[1]['signature'] != calls[0]['signature']
    finally:
        await client.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_queue_timeout_cannot_dispatch_or_hold_lock(monkeypatch):
    m = load()
    client = m.BudgetedReadOnlyBinanceClient('test', 'secret', use_unified_account=False, instance_id='test')
    b = client.request_budget('https://fapi.binance.com/probe')
    monkeypatch.setattr(m, 'MAX_WAIT_SECONDS', .01)
    await b.lock.acquire()
    try:
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await client._request_once('GET', '/probe')
        assert client.session is None
    finally:
        b.lock.release()
    assert not b.lock.locked()


@pytest.mark.asyncio
async def test_pm_public_fallback_uses_actual_host():
    m = load()
    client = m.BudgetedReadOnlyBinanceClient('test', 'secret', use_unified_account=True, instance_id='test')
    assert client._request_url('/fapi/v1/exchangeInfo', False).startswith('https://fapi.binance.com/')
    assert client._request_url('/papi/v1/account', True).startswith('https://papi.binance.com/')


@pytest.mark.asyncio
async def test_admission_rechecks_cooldown_extended_while_waiting(monkeypatch):
    m = load()
    b, clock = budget(m)
    attempts = []
    def remaining(url):
        attempts.append(clock.now)
        return 10 if len(attempts) <= 2 else 0
    monkeypatch.setattr(m, 'legacy_cooldown_remaining', remaining)
    await b.admit('https://fapi.binance.com/probe')
    assert clock.sleeps == [11, 11]


@pytest.mark.asyncio
async def test_readonly_stays_instance_of_original_for_evidence_checks():
    m = load()
    from shared.readonly_client import ReadOnlyBinanceClient
    assert isinstance(m.BudgetedReadOnlyBinanceClient('a', 'b', instance_id='t'), ReadOnlyBinanceClient)


@pytest.mark.asyncio
async def test_admission_supports_production_python310(monkeypatch):
    m = load()
    monkeypatch.delattr(asyncio, 'timeout', raising=False)
    client = m.BudgetedReadOnlyBinanceClient('test', 'secret', use_unified_account=False, instance_id='test')
    b = client.request_budget('https://fapi.binance.com/probe')
    monkeypatch.setattr(m, 'MAX_WAIT_SECONDS', .01)
    await b.lock.acquire()
    try:
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await client._request_once('GET', '/probe')
    finally:
        b.lock.release()


@pytest.mark.asyncio
async def test_public_get_deadline_includes_base_retries(monkeypatch):
    m = load()
    async def slow_read(self, *args, **kwargs):
        await asyncio.sleep(.1)
        return {'must_not_complete': True}
    monkeypatch.setattr(m.BinanceClient, '_request_read', slow_read)
    monkeypatch.setattr(m, 'MAX_WAIT_SECONDS', .01)
    client = m.BudgetedReadOnlyBinanceClient('test', 'secret', use_unified_account=False, instance_id='test')
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await client._request('GET', '/probe')
