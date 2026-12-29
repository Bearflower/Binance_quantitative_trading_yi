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

@pytest.mark.asyncio
async def test_priority_queue_prefers_observation_and_keeps_fifo(monkeypatch):
    m = load()
    b, clock = budget(m)
    client = m.BudgetedReadOnlyBinanceClient('a', 'b', instance_id='priority')
    monkeypatch.setattr(client, 'request_budget', lambda url: b)
    calls = []
    started, release = asyncio.Event(), asyncio.Event()
    async def read(self, method, endpoint, params=None, signed=True):
        calls.append(endpoint)
        if endpoint == '/active':
            started.set()
            await release.wait()
        return endpoint
    monkeypatch.setattr(m.ReadOnlyBinanceClient, '_request_once', read)
    active = asyncio.create_task(client._request_once('GET', '/active'))
    await started.wait()
    async def queued(path, priority):
        with m.request_priority(priority):
            return await client._request_once('GET', path)
    background = asyncio.create_task(queued('/background', m.BACKGROUND_PRIORITY))
    first = asyncio.create_task(queued('/first', m.OBSERVATION_PRIORITY))
    second = asyncio.create_task(queued('/second', m.OBSERVATION_PRIORITY))
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(active, background, first, second)
    assert calls == ['/active', '/first', '/second', '/background']
    assert not b._waiters


@pytest.mark.asyncio
async def test_cooldown_does_not_hold_dispatch_lock_and_cancel_cleans_queue(monkeypatch):
    m = load()
    sleeping = asyncio.Event()
    async def sleep(seconds):
        sleeping.set()
        await asyncio.Event().wait()
    b = m.RequestBudget(sleep=sleep)
    b.observe(429, {})
    client = m.BudgetedReadOnlyBinanceClient('a', 'b', instance_id='cooldown')
    monkeypatch.setattr(client, 'request_budget', lambda url: b)
    task = asyncio.create_task(client._request_once('GET', '/probe'))
    await sleeping.wait()
    assert not b.lock.locked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not b._waiters
    assert client.session is None


@pytest.mark.asyncio
async def test_scoped_deadline_expires_without_dispatch_and_restores_default(monkeypatch):
    m = load()
    b = m.RequestBudget()
    client = m.BudgetedReadOnlyBinanceClient('a', 'b', instance_id='deadline')
    monkeypatch.setattr(client, 'request_budget', lambda url: b)
    b.next_request = b.clock() + 10
    with m.request_priority(m.OBSERVATION_PRIORITY, deadline=b.clock() + .01):
        with pytest.raises((m.BinanceAPIError, asyncio.TimeoutError)):
            await client._request_once('GET', '/probe')
    assert not b._waiters
    assert not b.lock.locked()
    assert client.session is None
    assert m._REQUEST_PRIORITY.get() == m.DEFAULT_PRIORITY

@pytest.mark.asyncio
async def test_priority_cannot_bypass_cooldown_while_background_sleeps(monkeypatch):
    m = load()
    clock = Clock()
    sleepers = []
    async def sleep(seconds):
        event = asyncio.Event()
        sleepers.append(event)
        await event.wait()
    b = m.RequestBudget(clock=clock.monotonic, sleep=sleep)
    b.observe(429, {})
    client = m.BudgetedReadOnlyBinanceClient('a', 'b', instance_id='interleave')
    monkeypatch.setattr(client, 'request_budget', lambda url: b)
    calls = []
    async def read(self, method, endpoint, params=None, signed=True):
        calls.append((endpoint, clock.now))
    monkeypatch.setattr(m.ReadOnlyBinanceClient, '_request_once', read)
    async def request(endpoint, priority):
        with m.request_priority(priority):
            await client._request_once('GET', endpoint)
    background = asyncio.create_task(request('/background', m.BACKGROUND_PRIORITY))
    for _ in range(5):
        await asyncio.sleep(0)
    observation = asyncio.create_task(request('/observation', m.OBSERVATION_PRIORITY))
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(sleepers) == 2
    assert calls == []
    assert not b.lock.locked()
    clock.now = 61
    sleepers[1].set()
    await observation
    assert calls == [('/observation', 61)]
    clock.now = 61.25
    sleepers[0].set()
    await background
    assert calls == [('/observation', 61), ('/background', 61.25)]
    assert not b._waiters


@pytest.mark.asyncio
async def test_deadline_includes_wait_behind_active_http_and_cleans_entry(monkeypatch):
    m = load()
    b = m.RequestBudget()
    client = m.BudgetedReadOnlyBinanceClient('a', 'b', instance_id='queue-deadline')
    monkeypatch.setattr(client, 'request_budget', lambda url: b)
    await b.lock.acquire()
    try:
        with m.request_priority(m.OBSERVATION_PRIORITY, deadline=b.clock() + .01):
            with pytest.raises(asyncio.TimeoutError):
                await client._request_once('GET', '/probe')
        assert not b._waiters
        assert client.session is None
    finally:
        b.lock.release()


def test_nested_priority_scopes_cannot_extend_deadline():
    m = load()
    with m.request_priority(m.BACKGROUND_PRIORITY, deadline=100):
        with m.request_priority(m.OBSERVATION_PRIORITY, deadline=200):
            assert m._REQUEST_DEADLINE.get() == 100
            assert m._REQUEST_PRIORITY.get() == m.OBSERVATION_PRIORITY
        assert m._REQUEST_PRIORITY.get() == m.BACKGROUND_PRIORITY
    assert m._REQUEST_DEADLINE.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('client_id',['test-id','test/a:b-c'])
async def test_signed_get_reconnects_are_signed_after_connection_not_just_admission(monkeypatch,client_id):
    import aiohttp,hashlib,hmac
    from aiohttp import web,TraceConfig
    from urllib.parse import urlencode
    m=load();clock=[1700000000.0];calls=[]
    async def handle(request):
        p=dict(request.query);signature=p.pop('signature');calls.append(p)
        raw=request.raw_path.split('?',1)[1].rsplit('&signature=',1)[0]
        assert signature==hmac.new(b'secret',raw.encode(),hashlib.sha256).hexdigest()
        if int(clock[0]*1000)-int(p['timestamp'])>5000:return web.json_response({'code':-1021,'msg':'Timestamp outside recvWindow'},status=400)
        return web.json_response({'ok':True})
    app=web.Application();app.router.add_get('/fapi/v1/order',handle)
    runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    url=f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
    client=m.BudgetedReadOnlyBinanceClient('key','secret',base_url=url,use_unified_account=False)
    monkeypatch.setattr(m.binance_api.time,'time',lambda:clock[0])
    # Inject a real reconnect delay on the session created by the implementation.
    await client._init_session()
    trace=TraceConfig()
    async def reconnect(*args):clock[0]+=6
    trace.on_connection_create_end.append(reconnect);trace.freeze()
    client.session._trace_configs.append(trace)
    try:
        result=await client._request_once('GET','/fapi/v1/order',{'symbol':'ETHUSDT','origClientOrderId':client_id})
        assert result=={'ok':True} and len(calls)==1
        assert int(calls[0].get('recvWindow',5000))<=5000
    finally:await client.close();await runner.cleanup()


@pytest.mark.asyncio
async def test_timestamp_rejection_diagnostics_are_safe_and_original_error_still_raises(monkeypatch):
    from aiohttp import web
    from unittest.mock import Mock
    import json
    m=load();sink=Mock();monkeypatch.setattr(m.logger,'info',sink)
    async def reject(request):return web.json_response({'code':-1021,'msg':'Timestamp outside recvWindow'},status=400)
    app=web.Application();app.router.add_get('/fapi/v1/order',reject)
    runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    url=f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
    client=m.BudgetedReadOnlyBinanceClient('private-api-key','private-secret',base_url=url,use_unified_account=False)
    try:
        with pytest.raises(m.BinanceAPIError) as caught:
            await client._request_once('GET','/fapi/v1/order',{'origClientOrderId':'private-order-id'})
        assert caught.value.code==-1021
        diag=[c for c in sink.call_args_list if c.args[0]=='签名GET时间窗拒绝诊断'];assert len(diag)==1
        fields=diag[0].kwargs
        assert fields['endpoint']=='/fapi/v1/order' and fields['signed_age_ms'] is not None
        text=json.dumps(fields)
        assert all(secret not in text for secret in ('private-api-key','private-secret','private-order-id','signature','timestamp='))
    finally:await client.close();await runner.cleanup()


@pytest.mark.asyncio
async def test_timing_repair_leaves_post_signing_and_transport_order_unchanged(monkeypatch):
    from aiohttp import web,TraceConfig
    m=load();clock=[1700000000.0];seen=[]
    async def handler(request):seen.append(dict(request.query));return web.json_response({'ok':True})
    app=web.Application();app.router.add_post('/probe',handler)
    runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    url=f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
    client=m.BudgetedBinanceClient('key','secret',base_url=url,use_unified_account=False)
    monkeypatch.setattr(m.binance_api.time,'time',lambda:clock[0]);await client._init_session()
    trace=TraceConfig()
    async def reconnect(*args):clock[0]+=6
    trace.on_connection_create_end.append(reconnect);trace.freeze();client.session._trace_configs.append(trace)
    try:
        assert await client._request_once('POST','/probe',{'symbol':'ETHUSDT'})=={'ok':True}
        assert int(seen[0]['timestamp'])==1700000000000
    finally:await client.close();await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('signed',[False,True])
async def test_get_redirect_without_query_cannot_forward_api_key_to_other_origin(signed):
    from aiohttp import web
    m=load();received=[]
    async def target(request):received.append(dict(request.headers));return web.json_response({'ok':True})
    app2=web.Application();app2.router.add_get('/target',target);r2=web.AppRunner(app2);await r2.setup();s2=web.TCPSite(r2,'127.0.0.1',0);await s2.start()
    target_url=f'http://127.0.0.1:{s2._server.sockets[0].getsockname()[1]}/target'
    async def redirect(request):raise web.HTTPFound(target_url)
    app1=web.Application();app1.router.add_get('/source',redirect);r1=web.AppRunner(app1);await r1.setup();s1=web.TCPSite(r1,'127.0.0.1',0);await s1.start()
    source_url=f'http://127.0.0.1:{s1._server.sockets[0].getsockname()[1]}'
    client=m.BudgetedReadOnlyBinanceClient('dummy-private-key','dummy-secret',base_url=source_url,use_unified_account=False)
    try:
        with pytest.raises(ValueError):await client._request_once('GET','/source',signed=signed)
        assert received==[]
    finally:await client.close();await r1.cleanup();await r2.cleanup()


def test_check_deadline_raises_budget_yield_error_with_retryable_false():
    """_check_deadline 抛出的是 BudgetYieldError（BinanceAPIError 子类），retryable=False。"""
    m = load()
    b, clock = budget(m)
    # 把 deadline 设为当前时间，立即触发超时
    deadline = clock.monotonic()
    with pytest.raises(m.BudgetYieldError) as caught:
        b._check_deadline(deadline)
    exc = caught.value
    # 必须同时是 BinanceAPIError 和 BudgetYieldError
    assert isinstance(exc, m.BinanceAPIError)
    assert isinstance(exc, m.BudgetYieldError)
    # 错误码和消息保持不变
    assert exc.code == -1003
    assert '预算等待超时' in str(exc)
    # 关键：retryable=False，重试装饰器应识别为不可重试
    assert getattr(exc, 'retryable', True) is False


@pytest.mark.asyncio
async def test_admit_deadline_raises_budget_yield_error():
    """完整 admit 流程触发的超时也应抛出 BudgetYieldError。"""
    m = load()
    b, clock = budget(m)
    b.observe(418, {'Retry-After': '600'})
    with pytest.raises(m.BudgetYieldError) as caught:
        await b.admit()
    assert caught.value.code == -1003
    assert getattr(caught.value, 'retryable', True) is False


@pytest.mark.asyncio
async def test_scoped_get_yields_behind_an_existing_cooldown_waiter():
    m = load()
    clock = Clock()
    first_waiting = asyncio.Event()
    release = asyncio.Event()
    url = 'https://fapi.binance.com'

    async def sleep(delay):
        first_waiting.set()
        await release.wait()
        clock.now += delay

    b = m.RequestBudget(clock=clock.monotonic, sleep=sleep)
    b.blocked_until = 61
    async def read():
        async with b.slot(url):
            return clock.now

    first = asyncio.create_task(read())
    try:
        await asyncio.wait_for(first_waiting.wait(), .5)
        with m.request_priority(deadline=45):
            with pytest.raises(m.BudgetYieldError):
                await asyncio.wait_for(read(), .2)
        assert clock.now == 0 and len(b._waiters) == 1 and b.blocked_until == 61
    finally:
        release.set()
        assert await asyncio.wait_for(first, .5) == 61
    assert not b._waiters


@pytest.mark.asyncio
@pytest.mark.parametrize('signed,history,status,stamp,capture', [
    (False, (), 200, 1234567, True), (True, (), 200, 1234567, False),
    (False, (1,), 200, 1234567, False), (False, (), 503, 1234567, False),
    (False, (), 200, True, False), (False, (), 200, -1, False)])
async def test_only_direct_public_time_populates_instance_probe(monkeypatch, signed, history, status, stamp, capture):
    from types import SimpleNamespace
    m = load()
    client = m.BudgetedReadOnlyBinanceClient('test', 'secret', use_unified_account=False, testnet=False)
    other = m.BudgetedReadOnlyBinanceClient('test', 'secret', use_unified_account=False, testnet=False)

    async def read(self, method, endpoint, params, signed):
        url = m.URL(self.base_url + endpoint)
        response = SimpleNamespace(url=url, status=status, history=history, headers={})
        args = SimpleNamespace(method=method, url=url, response=response)
        ctx = SimpleNamespace()
        await self._request_started(None, ctx, args)
        await self._observe_response(None, ctx, args)
        return {'serverTime': stamp}

    monkeypatch.setattr(m.ReadOnlyBinanceClient, '_request_once', read)
    assert await client._request_once('GET', '/fapi/v1/time', signed=signed) == {'serverTime': stamp}
    probe = getattr(client, '_classic_clock_probe', None)
    assert (probe is not None) is capture
    if capture:
        assert probe[0] <= probe[1] and probe[2] <= probe[3] and probe[4] == stamp
    assert getattr(other, '_classic_clock_probe', None) is None


@pytest.mark.asyncio
async def test_real_process_cooldown_is_seen_before_dispatch_and_combines_with_legacy(monkeypatch):
    from types import SimpleNamespace
    m = load()
    b, clock = budget(m)
    guard = m.binance_api.GlobalRateLimitCooldown(clock.monotonic)
    monkeypatch.setattr(m.binance_api, '_global_cooldown', guard)
    monkeypatch.delattr(m.binance_api, 'binance_cooldown', raising=False)
    await guard.set_cooldown(60)
    url = 'https://fapi.binance.com/fapi/v3/account'
    with m.request_priority(deadline=45), pytest.raises(m.BudgetYieldError):
        async with b.slot(url):
            pytest.fail('must not hold dispatch lock inside process cooldown')
    assert not b.lock.locked() and not b._waiters and not clock.sleeps
    assert b._delay(url) == 61 and guard._remaining_seconds() == 60
    monkeypatch.setattr(m.binance_api, 'binance_cooldown', SimpleNamespace(remaining=lambda _: 70), raising=False)
    assert b._delay(url) == 71
    monkeypatch.delattr(m.binance_api, 'binance_cooldown')
    clock.now = 62
    assert b._delay(url) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('priority',[0,10])
async def test_pending_deadline_expires_even_without_queue_progress(priority):
    m = load()
    b = m.RequestBudget()
    async with b.slot(''):
        b.next_request = 0
        started = b.clock()
        async def expire():
            with m.request_priority(priority,deadline=b.clock()+.03):
                async with b.slot(''):
                    pytest.fail('stale request dispatched')
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(expire(),.5)
        assert b.clock() - started < .35
        assert len(b._waiters)==1
    assert not b._waiters and not b.lock.locked()


@pytest.mark.asyncio
async def test_native_sampling_wins_next_slot_but_never_bypasses_cooldown():
    m = load()
    b, clock = budget(m)
    order = []
    async def run(label, priority):
        with m.request_priority(priority):
            async with b.slot(''):
                order.append(label)
    async with b.slot(''):
        obs = asyncio.create_task(run('observation',m.OBSERVATION_PRIORITY))
        await asyncio.sleep(0)
        native = asyncio.create_task(run('native',m.NATIVE_PRIORITY))
        await asyncio.sleep(0)
    await asyncio.gather(obs,native)
    assert order == ['native','observation']
    b.observe(429,{'Retry-After':'65'})
    with m.request_priority(m.NATIVE_PRIORITY,deadline=clock.now+45), pytest.raises(m.BudgetYieldError):
        async with b.slot(''):
            pytest.fail('ignored server cooldown')


@pytest.mark.asyncio
async def test_four_auxiliary_reads_yield_before_primary_limit(monkeypatch):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    m = load()
    b, clock = budget(m)
    b.observe(200, {'X-MBX-USED-WEIGHT-1M': '1700'})
    for lane in (m.OBSERVATION_PRIORITY, m.BACKGROUND_PRIORITY):
        with m.request_priority(lane), pytest.raises(m.BudgetYieldError):
            async with b.slot(''):
                pytest.fail('auxiliary request used reserved headroom')
    assert not b._waiters and not b.lock.locked()
    with m.request_priority(m.NATIVE_PRIORITY):
        async with b.slot(''):
            assert not clock.sleeps
    b.observe(429, {'Retry-After':'90'})
    with m.request_priority(m.NATIVE_PRIORITY,deadline=clock.now+45), pytest.raises(m.BudgetYieldError):
        async with b.slot(''):
            pytest.fail('bypassed real cooldown')
