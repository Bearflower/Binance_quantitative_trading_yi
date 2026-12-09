"""History pages reserve IP headroom without delaying protective traffic."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from shared.binance_api import BinanceAPIError, BinanceClient, LocalOrderValidationError
from strategies.hrs.api_client import HrsBinanceClient


def budget():
    from strategies.hrs.historical_read_budget import HistoricalReadBudget
    clock=SimpleNamespace(now=0.,waits=[])
    async def sleep(delay):clock.waits.append(delay);clock.now+=delay
    return HistoricalReadBudget(clock=lambda:clock.now,sleep=sleep),clock


@pytest.mark.asyncio
async def test_weighted_pace_is_15_weight_per_second_not_fixed_request_delay():
    b,t=budget()
    await b.admit(30)
    await b.admit(5)
    assert t.now==pytest.approx(2)
    await b.admit(30)
    assert t.now==pytest.approx(2+1/3)


@pytest.mark.asyncio
async def test_weight1800_pauses_history_full_61_seconds_and_low_header_never_clears_it():
    b,t=budget()
    b.observe(200,{'X-MBX-USED-WEIGHT-1M':'1800'})
    b.observe(200,{'X-MBX-USED-WEIGHT-1M':'1'})
    await b.admit(5)
    assert t.now==61


@pytest.mark.asyncio
@pytest.mark.parametrize('status,retry',[(429,'90'),(418,''),(429,'NaN')])
async def test_bans_honor_retry_after_and_bound_wait(status,retry):
    b,t=budget();b.observe(status,{'Retry-After':retry})
    if status==429 and retry=='NaN':
        await b.admit(5);assert t.now==61
    else:
        with pytest.raises(BinanceAPIError,match='budget'):
            await b.admit(5)
        assert t.waits==[]


@pytest.mark.asyncio
async def test_budget_shared_by_host_and_clients_and_exact_history_scope():
    from strategies.hrs.historical_read_budget import history_weight
    a=HrsBinanceClient('a','s');b=HrsBinanceClient('b','s')
    assert a.historical_budget('https://fapi.binance.com/a') is b.historical_budget('https://fapi.binance.com/b')
    assert a.historical_budget('https://fapi.binance.com/a') is not a.historical_budget('https://papi.binance.com/a')
    for path in ('/fapi/v1/income','/papi/v1/um/income'):assert history_weight('GET',path)==30
    for path in ('/fapi/v1/userTrades','/papi/v1/um/userTrades'):assert history_weight('GET',path)==5
    for method,path in [('GET','/fapi/v1/order'),('GET','/fapi/v2/account'),('POST','/fapi/v1/order'),('DELETE','/fapi/v1/order')]:assert history_weight(method,path)==0


@pytest.mark.asyncio
async def test_history_queue_never_blocks_getorder_account_cancel_or_reducing_post(monkeypatch):
    client=HrsBinanceClient('a','s',use_unified_account=False)
    b,_=budget();monkeypatch.setattr(client,'historical_budget',lambda _:b)
    base=AsyncMock(return_value={});monkeypatch.setattr(BinanceClient,'_request_once',base)
    await b.lock.acquire()
    history=asyncio.create_task(client._request_once('GET','/fapi/v1/userTrades'))
    await asyncio.sleep(0)
    try:
        for method,path,params in [('GET','/fapi/v1/order',{}),('GET','/fapi/v2/account',{}),('DELETE','/fapi/v1/order',{}),
            ('POST','/fapi/v1/order',dict(symbol='ETHUSDT',side='SELL',type='MARKET',quantity='1',reduceOnly='true'))]:
            await asyncio.wait_for(client._request_once(method,path,params),timeout=.2)
        assert base.await_count==4 and not history.done()
        with pytest.raises(LocalOrderValidationError):await client._request_once('POST','/fapi/v1/order',{})
        assert base.await_count==4
    finally:
        history.cancel()
        with pytest.raises(asyncio.CancelledError):await history
        b.lock.release()


@pytest.mark.asyncio
async def test_request_once_routes_local_budget_exhaustion_to_non_retryable_error(monkeypatch):
    """架构 B 项：_request 不再包 wait_for，本地预算耗尽直接转 HrsLocalBudgetExhausted(retryable=False)。

    验证点：
    1. client._request 直接透传到 super()._request，无 wait_for 包裹（monkeypatch 断言调用记录）。
    2. _request_once → _admitted_history 中 budget 立即耗尽时抛 HrsLocalBudgetExhausted。
    """
    from strategies.hrs.api_client import HrsLocalBudgetExhausted

    client = HrsBinanceClient('a', 's', use_unified_account=False)
    b, _ = budget()
    monkeypatch.setattr(client, 'historical_budget', lambda _: b)

    # --- 断言 1：_request 对历史请求直接透传到基类，无 wait_for 包裹 ---
    calls = []

    async def fake_super_request(self, method, endpoint, params=None, signed=True, **kwargs):
        calls.append((method, endpoint, params, signed, kwargs))
        raise HrsLocalBudgetExhausted('budget exhausted (local)')

    monkeypatch.setattr(BinanceClient, '_request', fake_super_request)
    b.blocked_until = 1e18  # 让 budget 立即耗尽
    # _request 对 signed GET /fapi/v1/income 应直接调用 super()._request
    with pytest.raises(HrsLocalBudgetExhausted):
        await client._request('GET', '/fapi/v1/income', signed=True)
    assert len(calls) == 1 and calls[0][:2] == ('GET', '/fapi/v1/income'), \
        '_request 应直接透传到 super()._request'

    # --- 断言 2：_request_once 走 budget 路径时本地耗尽转 HrsLocalBudgetExhausted ---
    b.blocked_until = 1e18
    with pytest.raises(BinanceAPIError, match='budget') as exc_info:
        await client._request_once('GET', '/fapi/v1/income')
    assert isinstance(exc_info.value, HrsLocalBudgetExhausted)
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
async def test_actual_response_headers_pause_history_and_sign_after_wait(monkeypatch):
    from aiohttp import web
    from shared import binance_api
    b,clock=budget();calls=[]
    async def handler(request):
        calls.append(dict(request.query))
        assert request.headers['X-MBX-APIKEY']=='test-key'
        assert request.headers['Content-Type']=='application/json'
        return web.json_response([],headers={'X-MBX-USED-WEIGHT-1M':'1800' if len(calls)==1 else '1'})
    app=web.Application();app.router.add_get('/fapi/v1/userTrades',handler)
    runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    client=HrsBinanceClient('test-key','test-secret',base_url=f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}',use_unified_account=False)
    monkeypatch.setattr(client,'historical_budget',lambda _:b)
    monkeypatch.setattr(binance_api.time,'time',lambda:100000+clock.now)
    try:
        await client._request_once('GET','/fapi/v1/userTrades')
        assert client.session.timeout.total==30
        await client._request_once('GET','/fapi/v1/userTrades')
        assert clock.now==61
        assert int(calls[1]['timestamp'])-int(calls[0]['timestamp'])==61000
        assert calls[1]['signature']!=calls[0]['signature']
    finally:await client.close();await runner.cleanup()


@pytest.mark.asyncio
async def test_existing_deployed_cooldown_is_respected_only_for_history(monkeypatch):
    from strategies.hrs import historical_read_budget as mod
    b,t=budget()
    seen=[]
    def remaining(url):seen.append(url);return max(0,50-t.now)
    monkeypatch.setattr(mod.binance_api,'binance_cooldown',SimpleNamespace(remaining=remaining),raising=False)
    await b.admit(5,'https://fapi.binance.com/fapi/v1/userTrades')
    assert t.now==51 and seen


@pytest.mark.asyncio
async def test_protective_response_observation_never_sleeps_but_gates_later_history(monkeypatch):
    client=HrsBinanceClient('a','s',use_unified_account=False)
    b,t=budget();monkeypatch.setattr(client,'historical_budget',lambda _:b)
    await client._observe_history_response(None,None,SimpleNamespace(
        url='https://fapi.binance.com/fapi/v1/order',response=SimpleNamespace(
            status=200,headers={'X-MBX-USED-WEIGHT-1M':'1800'})))
    assert t.now==0 and not t.waits
    await b.admit(5)
    assert t.now==61


def test_scoped_release_includes_history_gate_and_equity_cooldown_without_expanding_entry_guard():
    import json
    from pathlib import Path
    root=Path(__file__).resolve().parents[2]
    plan=json.loads((root/'deployment/hrs-entry-protocol/plan.json').read_text())
    hrs=next(s for s in plan['services'] if s['name']=='hrs')
    import hashlib
    for name in ('historical_read_budget','equity_service'):
        path='strategies/hrs/'+name+'.py'
        # Plan values pin the deployed predecessor, not modified candidate bytes.
        assert isinstance(hrs['files'][path],str) and len(hrs['files'][path])==64
        if name=='historical_read_budget':
            assert hrs['files'][path]==hashlib.sha256((root/path).read_bytes()).hexdigest()
    from strategies.hrs.entry_protocol_contract import GUARD_FILES
    assert len(GUARD_FILES)==11
    assert 'strategies/hrs/historical_read_budget.py' not in GUARD_FILES
    assert 'strategies/hrs/equity_service.py' not in GUARD_FILES


@pytest.mark.asyncio
async def test_history_timeout_releases_budget_lock_without_dispatch(monkeypatch):
    from strategies.hrs import historical_read_budget as mod
    client=HrsBinanceClient('a','s',use_unified_account=False)
    b,t=budget();b.blocked_until=61;b.sleep=asyncio.sleep
    monkeypatch.setattr(mod,'MAX_WAIT_SECONDS',.01)
    monkeypatch.setattr(client,'historical_budget',lambda _:b)
    base=AsyncMock();monkeypatch.setattr(BinanceClient,'_request_once',base)
    with pytest.raises(BinanceAPIError,match='budget'):
        await client._request_once('GET','/fapi/v1/userTrades')
    assert not b.lock.locked()
    base.assert_not_awaited()
